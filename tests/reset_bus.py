#!/usr/bin/env python3
"""Manual test helper: reset agent-bus state for selected sessions or teams so you can
re-test Make lead / Join team / grouping without recreating your iTerm2 tabs.

Dry run by default — pass --apply to execute.

Examples:
  uv run python tests/reset_bus.py --list
  uv run python tests/reset_bus.py --team ai-skill-agy
  uv run python tests/reset_bus.py --team ai-skill-agy --apply
  uv run python tests/reset_bus.py --node ai-skills-codex --node ai-skills-claude --apply
  uv run python tests/reset_bus.py --cwd ai-skills --apply
  uv run python tests/reset_bus.py --team ai-skill-agy --keep-agy-token --apply
  uv run python tests/reset_bus.py --conv 8117c13a-a5f7-4413-a863-b534e7c71f10 --apply
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_hover import bus, states  # noqa: E402


def _clean(name: str) -> str:
    s = (name or "").strip()
    return s[1:] if s.startswith("@") else s


def bus_root(db_path: Path | None = None) -> Path:
    return (db_path or bus.bus_db_path()).parent


def agy_token_path(native_id: str, root: Path | None = None) -> Path | None:
    if not isinstance(native_id, str) or not states.UUID_RE.fullmatch(native_id.strip()):
        return None
    return (root or bus_root()) / "agy" / f"{native_id.strip()}.env"


def load_panel_rows(panel_path: Path | None = None) -> list[dict]:
    p = panel_path or (states.HOME / "panel.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        rows = data.get("rows")
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def match_panel_row(node: dict, panel_rows: list[dict]) -> dict | None:
    name = node.get("name")
    for r in panel_rows:
        if r.get("host") is not None:
            continue
        b = r.get("bus")
        if isinstance(b, dict) and b.get("name") == name:
            return r
    return None


def select_nodes(nodes: list[dict], *, teams=(), names=(), cwds=(), panel_rows=()) -> tuple[list[dict], list[str]]:
    """Select target nodes (workers first, orchestrators last) plus any unmatched names."""
    by_name = {n["name"]: n for n in nodes if isinstance(n.get("name"), str)}
    picked: dict[str, dict] = {}
    missing: list[str] = []

    for raw in teams:
        lead = _clean(raw)
        found_any = False
        if lead in by_name:
            picked[lead] = by_name[lead]
            found_any = True
        for n in nodes:
            if n.get("lead") == lead and isinstance(n.get("name"), str):
                picked[n["name"]] = n
                found_any = True
        if not found_any:
            missing.append(f"team @{lead}")

    for raw in names:
        nm = _clean(raw)
        if nm in by_name:
            picked[nm] = by_name[nm]
        else:
            missing.append(f"node @{nm}")

    for sub in cwds:
        needle = sub.lower()
        for n in nodes:
            row = match_panel_row(n, panel_rows)
            if row and needle in (row.get("cwd") or "").lower():
                picked[n["name"]] = n

    # Remove workers before orchestrators so lead removal is clean.
    ordered = sorted(picked.values(), key=lambda n: (1 if n.get("role") == "orchestrator" else 0, n["name"]))
    return ordered, missing


def build_plan(
    nodes: list[dict],
    *,
    convs=(),
    mode: str = "cancel",
    keep_agy_token: bool = False,
    agy_token_only: bool = False,
    root: Path | None = None,
    cli: str | None = None,
) -> tuple[list[tuple[str, list[str]]], list[Path]]:
    """Return (bus_rm_commands, agy_token_files_to_delete)."""
    root = root or bus_root()
    exe = cli if cli is not None else (bus.bus_cli() or "bus")
    cmds: list[tuple[str, list[str]]] = []
    tokens: list[Path] = []
    seen_tokens: set[Path] = set()

    for n in nodes:
        name = n["name"]
        if not agy_token_only:
            cmd = [exe, "--as", "user:hover", "rm", name]
            if mode == "cancel":
                cmd.append("--cancel")
            elif mode == "force":
                cmd.append("--force")
            cmds.append((name, cmd))
        if not keep_agy_token and n.get("kind") == "agy":
            tf = agy_token_path(n.get("native_id") or "", root=root)
            if tf and tf.is_file() and tf not in seen_tokens:
                seen_tokens.add(tf)
                tokens.append(tf)

    for cid in convs:
        tf = agy_token_path(cid, root=root)
        if tf and tf.is_file() and tf not in seen_tokens:
            seen_tokens.add(tf)
            tokens.append(tf)

    return cmds, tokens


def run_env() -> dict[str, str]:
    env = dict(os.environ)
    real = env.get("AGY_PROFILE_REAL_HOME")
    if real and Path(real).is_dir():
        env["HOME"] = real
    return env


def print_listing(nodes: list[dict], panel_rows: list[dict], root: Path):
    if not nodes:
        print("No local agent-bus nodes found.")
    else:
        ordered = sorted(
            nodes,
            key=lambda n: (
                n["name"] if n.get("role") == "orchestrator" else (n.get("lead") or "~"),
                0 if n.get("role") == "orchestrator" else 1,
                n["name"],
            ),
        )
        print(f"Local agent-bus nodes ({len(ordered)}) in {root}:")
        for n in ordered:
            role = "lead" if n.get("role") == "orchestrator" else (f"worker -> @{n['lead']}" if n.get("lead") else "unassigned")
            nid = str(n.get("native_id") or "")
            short_id = nid[:8] if nid else "-"
            tf = agy_token_path(nid, root=root) if n.get("kind") == "agy" else None
            tok = " agy-token" if tf and tf.is_file() else ""
            row = match_panel_row(n, panel_rows)
            tab = f"  tab={row['name']!r} ({Path(row.get('cwd') or '').name})" if row else "  (no live tab)"
            tasks = n.get("tasks") or 0
            tstr = f" tasks={tasks}" if tasks else ""
            print(f"  @{n['name']:22} {n.get('kind', '?'):6} {role:24} id={short_id}{tstr}{tok}{tab}")

    agy_dir = root / "agy"
    if agy_dir.is_dir():
        bound = {n.get("native_id") for n in nodes if n.get("kind") == "agy"}
        orphans = sorted(p for p in agy_dir.glob("*.env") if p.stem not in bound)
        if orphans:
            print(f"\nUncoupled agy token files ({len(orphans)}) in {agy_dir}:")
            for p in orphans:
                print(f"  {p.name}  (--conv {p.stem})")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Reset agent-bus state (and agy capture tokens) for specific nodes/teams to re-test in agent-hover."
    )
    ap.add_argument("--list", action="store_true", help="List current bus nodes, teams, and agy token files.")
    ap.add_argument("--team", action="append", default=[], metavar="LEAD",
                    help="Reset orchestrator @LEAD and all its workers (repeatable).")
    ap.add_argument("--node", action="append", default=[], metavar="NAME",
                    help="Reset a specific bus node @NAME (repeatable).")
    ap.add_argument("--cwd", action="append", default=[], metavar="SUBSTR",
                    help="Reset nodes whose live hover-panel tab cwd contains SUBSTR (repeatable).")
    ap.add_argument("--conv", action="append", default=[], metavar="UUID",
                    help="Also delete ~/.agent-bus/agy/<UUID>.env directly (repeatable).")
    ap.add_argument("--mode", choices=("cancel", "force", "normal"), default="cancel",
                    help="Removal mode passed to `bus rm` (default: cancel).")
    ap.add_argument("--keep-agy-token", action="store_true",
                    help="Keep ~/.agent-bus/agy/<conv>.env (only remove from bus.db).")
    ap.add_argument("--agy-token-only", action="store_true",
                    help="Only delete ~/.agent-bus/agy/<conv>.env (keep node in bus.db).")
    ap.add_argument("--apply", action="store_true", help="Actually execute (default is dry-run).")
    args = ap.parse_args(argv)

    db = bus.bus_db_path()
    root = bus_root(db)
    bus.clear_cache()
    nodes = bus.load_nodes(db)
    panel_rows = load_panel_rows()

    has_target = bool(args.team or args.node or args.cwd or args.conv)
    if args.list or not has_target:
        print_listing(nodes, panel_rows, root)
        if not has_target:
            print("\nTip: pass --team <lead>, --node <name>, --cwd <folder>, or --conv <uuid> (add --apply to execute).")
        return 0

    selected, missing = select_nodes(nodes, teams=args.team, names=args.node, cwds=args.cwd, panel_rows=panel_rows)
    for m in missing:
        print(f"Warning: {m} not found in {db}", file=sys.stderr)

    for c in args.conv:
        if not states.UUID_RE.fullmatch(c.strip()):
            print(f"Error: invalid conversation UUID: {c!r}", file=sys.stderr)
            return 2

    cmds, tokens = build_plan(
        selected,
        convs=args.conv,
        mode=args.mode,
        keep_agy_token=args.keep_agy_token,
        agy_token_only=args.agy_token_only,
        root=root,
    )
    if not cmds and not tokens:
        print("Nothing to reset.")
        return 0

    tag = "Applying" if args.apply else "Dry run (pass --apply to execute)"
    print(f"{tag}:")
    for _, cmd in cmds:
        print("  run:   ", " ".join(cmd))
    for tf in tokens:
        print("  delete:", tf)

    if not args.apply:
        return 0

    env = run_env()
    failed = 0
    for name, cmd in cmds:
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=bus.ACTION_TIMEOUT_S)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or f"exit {r.returncode}").strip().splitlines()[0]
            print(f"  FAILED @{name}: {err}", file=sys.stderr)
            failed += 1
        else:
            print(f"  removed @{name}")
    for tf in tokens:
        try:
            tf.unlink(missing_ok=True)
            print(f"  deleted {tf}")
        except OSError as e:
            print(f"  FAILED deleting {tf}: {e}", file=sys.stderr)
            failed += 1

    if failed:
        return 1
    print("\nReset complete. agent-hover will reflect the unjoined tab(s) within ~1 s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
