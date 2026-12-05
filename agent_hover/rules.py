"""Which agent tabs to bury (park) and which to unbury (raise). Pure: no iTerm2 calls."""
from dataclasses import dataclass, field

from agent_hover.states import DONE, IDLE, WAITING, WORKING


@dataclass
class Config:
    n_active: int = 5            # max visible agent tabs, when the rules can keep to it
    cap_grace_s: float = 5 * 60   # a tab with activity this recent is not parked by the n_active cap
    idle_park_s: float = 20 * 60  # park a seen "done" or "idle" tab after this time
    working_park_s: float = 0     # park a working tab this long after it lost focus; 0 = never by time
    settle_s: float = 3           # do nothing this soon after a focus change


@dataclass
class Tab:
    session: str
    window: str
    state: str
    state_ts: float              # time of the last hook event (every tool call updates it)
    buried: bool = False
    focused: bool = False
    last_focus_ts: float = 0.0   # last time this session had focus (0 = never seen by the daemon)
    pinned: bool = False         # the person unburied it by hand; keep it until its state changes
    state_since: float = 0.0     # when the current state began (0 = unknown: use state_ts)
    selected: bool = False       # the selected tab of its window, also while iTerm2 is not active
    hidden: bool = False         # the person hid it (panel); keep it buried until its state changes


@dataclass
class Decision:
    bury: list = field(default_factory=list)
    unbury: list = field(default_factory=list)
    reasons: dict = field(default_factory=dict)
    for_room: list = field(default_factory=list)  # in bury only to make room for the unbury list


def seen(t):
    """The person looked at the tab after its current state began."""
    return t.focused or t.last_focus_ts >= t.state_ts


def activity_ts(t):
    """The later of "the person left the tab" and "the state began": the tab's last activity."""
    return max(t.last_focus_ts, t.state_since or t.state_ts)


def idle_for(t, now, asleep=None):
    """Seconds since activity_ts. Time the Mac slept (lid closed) is not idle time (sleeps.py)."""
    start = activity_ts(t)
    return now - start - (asleep(start, now) if asleep else 0.0)


def must_show(t, now, cfg, asleep=None):
    if t.hidden:
        return False
    # A window's selected tab stays: the person comes back to it after using another app.
    # A new (unseen) result stays for idle_park_s. After that it competes for the n_active
    # places like the other tabs (by its last activity), so old unread results do not take
    # the places of the tabs the person uses now. It is not parked by time.
    return (t.focused or t.selected or t.pinned or t.state == WAITING
            or (t.state == DONE and not seen(t) and idle_for(t, now, asleep) <= cfg.idle_park_s))


def parkable(t, now, cfg, asleep=None):
    if must_show(t, now, cfg, asleep):
        return False
    if t.hidden:  # shown again although hidden (an iTerm2 restore shows every tab): bury it again
        return not t.focused
    # Time from the later of "the person left the tab" and "the state began". So a tab that
    # just came back (done) and went to working again (a background subagent) gets a new
    # working_park_s, and is not buried again at once.
    since = idle_for(t, now, asleep)
    if t.state == WORKING:  # by default only the n_active limit parks a working tab
        return cfg.working_park_s > 0 and since > cfg.working_park_s
    if t.state == DONE and not seen(t):  # an old unseen result: only the n_active limit parks it
        return False
    if t.state in (DONE, IDLE):
        return since > cfg.idle_park_s
    return False


# Over n_active, the tab with the oldest activity is parked first, so the tabs the person
# uses now stay (switching between two tabs never parks one of them while older tabs are
# shown). Equal activity (all old tabs at daemon start): lower value here is parked first.
# A tab with activity in the last cap_grace_s is not parked by the cap: when the person
# uses more than n_active tabs at a time, all of them stay (the cap is soft).
PARK_ORDER = {IDLE: 0, DONE: 1, WORKING: 2}


def decide(tabs, now, cfg, last_focus_change_ts, window_tab_counts, asleep=None):
    """window_tab_counts: visible tabs per window, agent tabs or not (a window must keep one).
    asleep(t0, t1): seconds the Mac slept between two times; idle times leave them out."""
    d = Decision()
    if now - last_focus_change_ts < cfg.settle_s:
        return d
    for t in tabs:
        if t.buried and must_show(t, now, cfg, asleep):
            d.unbury.append(t.session)
            d.reasons[t.session] = f"raise: {t.state}"
    visible = [t for t in tabs if not t.buried]
    for t in visible:
        if parkable(t, now, cfg, asleep):
            d.bury.append(t.session)
            d.reasons[t.session] = f"park: {t.state}"
    remaining = [t for t in visible if t.session not in d.bury]
    over_now = len(remaining) - cfg.n_active  # over the cap without the unbury list
    over = over_now + len(d.unbury)
    if over > 0:
        extra = sorted((t for t in remaining if not must_show(t, now, cfg, asleep)
                        and idle_for(t, now, asleep) > cfg.cap_grace_s),
                       key=lambda t: (activity_ts(t), PARK_ORDER.get(t.state, 0), t.state_ts))
        for i, t in enumerate(extra[:over]):
            d.bury.append(t.session)
            d.reasons[t.session] = f"park: over {cfg.n_active} active ({t.state})"
            if i >= max(over_now, 0):
                d.for_room.append(t.session)
    # Never empty a window: iTerm2 closes a window that has no tabs.
    left = dict(window_tab_counts)
    keep = []
    for sid in d.bury:
        win = next(t.window for t in tabs if t.session == sid)
        if left.get(win, 0) > 1:
            left[win] -= 1
            keep.append(sid)
        else:
            d.reasons.pop(sid, None)
    d.bury = keep
    d.for_room = [sid for sid in d.for_room if sid in keep]
    return d
