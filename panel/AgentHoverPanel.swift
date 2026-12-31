// agent-hover hover panel (POC 2).
//
// A small pill in the top-right corner (draggable) shows counts of agent tabs.
// Hover (the cursor rests on it for panel.hover_ms): it expands to a list of all agent tabs,
// in the order of the iTerm2 tab bars (window by window; buried ones are dimmed, marked ▾ and
// listed at the place they come back to; remote rows last). The order is sorted when the list
// opens and stays while it is open.
// Each row has an agent mark (built-in table, overridden by ~/.agent-hover/agents.json). With the
// cursor on that mark, the hover frame shows the agent, model, CPU and memory instead of the screen;
// a red flame marks an agent that is not working but uses much CPU.
// Edge bar: drag the pill past the right edge of the screen (by panel.dock_px) and hold it there for
// panel.dock_delay_ms (an accent border then shows that a release docks it); release: the panel
// becomes a thin bar in the color of the most urgent state (waiting > done > working). Hover the bar
// for the full panel; drag the bar or the pill away from the edge to undock.
// Magnet: a dragged panel within panel.magnet_px of a screen edge snaps flush to it (also a panel
// just pulled out of the bar). Hold ⌥ (Option) while dragging: no magnet.
// Search: the magnifier on the open list starts search mode: the panel takes the keyboard and
// filters the rows by tab name and agent folder; the "chat" switch also searches the chat text
// (agent_hover/search.py). Recently closed agents (panel.closed_days) that match are listed under
// "Closed"; a click opens a new tab in its folder with the resume command typed (not run). Esc, a click outside or a click on a row ends it;
// Enter raises the first row.
// Click a row: ask the daemon to raise that tab (unbury, select, bring iTerm2 front).
// Hover a row: a pin icon (pin / unpin), an eye-slash icon (hide now: buried until its state
// changes), and a close icon (×) on local done/idle/ended rows (with confirm dialog) at the end of
// the row; right-click shows the same as a menu, and the header has a bulk close-idle icon.
// Drag a local row to another row (agent-bus): that session becomes a worker of the other row's team. A
// target with no team becomes its lead first. A label at the cursor tells the result before the release.
// Remote rows of a trusted device (config.json "trusted") have the same team actions, drag and close.
// Hotkey (panel.hotkey, default ctrl+opt+space): open the list in search mode from anywhere.
// Stale tabs (done or idle for more than panel.fold_idle_h hours) fold into one line at the end.
//
// Data: reads ~/.agent-hover/panel.json (written by the daemon each second).
// Clicks: writes ~/.agent-hover/requests/<uuid>.json (the daemon handles it within 0.2 s).
// The panel never takes keyboard focus (non-activating), and has no Dock icon.
//
// Build: swiftc -O -swift-version 5 panel/AgentHoverPanel.swift -o .build/agent-hover-panel

import AppKit
import Carbon.HIToolbox

let realHomeDir: URL = {
    if let r = ProcessInfo.processInfo.environment["AGY_PROFILE_REAL_HOME"], !r.isEmpty {
        var isDir: ObjCBool = false
        if FileManager.default.fileExists(atPath: r, isDirectory: &isDir), isDir.boolValue {
            return URL(fileURLWithPath: r, isDirectory: true)
        }
    }
    return FileManager.default.homeDirectoryForCurrentUser
}()
let home: URL = {
    if let h = ProcessInfo.processInfo.environment["AGENT_HOVER_HOME"], !h.isEmpty {
        return URL(fileURLWithPath: h)
    }
    return realHomeDir.appendingPathComponent(".agent-hover")
}()
let panelFile = home.appendingPathComponent("panel.json")
let posFile = home.appendingPathComponent("panel-pos.json")
let requestDir = home.appendingPathComponent("requests")
let requestSock = home.appendingPathComponent("requests.sock")
let agentsFile = home.appendingPathComponent("agents.json")
let configFile = home.appendingPathComponent("config.json")
let peekFile = home.appendingPathComponent("peek.json")

// Agent mark by process name: a short text mark and a color ("#RRGGBB", or "gray").
// ~/.agent-hover/agents.json overrides or adds entries:
//   {"codex": {"mark": ">_", "color": "#8E8E93"}}
let builtinMarks: [String: (mark: String, color: String)] = [
    "claude": ("✳", "#D97757"),
    "codex": (">_", "gray"),
    "agy": ("▲", "#4C8BF5"),
    "gemini": ("✦", "#4285F4"),
    "cursor-agent": ("⬢", "gray"),
    "copilot": ("cp", "#8957E5"),
    "aider": ("ai", "#3FB950"),
    "opencode": ("oc", "gray"),
    "qwen": ("Q", "#7C5CFF"),
]
var agentMarks = builtinMarks
var agentsFileDate: Date?

/// Reload agents.json when its modification time changes (or it goes away).
@discardableResult
func reloadAgentMarks() -> Bool {
    let date = (try? FileManager.default.attributesOfItem(atPath: agentsFile.path))?[.modificationDate] as? Date
    if date == agentsFileDate { return false }
    agentsFileDate = date
    var marks = builtinMarks
    if let data = try? Data(contentsOf: agentsFile),
       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: [String: String]] {
        for (agent, v) in obj {
            marks[agent] = (v["mark"] ?? marks[agent]?.mark ?? String(agent.prefix(1)),
                            v["color"] ?? marks[agent]?.color ?? "gray")
        }
    }
    agentMarks = marks
    return true
}

func color(hex: String) -> NSColor {
    let s = hex.hasPrefix("#") ? String(hex.dropFirst()) : hex
    guard s.count == 6, let v = UInt32(s, radix: 16) else { return infoColor }
    return NSColor(srgbRed: CGFloat(v >> 16 & 0xFF) / 255, green: CGFloat(v >> 8 & 0xFF) / 255,
                   blue: CGFloat(v & 0xFF) / 255, alpha: 1)
}

/// The agent's mark; an unknown agent gets its first letter in gray.
func agentBadge(_ agent: String) -> NSAttributedString {
    let m = agentMarks[agent] ?? (String(agent.prefix(1)), "gray")
    return text(m.mark, color(hex: m.color), bold: true, size: 11)
}

struct Row: Decodable {
    let session: String
    let name: String
    let agent: String
    let state: String
    let detail: String?
    let since: Double
    let last: Double?  // time of the latest hook event (older daemons do not send it)
    var buried: Bool
    let focused: Bool
    let question: String?  // what a waiting agent asks (older daemons do not send it)
    let cwd: String?       // the agent's folder (older daemons do not send it)
    let agent_session: String?  // the agent's own session ID: a row drop names it
    var pinned: Bool?      // pinned in the panel: never parked
    let hidden: Bool?      // hidden by hand in the panel: buried until its state changes
    let model: String?     // the model from the agent's transcript, e.g. "gpt-5.6-sol (openai)"
    let unseen: Bool?      // done, and the person has not looked at the tab since
    let cpu: Double?       // % CPU of the agent's process tree (agent, MCP servers, its commands)
    let mem_mb: Double?    // memory of that tree, MB
    let hot: Bool?         // not working, but high CPU for minutes (daemon cpu_hot_pct / cpu_hot_min)
    let resets_at: Double? // waiting on a Codex usage limit: when it resets (Unix time)
    let host: String?      // an agent in a tmux pane of a remote host (config.json "remote"): the host
    let bus_ok: Bool?      // remote rows: the bus command is installed on that host
    let trusted: Bool?     // remote rows: a trusted device, the panel can act on it (trusted.py)
    let permissions: [String]? // remote rows: effective capabilities ("observe", "file_drop", "team", "close", "full")
    let can_team: Bool?    // remote rows: team actions and row drag allowed
    let can_close: Bool?   // remote rows: close pane allowed
    let can_file_drop: Bool? // remote rows: file drop onto row allowed
    let win_native: Bool?  // remote rows: native Windows session on a dual-store WindowsHost
    let place: String?     // that pane's tmux session and window, e.g. "a:3"
    let quota: Quota?      // the agent's usage limits (daemon quota.py), as of quota.ts
    let status: AgentStatus?  // model, effort and context use of the agent session (quota.py)
    let subagents: Subagents? // the session's subagents (subagents.py)
    let bus: BusInfo?      // agent-bus node and team membership (bus.py)
    let asleep_s: Double?  // time the Mac slept since `last` (lid closed): not idle time (sleeps.py)
    let order: [Double]?   // place in the tab bars (daemon tab_order), compared as a list; older daemons: none

    func allows(_ cap: String) -> Bool {
        if host == nil { return true }
        guard trusted == true else { return false }
        if let perms = permissions {
            return perms.contains(cap) || perms.contains("full")
        }
        return true
    }

    var canTeamAct: Bool { host == nil || (trusted == true && (can_team ?? allows("team"))) }
    var canCloseFarCap: Bool { host != nil && trusted == true && (can_close ?? allows("close")) }
    var canFileDropCap: Bool {
        if host == nil { return true }
        if let explicit = can_file_drop { return explicit }
        if let perms = permissions { return perms.contains("file_drop") || perms.contains("full") }
        return true
    }
    var winNative: Bool? { win_native }
    var effectiveBusScope: String? { bus?.scope ?? (win_native == true ? "windows" : nil) }
    var canAct: Bool { canTeamAct }
}

struct RemotePresence: Decodable {
    let kind: String
    let role: String
    let lead: String?
    let cwd: String?
}

struct BusInfo: Decodable {
    let name: String
    let role: String       // "orchestrator" or "worker"
    let team: String?      // orchestrator's bus name, or nil when unassigned
    let team_name: String? // optional custom display name set on the orchestrator
    let lead: String?      // worker's lead bus name
    let lead_kind: String? // orchestrator's agent kind (for verifying worker-initiated bus_team)
    let lead_native_id: String? // orchestrator's native_id (for verifying worker-initiated bus_team)
    let native_id: String? // bound session/thread/conversation id for verifying actions
    let session_verified: Bool? // true only when matched by (agent, agent_session), not term_slot fallback
    let device: String?    // remote host's agent-bus device_id (for SSH remote rows)
    let scope: String?     // "windows": the bus of a Windows PC, not the one in its WSL
    let join_lead: String? // SSH remote rows: the lead that a local session gets by a drop on this row
    let remote_presence: RemotePresence?  // matching local bus.db remote_sessions metadata
    let label: String?
    let tasks: Int?        // total open bus tasks naming this node
    let worker_tasks: Int? // open tasks where this node is assignee or owner (bus rm)
    let created_tasks: Int? // open tasks created by this node (bus end --cancel-open)

    /// The address for a file drop on this row, or nil when bus.py would refuse the send.
    func dropAddress(host: String?) -> String? {
        if let h = host, !h.isEmpty {
            guard let dev = device, !dev.isEmpty, dev != "local",
                  let rp = remote_presence, !rp.kind.isEmpty, !rp.role.isEmpty else { return nil }
            return "\(dev)/@\(name)"
        }
        guard session_verified == true, let nid = native_id, !nid.isEmpty else { return nil }
        return "@\(name)"
    }
}

struct Subagents: Decodable {
    let running: [SubagentRun]
    let recent: [SubagentRun]?  // the last ones that ended, newest first
    let done: Int
}

struct SubagentRun: Decodable {
    let kind: String
    let what: String
    let since: Double
    let ended: Double?     // last write to its log
    let model: String?
    let tool: String?      // its last tool call
    let message: String?   // its last message
    let waiting: Bool?     // agy 1.6.0: paused waiting for tool approval
}

struct AgentStatus: Decodable {
    let model: String?
    let effort: String?
    let ctx: Double?       // context window used, percent
    let tok_in: Double?
    let tok_out: Double?
    let ts: Double?
}

struct Quota: Decodable {
    struct Window: Decodable {
        let label: String     // "5h", "7d"
        let used: Double      // percent
        let resets_at: Double?
    }
    let windows: [Window]
    let ts: Double?           // time of the data: the agent's last turn or status line
}

/// Agent sessions that were open before a restart (reboot, logout, iTerm2 quit), from the daemon
/// (agent_hover/reopen.py). The panel offers to reopen them.
struct ReopenOffer: Decodable {
    struct Item: Decodable {
        let agent: String
        let agent_session: String
        let name: String?
        let cwd: String?
    }
    let ended: Double?  // the last heartbeat of the run before
    let sessions: [Item]
}

struct BusRemoteSession: Decodable {
    let device: String
    let address: String
    let kind: String
    let role: String
    let lead: String?
    let cwd: String?
    let state: String?
    let updated_at: Double?
    let join_lead: String?      // the lead that a local session gets by a drop on this row
    let can_file_drop: Bool?    // false when matching configured host lacks "file_drop" permission

    var acceptsDrop: Bool { !kind.isEmpty && !role.isEmpty && can_file_drop != false }  // bus.py refuses a send without them
}

/// Format an agent-bus lead address: bare local `lead` -> `@lead`, remote `dev/@lead` -> `dev/@lead`.
struct HostLead: Decodable {
    let host: String
    let trusted: Bool
    let device: String?    // nil: that host has no own agent-bus device name
    let scope: String?     // "windows" or "wsl" on dual-store WindowsHost; nil on POSIX Host
    let name: String
    let agent: String
    let native_id: String
    let team_name: String?
}

/// A live lead: where it is and which session it is, so that the daemon can check that it is still the same.
struct LeadRef {
    let name: String       // on this Mac or on `host`: bare. No known host: "<device>/@<name>"
    let host: String?      // the remote host, when the panel knows it
    let scope: String?     // "windows" or "wsl" on dual-store WindowsHost; nil otherwise
    let address: String?   // as this Mac names it (bus_leads); nil: only for sessions on the same host
    let binding: [String]? // [agent, session ID]
    let teamName: String?
    var key: String { host.map { "\($0):\(scope ?? ""):\(name)" } ?? name }
}

/// One choice in a menu of leads: the fields of the request that name it.
struct LeadChoice {
    let ref: LeadRef
    let title: String
    let remote: Bool
    let fields: [String: Any]
    let current: Bool
}

func formatLead(_ lead: String) -> String {
    lead.contains("/") ? lead : "@\(lead)"
}

struct BusNotice: Decodable {
    let text: String
    let ok: Bool
    let ts: Double
}

struct Snapshot: Decodable {
    let ts: Double
    let apply: Bool
    let update: Bool?  // the opt-in update check found a newer version (./run.sh update)
    let rows: [Row]
    let reopen: ReopenOffer?
    let bus_leads: [String]?           // live agent-bus orchestrator names (bus.py)
    let bus_lead_bindings: [String: [String]]?  // live local lead name -> [agent, session ID]
    let bus_host_leads: [HostLead]?    // live leads on the remote hosts, also those with no row (trusted.py)
    let bus_team_names: [String: String]?  // live orchestrator name -> custom team name
    let bus_available: Bool?           // true when the local `bus` CLI is installed
    let bus_root: String?              // the agent-bus folder that the daemon reads; a file send must use the same one
    let bus_remote: [BusRemoteSession]?    // live cross-device agent-bus sessions (read-only)
    let bus_notice: BusNotice?         // transient agent-bus action feedback (daemon.py)
}

// Sizes follow config.json "panel": {"font_size": 12, "list_width": 440}; 12 is the base size.
var fontSize: CGFloat = 12
var listWidth: CGFloat = 440
var hoverMs: Double = 120  // hover intent: the cursor must rest this long before the list opens
var hotkeySpec = "ctrl+opt+space"  // "" or "off": no hotkey
var foldIdleH: Double = 12  // 0: never fold
var foldWaitingH: Double = 24  // a question unanswered this long also folds; 0: never
var closedDays: Double = 7  // search also lists agents closed in the last N days; 0: off
var dockPx: CGFloat = 4  // the dock zone: the drag pushes the panel this far past the screen's right edge
var dockDelayMs: Double = 500  // a drag must stay in the dock zone this long before a release docks
var magnetPx: CGFloat = 24  // a dragged panel this close to a screen edge snaps flush to it; 0: off
var dragExpandPx: CGFloat = 120  // proximity around collapsed pill/bar that expands panel during a file drag
var rowDragMode = false  // true while a row is dragged to another row: freezes rows, disables hover
var fileDragMode = false  // true during an active file drag: freezes rows, disables hover/click/menus
func fs(_ base: CGFloat) -> CGFloat { (base * fontSize / 12).rounded() }
var pillHeight: CGFloat { fs(26) }
var rowHeight: CGFloat { fs(22) }
var configFileDate: Date?

/// Reload config.json when it changes. Returns true when the panel sizes changed.
func reloadPanelConfig() -> Bool {
    let date = (try? FileManager.default.attributesOfItem(atPath: configFile.path))?[.modificationDate] as? Date
    if date == configFileDate { return false }
    configFileDate = date
    var size: CGFloat = 12, width: CGFloat = 440
    if let data = try? Data(contentsOf: configFile),
       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
       let panelCfg = obj["panel"] as? [String: Any] {
        if let v = panelCfg["font_size"] as? Double { size = CGFloat(min(24, max(9, v))) }
        if let v = panelCfg["list_width"] as? Double { width = CGFloat(min(1200, max(280, v))) }
        hoverMs = min(1000, max(0, panelCfg["hover_ms"] as? Double ?? 120))
        hotkeySpec = panelCfg["hotkey"] as? String ?? "ctrl+opt+space"
        foldIdleH = max(0, panelCfg["fold_idle_h"] as? Double ?? 12)
        foldWaitingH = max(0, panelCfg["fold_waiting_h"] as? Double ?? 24)
        closedDays = max(0, panelCfg["closed_days"] as? Double ?? 7)
        dockPx = CGFloat(min(200, max(0, panelCfg["dock_px"] as? Double ?? 4)))
        dockDelayMs = min(5000, max(0, panelCfg["dock_delay_ms"] as? Double ?? 500))
        magnetPx = CGFloat(min(200, max(0, panelCfg["magnet_px"] as? Double ?? 24)))
        dragExpandPx = CGFloat(min(400, max(0, panelCfg["drag_expand_px"] as? Double ?? 120)))
    } else {
        hoverMs = 120
        hotkeySpec = "ctrl+opt+space"
        foldIdleH = 12
        foldWaitingH = 24
        closedDays = 7
        dockPx = 4
        dockDelayMs = 500
        magnetPx = 24
        dragExpandPx = 120
    }
    let changed = size != fontSize || width != listWidth
    fontSize = size
    listWidth = width
    return changed
}
let pad: CGFloat = 8
// Gray text, brighter than .secondaryLabelColor (hard to read on the HUD background).
let infoColor = NSColor.labelColor.withAlphaComponent(0.8)  // state, age, counts, marks
let dimColor = NSColor.labelColor.withAlphaComponent(0.6)   // buried tab names, "dry run"

/// The state mark as text: a waiting agent gets a question icon (SF Symbol), the others a glyph.
func stateGlyph(_ state: String, size: CGFloat = 12) -> NSAttributedString {
    let (g, c) = mark(state)
    if state == "waiting",
       let img = NSImage(systemSymbolName: "questionmark.circle.fill", accessibilityDescription: "waiting")?
           .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: fs(size), weight: .bold)
               .applying(NSImage.SymbolConfiguration(paletteColors: [.white, .systemOrange]))) {
        let a = NSTextAttachment()
        a.image = img
        a.bounds = NSRect(x: 0, y: -2, width: img.size.width, height: img.size.height)
        return NSAttributedString(attachment: a)
    }
    return text(g, c, bold: true, size: size)
}

func mark(_ state: String) -> (String, NSColor) {
    switch state {
    case "waiting": return ("●", .systemOrange)
    case "done": return ("✓", .systemGreen)
    case "working": return ("◐", .systemYellow)
    default: return ("○", infoColor)
    }
}

/// Always 3 characters ("  5s", " 42m"), padded with figure spaces: with monospaced digits the
/// width stays the same each second, so the pill does not change its width as the time counts.
func age(_ since: Double) -> String {
    let s = max(0, Date().timeIntervalSince1970 - since)
    let v = s < 60 ? "\(Int(s))s" : s < 3600 ? "\(Int(s / 60))m" : "\(Int(s / 3600))h"
    return String(repeating: "\u{2007}", count: max(0, 3 - v.count)) + v
}

func text(_ s: String, _ color: NSColor, bold: Bool = false, size: CGFloat = 12) -> NSAttributedString {
    NSAttributedString(string: s, attributes: [
        .font: NSFont.monospacedDigitSystemFont(ofSize: fs(size), weight: bold ? .bold : .regular),
        .foregroundColor: color,
    ])
}

// Spaces: the private SkyLight calls that Hammerspoon's hs.spaces also uses (read only).
@_silgen_name("CGSMainConnectionID") func CGSMainConnectionID() -> Int32
@_silgen_name("CGSCopyManagedDisplaySpaces") func CGSCopyManagedDisplaySpaces(_ cid: Int32) -> CFArray

/// True when the active Space of the screen's display is that display's first desktop Space
/// (type 0; a full-screen app Space is type 4). nil when unknown: the caller then shows the panel.
func onFirstSpace(of screen: NSScreen?) -> Bool? {
    guard let displays = CGSCopyManagedDisplaySpaces(CGSMainConnectionID()) as? [[String: Any]],
          var d = displays.first else { return nil }
    if displays.count > 1, let screen = screen,
       let num = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber,
       let uuid = CGDisplayCreateUUIDFromDisplayID(num.uint32Value)?.takeRetainedValue(),
       let match = displays.first(where: {
           ($0["Display Identifier"] as? String) == (CFUUIDCreateString(nil, uuid) as String?)
       }) {
        d = match
    }
    guard let current = (d["Current Space"] as? [String: Any])?["ManagedSpaceID"] as? Int,
          let spaces = d["Spaces"] as? [[String: Any]],
          let first = spaces.first(where: { ($0["type"] as? Int) == 0 })?["ManagedSpaceID"] as? Int
    else { return nil }
    return current == first
}

final class Panel: NSPanel {
    var allowKey = false  // true only in search mode, so the search field can take the keyboard
    var onMouseDown: (() -> Void)?  // any click on the panel (it ends the limit-over blink)
    override var canBecomeKey: Bool { allowKey }
    override var canBecomeMain: Bool { false }
    override func sendEvent(_ event: NSEvent) {
        if event.type == .leftMouseDown || event.type == .rightMouseDown { onMouseDown?() }
        super.sendEvent(event)
    }
}

/// The collapsed pill: the most recent tab and the counts. A drag moves the panel;
/// a click (no move) raises the pill's tab.
final class PillView: NSView {
    var content = NSAttributedString()
    var onDragBegin: (() -> Void)?
    var onDragMove: ((NSPoint) -> NSPoint)?
    var onDragEnd: (() -> Void)?
    var onClick: (() -> Void)?
    var onCloseIdle: (() -> Void)?
    var closableIdleCount = 0
    weak var menuDelegate: NSMenuDelegate?

    override func draw(_ dirtyRect: NSRect) {
        let size = content.size()
        content.draw(at: NSPoint(x: bounds.maxX - size.width - pad - 2, y: (bounds.height - size.height) / 2))
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseDown(with event: NSEvent) {
        if fileDragMode { return }
        if let win = window {
            dragLoop(win, onBegin: onDragBegin, onMove: onDragMove, onEnd: onDragEnd, onClick: onClick)
        }
    }

    override func menu(for event: NSEvent) -> NSMenu? {
        if fileDragMode { return nil }
        guard closableIdleCount > 0, onCloseIdle != nil else { return nil }
        let m = NSMenu()
        m.delegate = menuDelegate
        let item = NSMenuItem(title: "Close idle tabs… (\(closableIdleCount))", action: #selector(closeIdle), keyEquivalent: "")
        item.target = self
        item.image = NSImage(systemSymbolName: "xmark.circle", accessibilityDescription: nil)
        m.addItem(item)
        return m
    }

    @objc func closeIdle() { onCloseIdle?() }
}

/// Own drag loop (not performDrag), so a click and a drag can be told apart. The 1 s refresh
/// timer does not run in this loop, so it cannot move the panel back during the drag. The loop
/// also wakes every 50 ms with no mouse event, so onMove can time how long the panel rests.
/// onMove gets the raw position (where the cursor drags the panel) and returns where to put it
/// (the magnet), so the panel moves once per tick, with no jitter.
/// onBegin may resize the window (the edge bar turns into the pill): the move goes on from there.
func dragLoop(_ win: NSWindow, onBegin: (() -> Void)?, onMove: ((NSPoint) -> NSPoint)?, onEnd: (() -> Void)?,
              onClick: (() -> Void)?) {
    var start = NSEvent.mouseLocation
    var origin = win.frame.origin
    var moved = false
    while true {
        let e = win.nextEvent(matching: [.leftMouseDragged, .leftMouseUp], until: Date(timeIntervalSinceNow: 0.05),
                              inMode: .eventTracking, dequeue: true)
        let p = NSEvent.mouseLocation
        if !moved && hypot(p.x - start.x, p.y - start.y) > 3 {
            moved = true
            onBegin?()
            if win.frame.origin != origin {  // resized by onBegin: keep the cursor's place on the panel
                origin = NSPoint(x: p.x - win.frame.width + 12, y: p.y - win.frame.height + 8)
                start = p
            }
        }
        if moved {
            let raw = NSPoint(x: origin.x + p.x - start.x, y: origin.y + p.y - start.y)
            let to = onMove?(raw) ?? raw
            if to != win.frame.origin { win.setFrameOrigin(to) }
        }
        if e?.type == .leftMouseUp { break }
    }
    if moved { onEnd?() } else { onClick?() }
}

/// The edge bar. A drag pulls the panel out (as the pill); see Controller.dragMoved for the rule.
final class BarView: NSView {
    var onDragBegin: (() -> Void)?
    var onDragMove: ((NSPoint) -> NSPoint)?
    var onDragEnd: (() -> Void)?

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseDown(with event: NSEvent) {
        if fileDragMode { return }
        if let win = window { dragLoop(win, onBegin: onDragBegin, onMove: onDragMove, onEnd: onDragEnd, onClick: nil) }
    }
}

/// A recently closed agent from the search (agent_hover/search.py --closed).
struct ClosedHit {
    let name: String
    let agent: String
    let agentSession: String
    let cwd: String
    let last: Double
    let resume: String
    let note: String?  // the chat snippet, or the folder when only the folder matched
}

/// One closed agent in the search results, dimmed. A click resumes it in a new tab (Controller.resume).
final class ClosedRowView: NSView {
    let hit: ClosedHit
    let onClick: (ClosedHit) -> Void
    private var hover = false

    init(hit: ClosedHit, frame: NSRect, onClick: @escaping (ClosedHit) -> Void) {
        self.hit = hit
        self.onClick = onClick
        super.init(frame: frame)
        toolTip = "Click: a new tab in its folder, with this command typed (press Enter to run it)\n\(hit.resume)"
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                       owner: self, userInfo: nil))
    }

    required init?(coder: NSCoder) { fatalError() }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseEntered(with event: NSEvent) { if fileDragMode { return }; hover = true; needsDisplay = true }
    override func mouseExited(with event: NSEvent) { if fileDragMode { return }; hover = false; needsDisplay = true }
    override func mouseDown(with event: NSEvent) { if fileDragMode { return }; onClick(hit) }

    override func draw(_ dirtyRect: NSRect) {
        if hover {
            NSColor.selectedContentBackgroundColor.withAlphaComponent(0.35).setFill()
            NSBezierPath(roundedRect: bounds.insetBy(dx: 4, dy: 1), xRadius: 5, yRadius: 5).fill()
        }
        let y = (bounds.height - fs(15)) / 2
        drawCentered(text("○", dimColor), centerX: pad + fs(20), y: y)
        let ageText = text(age(hit.last), dimColor, size: 11)
        ageText.draw(at: NSPoint(x: bounds.width - pad - ageText.size().width, y: y + 1))
        drawCentered(agentBadge(hit.agent), centerX: bounds.width - pad - ageColumnW - 6 - markColumnW / 2, y: y + 1)
        let rightW = ageColumnW + 6 + markColumnW
        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        let s = NSMutableAttributedString(string: hit.name, attributes: [
            .font: NSFont.systemFont(ofSize: fs(12)), .foregroundColor: dimColor, .paragraphStyle: style,
        ])
        if let note = hit.note {
            s.append(NSAttributedString(string: "  \(note)", attributes: [
                .font: NSFont.systemFont(ofSize: fs(11)), .foregroundColor: infoColor, .paragraphStyle: style,
            ]))
        }
        s.draw(in: NSRect(x: pad + fs(32), y: y, width: bounds.width - rightW - pad * 2 - fs(40), height: fs(16)))
    }
}

/// The line at the top of the list when agents were open before a restart. A click opens the
/// confirm dialog (Controller.confirmReopen). The x at its end hides the line (Controller.dismissReopen).
final class ReopenLineView: NSView {
    let count: Int
    let ended: Double?
    let onClick: () -> Void
    let onDismiss: () -> Void
    private var hover = false

    init(count: Int, ended: Double?, frame: NSRect, onDismiss: @escaping () -> Void, onClick: @escaping () -> Void) {
        self.count = count
        self.ended = ended
        self.onDismiss = onDismiss
        self.onClick = onClick
        super.init(frame: frame)
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .mouseMoved, .activeAlways,
                                                              .inVisibleRect], owner: self, userInfo: nil))
        toolTip = "Click: choose the agents to reopen\n×: hide this line (./run.sh reopen still lists them)"
    }

    private var dismissRect: NSRect {
        NSRect(x: bounds.width - pad - fs(26), y: 0, width: fs(24), height: bounds.height)
    }

    /// As in RowView: read at draw time, since the views are rebuilt each second.
    private var cursor: NSPoint? {
        if fileDragMode || rowDragMode { return nil }
        guard let w = window else { return nil }
        let p = convert(w.mouseLocationOutsideOfEventStream, from: nil)
        return bounds.contains(p) ? p : nil
    }

    required init?(coder: NSCoder) { fatalError() }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseEntered(with event: NSEvent) { if fileDragMode { return }; hover = true; needsDisplay = true }
    override func mouseExited(with event: NSEvent) { if fileDragMode { return }; hover = false; needsDisplay = true }
    override func mouseMoved(with event: NSEvent) { if fileDragMode { return }; needsDisplay = true }
    override func mouseDown(with event: NSEvent) {
        if fileDragMode { return }
        if dismissRect.contains(convert(event.locationInWindow, from: nil)) { onDismiss() } else { onClick() }
    }

    override func draw(_ dirtyRect: NSRect) {
        let c = cursor
        if !fileDragMode && (hover || c != nil) {
            NSColor.selectedContentBackgroundColor.withAlphaComponent(0.35).setFill()
            NSBezierPath(roundedRect: bounds.insetBy(dx: 4, dy: 1), xRadius: 5, yRadius: 5).fill()
        }
        let onX = c.map { dismissRect.contains($0) } ?? false
        if onX {
            NSColor.labelColor.withAlphaComponent(0.12).setFill()
            NSBezierPath(roundedRect: dismissRect.insetBy(dx: 1, dy: 2), xRadius: 4, yRadius: 4).fill()
        }
        if let img = rowIcon("xmark", onX ? .labelColor : infoColor) {
            img.draw(in: NSRect(x: dismissRect.midX - img.size.width / 2, y: (bounds.height - img.size.height) / 2,
                                width: img.size.width, height: img.size.height))
        }
        let y = (bounds.height - fs(15)) / 2
        drawCentered(text("↻", .systemBlue, bold: true), centerX: pad + fs(20), y: y)
        let s = NSMutableAttributedString(attributedString: text(
            "Reopen \(count) agent\(count > 1 ? "s" : "") open before the restart", .labelColor))
        if let t = ended, t > 0 { s.append(text("  \(age(t).trimmingCharacters(in: .whitespaces)) ago · click to choose", infoColor, size: 11)) }
        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        s.addAttribute(.paragraphStyle, value: style, range: NSRange(location: 0, length: s.length))
        let x = pad + fs(32)
        s.draw(in: NSRect(x: x, y: y, width: max(0, dismissRect.minX - fs(4) - x), height: fs(16)))
    }
}

/// The "Closed" heading above the closed agents in the search results.
final class HeadingView: NSView {
    let label: String
    init(label: String, frame: NSRect) {
        self.label = label
        super.init(frame: frame)
    }
    required init?(coder: NSCoder) { fatalError() }
    override func draw(_ dirtyRect: NSRect) {
        let t = text(label, infoColor, bold: true, size: 11)
        t.draw(at: NSPoint(x: pad + fs(14), y: (bounds.height - t.size().height) / 2))
    }
}

/// Transient 1-line feedback banner for agent-bus actions (e.g., Make lead sent / busy error).
final class NoticeView: NSView {
    let notice: BusNotice
    let onClick: (() -> Void)?  // set: the notice stays until this click
    let waiting: Int  // more kept notices behind this one
    init(notice: BusNotice, waiting: Int = 0, frame: NSRect, onClick: (() -> Void)? = nil) {
        self.notice = notice
        self.waiting = waiting
        self.onClick = onClick
        super.init(frame: frame)
        toolTip = notice.text + (onClick == nil ? "" : "\nClick: hide this message")
    }
    required init?(coder: NSCoder) { fatalError() }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseDown(with event: NSEvent) { if !fileDragMode { onClick?() } }
    override func draw(_ dirtyRect: NSRect) {
        let accent: NSColor = notice.ok ? .systemGreen : .systemOrange
        accent.withAlphaComponent(0.14).setFill()
        NSBezierPath(roundedRect: bounds.insetBy(dx: 6, dy: 2), xRadius: 5, yRadius: 5).fill()
        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        let prefix = (onClick == nil ? "" : "× ") + (notice.ok ? "✓ " : "! ") + (waiting > 0 ? "(+\(waiting)) " : "")
        let s = NSMutableAttributedString(string: prefix, attributes: [
            .font: NSFont.systemFont(ofSize: fs(11), weight: .semibold), .foregroundColor: accent, .paragraphStyle: style,
        ])
        s.append(NSAttributedString(string: notice.text, attributes: [
            .font: NSFont.systemFont(ofSize: fs(11)), .foregroundColor: NSColor.labelColor, .paragraphStyle: style,
        ]))
        let rect = NSRect(x: pad + fs(6), y: (bounds.height - fs(14)) / 2, width: max(0, bounds.width - pad * 2 - fs(12)), height: fs(15))
        s.draw(in: rect)
    }
}

/// Cross-device agent-bus session row (from bus.db remote_sessions).
/// Non-clickable, but accepts dropped files during an active file drag.
final class RemoteBusRowView: NSView {
    let item: BusRemoteSession
    var dropHighlight = false

    init(item: BusRemoteSession, frame: NSRect) {
        self.item = item
        super.init(frame: frame)
    }

    required init?(coder: NSCoder) { fatalError() }

    override func draw(_ dirtyRect: NSRect) {
        if dropHighlight {
            let rect = bounds.insetBy(dx: 4, dy: 1)
            let path = NSBezierPath(roundedRect: rect, xRadius: 5, yRadius: 5)
            NSColor.controlAccentColor.withAlphaComponent(0.28).setFill()
            path.fill()
            NSColor.controlAccentColor.withAlphaComponent(0.9).setStroke()
            path.lineWidth = 1.5
            path.stroke()
        }
        let y = (bounds.height - fs(15)) / 2
        let st = (item.state ?? "?").lowercased()
        let glyph: NSAttributedString
        switch st {
        case "busy": glyph = stateGlyph("working")
        case "idle", "live": glyph = stateGlyph("idle")
        default: glyph = text("?", dimColor, bold: true)
        }
        drawCentered(glyph, centerX: pad + fs(20), y: y)

        var rightW = ageColumnW + 6 + markColumnW
        if let t = item.updated_at, t > 0 {
            let ageText = text(age(t), infoColor, size: 11)
            ageText.draw(at: NSPoint(x: bounds.width - pad - ageText.size().width, y: y + 1))
        }
        let markX = bounds.width - pad - ageColumnW - 6 - markColumnW / 2
        drawCentered(agentBadge(item.kind), centerX: markX, y: y + 1)
        if let icon = hostIcon() {
            let x = bounds.width - pad - rightW - icon.size.width - 2
            icon.draw(in: NSRect(x: x, y: (bounds.height - icon.size.height) / 2,
                                 width: icon.size.width, height: icon.size.height))
            rightW += icon.size.width + 4
        }

        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        let s = NSMutableAttributedString(string: "\(item.device)/\(item.address)", attributes: [
            .font: NSFont.systemFont(ofSize: fs(12)), .foregroundColor: dimColor, .paragraphStyle: style,
        ])
        let roleWord: String = {
            if item.role == "orchestrator" { return "lead" }
            if item.role == "worker", let l = item.lead, !l.isEmpty { return "worker of \(formatLead(l))" }
            return item.role
        }()
        let meta = [roleWord, item.state ?? "?"].filter { !$0.isEmpty }.joined(separator: " · ")
        if !meta.isEmpty {
            s.append(NSAttributedString(string: "  \(meta)", attributes: [
                .font: NSFont.systemFont(ofSize: fs(11)), .foregroundColor: infoColor, .paragraphStyle: style,
            ]))
        }
        let nameW = max(0, bounds.width - rightW - pad * 2 - fs(40))
        s.draw(in: NSRect(x: pad + fs(32), y: y, width: nameW, height: fs(16)))
    }
}

// Right-hand columns of a row: the widest time ("88m") and the agent mark.
var ageColumnW: CGFloat { ["88s", "88m", "88h"].map { text($0, .labelColor, size: 11).size().width }.max()! }
var markColumnW: CGFloat { fs(18) }

func drawCentered(_ s: NSAttributedString, centerX: CGFloat, y: CGFloat) {
    s.draw(at: NSPoint(x: centerX - s.size().width / 2, y: y))
}

/// A row's hover icon (SF Symbol): pin, unpin or hide.
func rowIcon(_ name: String, _ color: NSColor) -> NSImage? {
    NSImage(systemSymbolName: name, accessibilityDescription: nil)?
        .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: fs(11), weight: .regular)
            .applying(NSImage.SymbolConfiguration(paletteColors: [color])))
}

/// The pin mark for pinned rows (SF Symbol, tinted).
func pinIcon() -> NSImage? {
    NSImage(systemSymbolName: "pin.fill", accessibilityDescription: "pinned")?
        .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: fs(10), weight: .bold)
            .applying(NSImage.SymbolConfiguration(paletteColors: [.systemOrange])))
}

/// The hover frame's text when the cursor is on a row's agent mark (or its flame): agent, model,
/// CPU and memory. Not a tooltip: the rows are rebuilt each second, and the panel never takes
/// focus, so macOS tooltips do not show.
// The hover frame on the agent mark, in the style of the coralline status line: one pill per
// line (model, effort, context, 5h, 7d) with its colors (theme claude-coral), gauges ▰▱ and
// the same green / yellow / red at 50 % and 75 %. The other facts follow as plain lines.
func xterm(_ hex: UInt32) -> NSColor {
    NSColor(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255,
            blue: CGFloat(hex & 0xFF) / 255, alpha: 1)
}

let pillModel = xterm(0xD7875F), pillEffort = xterm(0xAF87FF), pillCtx = xterm(0x444444)
let pill5h = xterm(0x3A3A3A), pill7d = xterm(0x303030), pillSub = xterm(0x005F87), pillBus = xterm(0x2E5A4C)
let inkText = xterm(0xFFFFFF), inkDim = xterm(0x8A8A8A)
let subTag = NSAttributedString.Key("subagentTag")  // on an info frame line: subagent index, -1 = all
let keepOpenS = 0.4  // the info frame waits this long for the cursor that left the agent mark
let subAutoS = 1.5   // this long on the agent mark opens the subagent frame
let infoWidth: CGFloat = 340, subWidth: CGFloat = 420  // text width of the frames: the same for each row

func gaugeInk(_ pct: Double) -> NSColor { pct >= 75 ? xterm(0xD75F5F) : pct >= 50 ? xterm(0xD7AF5F) : xterm(0x87D787) }

func gaugeBar(_ pct: Double, width: Int = 5) -> String {
    let filled = max(0, min(width, Int((pct * Double(width) + 50) / 100)))
    return String(repeating: "▰", count: filled) + String(repeating: "▱", count: width - filled)
}

func tokens(_ n: Double) -> String {
    n >= 1_000_000 ? String(format: "%.1fM", n / 1_000_000) : n >= 1000 ? String(format: "%.1fk", n / 1000) : "\(Int(n))"
}

/// "22m", "1h05m", "2d07h" until t; "now" when past.
func countdown(_ t: Double) -> String {
    let diff = Int(t - Date().timeIntervalSince1970)
    if diff <= 0 { return "now" }
    let d = diff / 86400, h = diff % 86400 / 3600, m = diff % 3600 / 60
    return d > 0 ? String(format: "%dd%02dh", d, h) : h > 0 ? String(format: "%dh%02dm", h, m) : "\(m)m"
}

func clockText(_ t: Double) -> String {
    let f = DateFormatter()
    f.dateFormat = abs(t - Date().timeIntervalSince1970) > 20 * 3600 ? "EEE HH:mm" : "HH:mm"
    return f.string(from: Date(timeIntervalSince1970: t))
}

/// One pill line: [(text, ink)] on one background.
func pillLine(_ parts: [(String, NSColor)], _ bg: NSColor, bold: Bool = false) -> NSAttributedString {
    let s = NSMutableAttributedString()
    let font = NSFont.monospacedSystemFont(ofSize: fs(11.5), weight: bold ? .bold : .regular)
    for (t, ink) in [(" ", inkText)] + parts + [(" ", inkText)] {
        s.append(NSAttributedString(string: t, attributes: [.font: font, .foregroundColor: ink, .backgroundColor: bg]))
    }
    s.append(NSAttributedString(string: "\n", attributes: [.font: font]))
    return s
}

func shortAge(_ since: Double) -> String {
    age(since).trimmingCharacters(in: CharacterSet(charactersIn: "\u{2007}"))
}

func subagentTitle(_ r: SubagentRun) -> String {
    r.what.isEmpty ? r.kind : "\(r.kind): \(r.what)"
}

/// The subagent frame: one subagent (pick = its index in running), or all (pick = -1: the running
/// ones and the last that ended). Empty when there is nothing to show.
func styledSubagents(_ sub: Subagents, _ pick: Int) -> NSAttributedString {
    let one = sub.running.indices.contains(pick)
    let ordered = sub.running.filter { $0.waiting == true } + sub.running.filter { $0.waiting != true }
    let all = one ? [sub.running[pick]] : Array(ordered.prefix(6))
    let more = sub.running.count - all.count
    let s = NSMutableAttributedString()
    func line(_ t: String, _ color: NSColor, bold: Bool = false) {
        s.append(NSAttributedString(string: t + "\n", attributes: [
            .font: NSFont.systemFont(ofSize: fs(12), weight: bold ? .semibold : .regular), .foregroundColor: color]))
    }
    func block(_ r: SubagentRun, _ when: String, _ whenColor: NSColor = .secondaryLabelColor) {
        if s.length > 0 { line("", .labelColor) }
        line(subagentTitle(r), .labelColor, bold: true)
        line(([when] + (r.model.map { [$0] } ?? [])).joined(separator: " · "), whenColor)
        if let t = r.tool, !t.isEmpty { line("Tool: " + t, .labelColor) }
        if let m = r.message, !m.isEmpty { line(m, .labelColor) }
    }
    for r in all {
        if r.waiting == true {
            block(r, "● waiting for approval · \(shortAge(r.since))", .systemOrange)
        } else {
            block(r, "running \(shortAge(r.since))")
        }
    }
    if !one && more > 0 && !s.string.isEmpty { line("and \(more) more running", .secondaryLabelColor) }
    if !one { for r in sub.recent ?? [] { block(r, "ended \(shortAge(r.ended ?? r.since)) ago") } }
    if s.length > 0 { s.deleteCharacters(in: NSRange(location: s.length - 1, length: 1)) }  // the last newline
    return s
}

func styledInfo(_ row: Row) -> NSAttributedString {
    let s = NSMutableAttributedString()
    let st = row.status
    if let m = st?.model ?? row.model { s.append(pillLine([("◆ " + m.replacingOccurrences(of: "Claude ", with: ""), inkText)], pillModel, bold: true)) }
    if let e = st?.effort { s.append(pillLine([("ψ " + e, inkText)], pillEffort)) }
    if let c = st?.ctx, c > 0 || (st?.tok_in ?? 0) > 0 {  // empty: no request yet (coralline hides it too)
        var parts: [(String, NSColor)] = [("⬡ \(gaugeBar(c)) \(Int(c.rounded()))%", gaugeInk(c))]
        if let i = st?.tok_in, let o = st?.tok_out { parts.append(("  ↑\(tokens(i)) ↓\(tokens(o))", inkDim)) }
        s.append(pillLine(parts, pillCtx))
    }
    for w in row.quota?.windows ?? [] {
        if let r = w.resets_at, r <= Date().timeIntervalSince1970 {  // its use is no longer known
            s.append(pillLine([("\(w.label) reset at \(clockText(r))", inkDim)], w.label == "5h" ? pill5h : pill7d))
            continue
        }
        var parts: [(String, NSColor)] = [("\(w.label) \(gaugeBar(w.used)) \(Int(w.used.rounded()))%", gaugeInk(w.used))]
        if let r = w.resets_at { parts.append(("  ↺\(countdown(r)) · \(clockText(r))", inkDim)) }
        s.append(pillLine(parts, w.label == "5h" ? pill5h : pill7d))
    }
    if let sub = row.subagents {
        let waitCount = sub.running.filter { $0.waiting == true }.count
        var parts: [(String, NSColor)] = []
        if !sub.running.isEmpty { parts.append(("⑂ \(sub.running.count) running", inkText)) }
        if waitCount > 0 { parts.append((" · \(waitCount) waiting", xterm(0xFFD75F))) }
        if sub.done > 0 { parts.append((parts.isEmpty ? "⑂ \(sub.done) done" : " · \(sub.done) done", inkDim)) }
        let head = NSMutableAttributedString(attributedString: pillLine(parts, pillSub))
        head.addAttribute(subTag, value: -1, range: NSRange(location: 0, length: head.length))
        s.append(head)
        let font = NSFont.systemFont(ofSize: fs(12))
        let boldFont = NSFont.systemFont(ofSize: fs(12), weight: .semibold)
        let shown = (sub.running.indices.filter { sub.running[$0].waiting == true }
            + sub.running.indices.filter { sub.running[$0].waiting != true }).prefix(3)
        for i in shown {
            let r = sub.running[i]
            if r.waiting == true {
                s.append(NSAttributedString(string: "● ", attributes: [
                    .font: boldFont, .foregroundColor: NSColor.systemOrange, subTag: i]))
                s.append(NSAttributedString(string: subagentTitle(r), attributes: [
                    .font: boldFont, .foregroundColor: NSColor.labelColor, subTag: i]))
                s.append(NSAttributedString(string: " · waiting (\(shortAge(r.since)))\n", attributes: [
                    .font: font, .foregroundColor: NSColor.systemOrange, subTag: i]))
            } else {
                s.append(NSAttributedString(string: "▸ \(subagentTitle(r)) (\(shortAge(r.since)))\n", attributes: [
                    .font: font, .foregroundColor: NSColor.labelColor, subTag: i]))
            }
        }
        if sub.running.count > 3 {
            s.append(NSAttributedString(string: "▸ and \(sub.running.count - 3) more\n", attributes: [
                .font: font, .foregroundColor: NSColor.labelColor, subTag: -1]))
        }
    }
    if let b = row.bus {
        let busDim = xterm(0xB8D8CE)
        var parts: [(String, NSColor)] = []
        if let tn = b.team_name, !tn.isEmpty {
            parts.append(("◈ \(tn)", inkText))
            parts.append((" · @\(b.name)", busDim))
        } else {
            parts.append(("◈ @\(b.name)", inkText))
        }
        let roleText = b.role == "orchestrator" ? "lead" : (b.lead.map { "worker of \(formatLead($0))" } ?? "unassigned")
        parts.append((" · \(roleText)", busDim))
        if let lbl = b.label, !lbl.isEmpty { parts.append((" [\(lbl)]", busDim)) }
        if let n = b.tasks, n > 0 { parts.append((" · \(n) open", inkText)) }
        s.append(pillLine(parts, pillBus))
    }
    var plain = [String]()
    plain.append("Agent: \(row.agent)")
    if let h = row.host { plain.append("Host: \(h)" + (row.place.map { " (tmux \($0))" } ?? "")) }
    if let c = row.cpu { plain.append("CPU: \(Int(c.rounded()))% (with its MCP servers and commands)") }
    if let mb = row.mem_mb { plain.append("Memory: \(Int(mb)) MB") }
    if row.hot == true { plain.append("High CPU while not working: stuck, or a command still running") }
    if row.state == "waiting", let r = row.resets_at { plain.append(limitText(r)) }
    let now = Date().timeIntervalSince1970
    if let ts = row.quota?.ts, now - ts > 600 { plain.append("Quota as of \(clockText(ts))") }
    if let ts = st?.ts, now - ts > 600, st?.ctx != nil { plain.append("Context as of \(clockText(ts))") }
    let para = NSMutableParagraphStyle()
    para.paragraphSpacing = 3
    s.addAttribute(.paragraphStyle, value: para, range: NSRange(location: 0, length: s.length))
    s.append(NSAttributedString(string: plain.joined(separator: "\n"), attributes: [
        .font: NSFont.systemFont(ofSize: fs(12)), .foregroundColor: NSColor.labelColor]))
    return s
}

/// The x range (row coordinates) of a row's agent mark, and of the flame and host marks left of it
/// when shown.
func markHitRange(_ row: Row, width: CGFloat) -> ClosedRange<CGFloat> {
    let markX = width - pad - ageColumnW - 6 - markColumnW / 2
    let flameW = row.hot == true ? (flameIcon()?.size.width ?? 0) + 4 : 0
    let hostW = row.host != nil ? (hostIcon()?.size.width ?? 0) + 4 : 0
    return (markX - markColumnW / 2 - flameW - hostW)...(markX + markColumnW / 2)
}

/// The remote-host mark (SF Symbol): the agent runs in a tmux pane of another machine.
func hostIcon() -> NSImage? {
    NSImage(systemSymbolName: "server.rack", accessibilityDescription: "remote host")?
        .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: fs(10), weight: .regular)
            .applying(NSImage.SymbolConfiguration(paletteColors: [infoColor])))
}

/// "Usage limit: resets 19:42" before the reset, "... over since 19:42" after it. A reset more
/// than 20 h away (the weekly limit) also shows the day.
func limitText(_ resetsAt: Double) -> String {
    let date = Date(timeIntervalSince1970: resetsAt)
    let f = DateFormatter()
    f.dateFormat = abs(date.timeIntervalSinceNow) > 20 * 3600 ? "EEE HH:mm" : "HH:mm"
    let when = f.string(from: date)
    return date > Date() ? "Usage limit: resets \(when)" : "Usage limit over since \(when): the agent can continue"
}

/// The high-CPU mark (SF Symbol, tinted).
func flameIcon() -> NSImage? {
    NSImage(systemSymbolName: "flame.fill", accessibilityDescription: "high CPU")?
        .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: fs(10), weight: .bold)
            .applying(NSImage.SymbolConfiguration(paletteColors: [.systemRed])))
}

/// Position of a row inside an agent-bus team group, for tree connectors and hover inset.
enum TeamRole {
    case none
    case lead(hasWorkers: Bool)
    case worker(connectUp: Bool, connectDown: Bool)
}

/// One agent tab in the expanded list. Click raises it. On hover, icons at the end of the row:
/// pin / unpin, hide (a visible local tab, apply mode), and close (local done/idle/ended tab).
/// Right-click: the same as a menu.
final class RowView: NSView {
    let row: Row
    let note: String?  // search mode: what matched (folder or chat line), after the name
    let onClick: (Row) -> Void
    var onPin: ((Row, Bool) -> Void)?
    var onHide: ((Row) -> Void)?
    var onClose: ((Row) -> Void)?
    var onHoverChange: (() -> Void)?
    var onBusRename: ((Row) -> Void)?
    var onBusTeamName: ((Row) -> Void)?
    var onBusMove: ((Row, [String: Any]) -> Void)?
    var onBusRole: ((Row, String, [String: Any]) -> Void)?
    var onBusEnd: ((Row) -> Void)?
    var onBusRemove: ((Row) -> Void)?
    var onBusLead: ((Row) -> Void)?
    var onBusJoin: ((Row, [String: Any]) -> Void)?
    var onRowDrag: ((RowView, NSPoint) -> Bool)?  // tracks the mouse until its release; false: it was a click
    weak var menuDelegate: NSMenuDelegate?
    var leadChoices: (Row) -> [LeadChoice] = { _ in [] }
    var busAvailable = false
    var canHide = false
    var canClose = false
    var hoverIconCount: Int { 1 + (canHide ? 1 : 0) + (canClose ? 1 : 0) }
    var blinkOff = false  // the limit-over blink, off phase: the agent mark is not drawn
    var teamRole: TeamRole = .none
    var dropHighlight = false
    var rowDropDisabled = false  // during a row drag: this row is not a target
    var dropTargetAddress: String? {
        guard row.canFileDropCap, let b = row.bus else { return nil }
        return b.dropAddress(host: row.host)
    }
    private var inTeam: Bool { if case .none = teamRole { return false }; return true }

    init(row: Row, frame: NSRect, note: String? = nil, onClick: @escaping (Row) -> Void) {
        self.row = row
        self.note = note
        self.onClick = onClick
        super.init(frame: frame)
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .mouseMoved, .activeAlways,
                                                              .inVisibleRect], owner: self, userInfo: nil))
    }

    required init?(coder: NSCoder) { fatalError() }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseEntered(with event: NSEvent) { if fileDragMode { return }; needsDisplay = true; onHoverChange?() }
    override func mouseExited(with event: NSEvent) { if fileDragMode { return }; needsDisplay = true; onHoverChange?() }
    override func mouseMoved(with event: NSEvent) { if fileDragMode { return }; needsDisplay = true; onHoverChange?() }  // the icon under the cursor

    /// The cursor in this view, or nil. Read at draw time: the rows are rebuilt each second, and
    /// a new view gets no mouseEntered for a cursor that is already on it.
    private var cursor: NSPoint? {
        if fileDragMode || rowDragMode { return nil }
        guard let w = window else { return nil }
        let p = convert(w.mouseLocationOutsideOfEventStream, from: nil)
        return bounds.contains(p) ? p : nil
    }

    override func mouseDown(with event: NSEvent) {
        if fileDragMode { return }
        let p = convert(event.locationInWindow, from: nil)
        let icons = iconRects()
        if icons.pin.contains(p) {
            togglePin()
        } else if let hide = icons.hide, hide.contains(p) {
            onHide?(row)
        } else if let close = icons.close, close.contains(p) {
            onClose?(row)
        } else if onRowDrag?(self, event.locationInWindow) != true {
            onClick(row)
        }
    }

    private func appendLeadItems(to sub: NSMenu, prefix: String, action: Selector) {
        let all = leadChoices(row)
        for (i, c) in all.enumerated() {
            if c.remote && (i == 0 || !all[i - 1].remote) {
                if i > 0 { sub.addItem(.separator()) }
                let rh = NSMenuItem(title: "Remote leads", action: nil, keyEquivalent: "")
                rh.isEnabled = false
                sub.addItem(rh)
            }
            let li = NSMenuItem(title: prefix + c.title, action: action, keyEquivalent: "")
            li.target = self
            li.representedObject = c.fields
            if c.current { li.state = .on; li.isEnabled = false }
            sub.addItem(li)
        }
        if !all.isEmpty { sub.addItem(.separator()) }
    }

    override func menu(for event: NSEvent) -> NSMenu? {  // right-click or control-click
        if fileDragMode { return nil }
        let pinned = row.pinned == true
        let m = NSMenu()
        m.delegate = menuDelegate
        let item = NSMenuItem(title: pinned ? "Unpin" : "Pin (never park this tab)",
                              action: #selector(togglePin), keyEquivalent: "")
        item.target = self
        item.image = NSImage(systemSymbolName: pinned ? "pin.slash" : "pin", accessibilityDescription: nil)
        m.addItem(item)
        if canHide {
            let hide = NSMenuItem(title: "Hide now (until it waits or ends its turn)", action: #selector(hideNow),
                                  keyEquivalent: "")
            hide.target = self
            hide.image = NSImage(systemSymbolName: "eye.slash", accessibilityDescription: nil)
            m.addItem(hide)
        }
        if canClose {
            let close = NSMenuItem(title: row.host == nil ? "Close tab…" : "Close on \(row.host ?? "")…", action: #selector(closeNow), keyEquivalent: "")
            close.target = self
            close.image = NSImage(systemSymbolName: "xmark.circle", accessibilityDescription: nil)
            m.addItem(close)
        }
        if row.canAct, row.host == nil || row.bus?.session_verified == true, let b = row.bus {
            m.addItem(.separator())
            let roleTag = b.role == "orchestrator" ? "lead" : (b.lead.map { "worker of \(formatLead($0))" } ?? "unassigned")
            let header = NSMenuItem(title: "agent-bus: @\(b.name) (\(roleTag))", action: nil, keyEquivalent: "")
            header.isEnabled = false
            m.addItem(header)

            let rename = NSMenuItem(title: "Rename @\(b.name)…", action: #selector(busRename), keyEquivalent: "")
            rename.target = self
            rename.image = NSImage(systemSymbolName: "pencil", accessibilityDescription: nil)
            m.addItem(rename)

            if let team = b.team, !team.isEmpty, !team.contains("/") {
                let nameTeam = NSMenuItem(title: "Name team…", action: #selector(busNameTeam), keyEquivalent: "")
                nameTeam.target = self
                nameTeam.image = NSImage(systemSymbolName: "tag", accessibilityDescription: nil)
                m.addItem(nameTeam)
            }

            if b.role == "worker" {
                let moveRoot = NSMenuItem(title: "Move to lead", action: nil, keyEquivalent: "")
                moveRoot.image = NSImage(systemSymbolName: "arrow.triangle.branch", accessibilityDescription: nil)
                let sub = NSMenu()
                appendLeadItems(to: sub, prefix: "", action: #selector(busMoveTo(_:)))
                let unassign = NSMenuItem(title: "Unassigned (no lead)", action: #selector(busMoveTo(_:)), keyEquivalent: "")
                unassign.target = self
                unassign.representedObject = ["lead": "none"]
                if b.lead == nil { unassign.state = .on; unassign.isEnabled = false }
                sub.addItem(unassign)
                moveRoot.submenu = sub
                m.addItem(moveRoot)

                let promote = NSMenuItem(title: "Make orchestrator (lead)", action: #selector(busMakeLead), keyEquivalent: "")
                promote.target = self
                promote.image = NSImage(systemSymbolName: "star", accessibilityDescription: nil)
                m.addItem(promote)
            } else {
                let endGrp = NSMenuItem(title: "End group…", action: #selector(busEndGroup), keyEquivalent: "")
                endGrp.target = self
                endGrp.image = NSImage(systemSymbolName: "person.2.slash", accessibilityDescription: nil)
                m.addItem(endGrp)

                let demoteRoot = NSMenuItem(title: "Convert to worker", action: nil, keyEquivalent: "")
                demoteRoot.image = NSImage(systemSymbolName: "person", accessibilityDescription: nil)
                let sub = NSMenu()
                appendLeadItems(to: sub, prefix: "Under ", action: #selector(busMakeWorker(_:)))
                let unassign = NSMenuItem(title: "Unassigned worker", action: #selector(busMakeWorker(_:)), keyEquivalent: "")
                unassign.target = self
                unassign.representedObject = ["lead": "none"]
                sub.addItem(unassign)
                demoteRoot.submenu = sub
                m.addItem(demoteRoot)
            }

            let rm = NSMenuItem(title: "Remove @\(b.name) from bus…", action: #selector(busRemove), keyEquivalent: "")
            rm.target = self
            rm.image = NSImage(systemSymbolName: "trash", accessibilityDescription: nil)
            m.addItem(rm)
        } else if row.canAct && row.bus == nil && busAvailable && ["claude", "codex", "agy"].contains(row.agent) {
            m.addItem(.separator())
            let header = NSMenuItem(title: "agent-bus", action: nil, keyEquivalent: "")
            header.isEnabled = false
            m.addItem(header)

            let leadItem = NSMenuItem(title: "Make lead", action: #selector(busRegisterLead), keyEquivalent: "")
            leadItem.target = self
            leadItem.image = NSImage(systemSymbolName: "star", accessibilityDescription: nil)
            m.addItem(leadItem)

            let joinRoot = NSMenuItem(title: "Join team", action: nil, keyEquivalent: "")
            joinRoot.image = NSImage(systemSymbolName: "person.badge.plus", accessibilityDescription: nil)
            let sub = NSMenu()
            appendLeadItems(to: sub, prefix: "Join ", action: #selector(busRegisterJoin(_:)))
            let unassign = NSMenuItem(title: "Join unassigned (no lead)", action: #selector(busRegisterJoin(_:)), keyEquivalent: "")
            unassign.target = self
            unassign.representedObject = ["lead": "none"]
            sub.addItem(unassign)
            joinRoot.submenu = sub
            m.addItem(joinRoot)
        }
        return m
    }

    @objc func togglePin() { onPin?(row, row.pinned != true) }
    @objc func hideNow() { onHide?(row) }
    @objc func closeNow() { onClose?(row) }
    @objc func busRename() { onBusRename?(row) }
    @objc func busNameTeam() { onBusTeamName?(row) }
    @objc func busMoveTo(_ sender: NSMenuItem) { if let lead = sender.representedObject as? [String: Any] { onBusMove?(row, lead) } }
    @objc func busMakeLead() { onBusRole?(row, "orchestrator", [:]) }
    @objc func busMakeWorker(_ sender: NSMenuItem) { onBusRole?(row, "worker", sender.representedObject as? [String: Any] ?? ["lead": "none"]) }
    @objc func busEndGroup() { onBusEnd?(row) }
    @objc func busRemove() { onBusRemove?(row) }
    @objc func busRegisterLead() { onBusLead?(row) }
    @objc func busRegisterJoin(_ sender: NSMenuItem) { onBusJoin?(row, sender.representedObject as? [String: Any] ?? ["lead": "none"]) }

    /// Width of the marks at the right end: age, agent mark, and the flame and host icons.
    func rightWidth() -> CGFloat {
        var w = ageColumnW + 6 + markColumnW
        if row.hot == true, let flame = flameIcon() { w += flame.size.width + 4 }
        if row.host != nil, let icon = hostIcon() { w += icon.size.width + 4 }
        return w
    }

    /// The hover icons, left of the right-end marks: pin, then hide, then close.
    private func iconRects() -> (pin: NSRect, hide: NSRect?, close: NSRect?) {
        let w = fs(20)
        var x = bounds.width - pad - rightWidth() - 2
        var close: NSRect? = nil
        if canClose { x -= w; close = NSRect(x: x, y: 0, width: w, height: bounds.height) }
        var hide: NSRect? = nil
        if canHide { x -= w; hide = NSRect(x: x, y: 0, width: w, height: bounds.height) }
        x -= w
        return (NSRect(x: x, y: 0, width: w, height: bounds.height), hide, close)
    }

    override func draw(_ dirtyRect: NSRect) {
        let cursor = self.cursor
        let hover = cursor != nil
        if dropHighlight {
            let inset: CGFloat = inTeam ? 6 : 4
            let radius: CGFloat = inTeam ? 4 : 5
            let path = NSBezierPath(roundedRect: bounds.insetBy(dx: inset, dy: 1), xRadius: radius, yRadius: radius)
            NSColor.controlAccentColor.withAlphaComponent(0.28).setFill()
            path.fill()
            NSColor.controlAccentColor.withAlphaComponent(0.9).setStroke()
            path.lineWidth = 1.5
            path.stroke()
        } else if hover {
            NSColor.selectedContentBackgroundColor.withAlphaComponent(0.35).setFill()
            let inset: CGFloat = inTeam ? 6 : 4
            let radius: CGFloat = inTeam ? 4 : 5
            NSBezierPath(roundedRect: bounds.insetBy(dx: inset, dy: 1), xRadius: radius, yRadius: radius).fill()
        }
        let nonDroppable = rowDragMode ? rowDropDisabled : fileDragMode && dropTargetAddress == nil
        let dim: NSColor = nonDroppable ? NSColor.labelColor.withAlphaComponent(0.32) : (row.buried ? dimColor : .labelColor)
        let y = (bounds.height - fs(15)) / 2
        if row.pinned == true, let pin = pinIcon() {
            pin.draw(in: NSRect(x: pad - 1, y: y + 1, width: pin.size.width, height: pin.size.height))
        } else if row.unseen == true {  // "new": done, not looked at yet
            NSColor.systemBlue.setFill()
            let d = fs(7)
            NSBezierPath(ovalIn: NSRect(x: pad, y: (bounds.height - d) / 2, width: d, height: d)).fill()
        } else if row.hidden == true && row.buried, let eye = rowIcon("eye.slash", infoColor) {  // hidden by hand
            eye.draw(in: NSRect(x: pad - 2, y: (bounds.height - eye.size.height) / 2, width: eye.size.width,
                                height: eye.size.height))
        } else {
            text(row.buried ? "▾" : (row.focused ? "▸" : " "), infoColor).draw(at: NSPoint(x: pad, y: y))
        }
        // Fixed columns, each mark centered in its own column, so marks of different widths line up.
        drawCentered(stateGlyph(row.state), centerX: pad + fs(20), y: y)
        // Time since the latest hook event: the same time as the pill, and the sort key.
        let ageText = text(age(row.last ?? row.since), infoColor, size: 11)
        ageText.draw(at: NSPoint(x: bounds.width - pad - ageText.size().width, y: y + 1))
        let markX = bounds.width - pad - ageColumnW - 6 - markColumnW / 2
        if !blinkOff { drawCentered(agentBadge(row.agent), centerX: markX, y: y + 1) }
        var rightW = ageColumnW + 6 + markColumnW
        if row.hot == true, let flame = flameIcon() {  // left of the agent mark
            let x = markX - markColumnW / 2 - flame.size.width - 2
            flame.draw(in: NSRect(x: x, y: (bounds.height - flame.size.height) / 2, width: flame.size.width,
                                  height: flame.size.height))
            rightW += flame.size.width + 4
        }
        if row.host != nil, let icon = hostIcon() {  // left of the agent mark (and of the flame)
            let x = bounds.width - pad - rightW - icon.size.width - 2
            icon.draw(in: NSRect(x: x, y: (bounds.height - icon.size.height) / 2, width: icon.size.width,
                                 height: icon.size.height))
            rightW += icon.size.width + 4
        }
        var label = row.name
        if let d = row.detail, !d.isEmpty, row.state == "waiting", row.resets_at == nil {
            label += "  — \(d)"  // a usage limit shows on the agent mark's frame instead (styledInfo)
        }
        if let n = row.subagents?.running.count, n > 0, row.state != "waiting" {
            label += "  — \(n) subagent\(n > 1 ? "s" : "")"
        }
        var nameIndent: CGFloat = 0
        let treeX = (pad + fs(36)).rounded() + 0.5
        let branchEndX = treeX + fs(6)
        let treeColor = NSColor.labelColor.withAlphaComponent(0.32)
        switch teamRole {
        case .none:
            break
        case .lead(let hasWorkers):
            if hasWorkers {
                let p = NSBezierPath()
                p.move(to: NSPoint(x: treeX, y: 0))
                p.line(to: NSPoint(x: treeX, y: 3))
                treeColor.setStroke()
                p.lineWidth = 1.2
                p.stroke()
            }
        case .worker(let up, let down):
            nameIndent = fs(15)
            let midY = bounds.midY.rounded() + 0.5
            let p = NSBezierPath()
            p.lineWidth = 1.2
            if up && down {
                p.move(to: NSPoint(x: treeX, y: bounds.maxY))
                p.line(to: NSPoint(x: treeX, y: 0))
            } else if up {
                p.move(to: NSPoint(x: treeX, y: bounds.maxY))
                p.line(to: NSPoint(x: treeX, y: midY))
            } else if down {
                p.move(to: NSPoint(x: treeX, y: midY))
                p.line(to: NSPoint(x: treeX, y: 0))
            }
            p.move(to: NSPoint(x: treeX, y: midY))
            p.line(to: NSPoint(x: branchEndX, y: midY))
            treeColor.setStroke()
            p.stroke()
        }
        let nameX = pad + fs(32) + nameIndent
        var nameW = bounds.width - rightW - pad * 2 - fs(40) - nameIndent
        if let c = cursor {  // the hover icons take the end of the name's space
            let icons = iconRects()
            nameW = min(nameW, icons.pin.minX - nameX - 2)
            let items: [(NSRect, String)] = [(icons.pin, row.pinned == true ? "pin.slash" : "pin")]
                + (icons.hide.map { [($0, "eye.slash")] } ?? [])
                + (icons.close.map { [($0, "xmark.circle")] } ?? [])
            for (r, symbol) in items {
                let on = r.contains(c)
                if on {
                    NSColor.labelColor.withAlphaComponent(0.12).setFill()
                    NSBezierPath(roundedRect: r.insetBy(dx: 1, dy: 2), xRadius: 4, yRadius: 4).fill()
                }
                if let img = rowIcon(symbol, on ? .labelColor : .secondaryLabelColor) {
                    img.draw(in: NSRect(x: r.midX - img.size.width / 2, y: (bounds.height - img.size.height) / 2,
                                        width: img.size.width, height: img.size.height))
                }
            }
        }
        let nameRect = NSRect(x: nameX, y: y, width: max(0, nameW), height: fs(16))
        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        let s = NSMutableAttributedString(string: label, attributes: [
            .font: NSFont.systemFont(ofSize: fs(12)), .foregroundColor: dim, .paragraphStyle: style,
        ])
        if let note = note {
            s.append(NSAttributedString(string: "  \(note)", attributes: [
                .font: NSFont.systemFont(ofSize: fs(11)), .foregroundColor: infoColor, .paragraphStyle: style,
            ]))
        } else if let b = row.bus {
            let showName = !label.localizedCaseInsensitiveContains("@\(b.name)")
            let remoteLead = (b.role == "worker" && (b.lead?.contains("/") == true)) ? b.lead : nil
            let suffix: String
            if showName, let rl = remoteLead {
                suffix = "  @\(b.name) → \(rl)"
            } else if showName {
                suffix = "  @\(b.name)"
            } else if let rl = remoteLead {
                suffix = "  → \(rl)"
            } else {
                suffix = ""
            }
            if !suffix.isEmpty {
                s.append(NSAttributedString(string: suffix, attributes: [
                    .font: NSFont.systemFont(ofSize: fs(11)), .foregroundColor: infoColor, .paragraphStyle: style,
                ]))
            }
        }
        s.draw(in: nameRect)
    }
}

/// A global hotkey. Carbon's RegisterEventHotKey needs no Accessibility permission.
final class HotKey {
    static var action: (() -> Void)?
    private static var handlerInstalled = false
    private var ref: EventHotKeyRef?

    static let keyCodes: [String: Int] = [
        "a": kVK_ANSI_A, "b": kVK_ANSI_B, "c": kVK_ANSI_C, "d": kVK_ANSI_D, "e": kVK_ANSI_E, "f": kVK_ANSI_F,
        "g": kVK_ANSI_G, "h": kVK_ANSI_H, "i": kVK_ANSI_I, "j": kVK_ANSI_J, "k": kVK_ANSI_K, "l": kVK_ANSI_L,
        "m": kVK_ANSI_M, "n": kVK_ANSI_N, "o": kVK_ANSI_O, "p": kVK_ANSI_P, "q": kVK_ANSI_Q, "r": kVK_ANSI_R,
        "s": kVK_ANSI_S, "t": kVK_ANSI_T, "u": kVK_ANSI_U, "v": kVK_ANSI_V, "w": kVK_ANSI_W, "x": kVK_ANSI_X,
        "y": kVK_ANSI_Y, "z": kVK_ANSI_Z,
        "0": kVK_ANSI_0, "1": kVK_ANSI_1, "2": kVK_ANSI_2, "3": kVK_ANSI_3, "4": kVK_ANSI_4,
        "5": kVK_ANSI_5, "6": kVK_ANSI_6, "7": kVK_ANSI_7, "8": kVK_ANSI_8, "9": kVK_ANSI_9,
        "space": kVK_Space, "return": kVK_Return, "enter": kVK_Return, "tab": kVK_Tab,
        "`": kVK_ANSI_Grave, "-": kVK_ANSI_Minus, "=": kVK_ANSI_Equal, "/": kVK_ANSI_Slash,
        ".": kVK_ANSI_Period, ",": kVK_ANSI_Comma, ";": kVK_ANSI_Semicolon, "'": kVK_ANSI_Quote,
        "[": kVK_ANSI_LeftBracket, "]": kVK_ANSI_RightBracket, "\\": kVK_ANSI_Backslash,
        "f1": kVK_F1, "f2": kVK_F2, "f3": kVK_F3, "f4": kVK_F4, "f5": kVK_F5, "f6": kVK_F6,
        "f7": kVK_F7, "f8": kVK_F8, "f9": kVK_F9, "f10": kVK_F10, "f11": kVK_F11, "f12": kVK_F12,
    ]
    static let modifiers: [String: Int] = [
        "ctrl": controlKey, "control": controlKey, "opt": optionKey, "option": optionKey, "alt": optionKey,
        "cmd": cmdKey, "command": cmdKey, "shift": shiftKey,
    ]

    /// "ctrl+opt+space" -> (key code, Carbon modifiers). nil if not understood, or if a plain
    /// key (not F1–F12) has no modifier: that would take the key from every app.
    static func parse(_ spec: String) -> (UInt32, UInt32)? {
        let parts = spec.lowercased().split(separator: "+").map { $0.trimmingCharacters(in: .whitespaces) }
        guard let keyName = parts.last, let code = keyCodes[keyName] else { return nil }
        var mods = 0
        for m in parts.dropLast() {
            guard let v = modifiers[m] else { return nil }
            mods |= v
        }
        if mods == 0 && !keyName.hasPrefix("f") { return nil }
        return (UInt32(code), UInt32(mods))
    }

    /// Register spec (replacing the old hotkey). false if the text is not understood or the
    /// system refuses it.
    func register(_ spec: String) -> Bool {
        unregister()
        guard let (code, mods) = HotKey.parse(spec) else { return false }
        if !HotKey.handlerInstalled {
            var type = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
            InstallEventHandler(GetApplicationEventTarget(), { _, _, _ in
                DispatchQueue.main.async { HotKey.action?() }
                return noErr
            }, 1, &type, nil, nil)
            HotKey.handlerInstalled = true
        }
        let id = EventHotKeyID(signature: OSType(0x41484B31), id: 1)
        return RegisterEventHotKey(code, mods, id, GetApplicationEventTarget(), 0, &ref) == noErr
    }

    func unregister() {
        if let r = ref { UnregisterEventHotKey(r) }
        ref = nil
    }
}

/// The last line of the list: "▸ 5 stale (idle > 12 h, waiting > 24 h)". Hover (the cursor rests on it for
/// hover_ms; Controller.checkFoldHover) shows those rows; a click shows or hides them. On hover, a
/// close icon at its end (also in the right-click menu) closes the local stale tabs, after a dialog.
final class FoldView: NSView {
    let count: Int
    let open: Bool
    let onClick: () -> Void
    var onClose: (() -> Void)?  // nil: no local stale tab to close
    weak var menuDelegate: NSMenuDelegate?
    private var hover = false

    init(count: Int, open: Bool, frame: NSRect, onClick: @escaping () -> Void) {
        self.count = count
        self.open = open
        self.onClick = onClick
        super.init(frame: frame)
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .mouseMoved, .activeAlways,
                                                              .inVisibleRect], owner: self, userInfo: nil))
    }

    required init?(coder: NSCoder) { fatalError() }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseEntered(with event: NSEvent) { if fileDragMode { return }; hover = true; needsDisplay = true }
    override func mouseExited(with event: NSEvent) { if fileDragMode { return }; hover = false; needsDisplay = true }
    override func mouseMoved(with event: NSEvent) { if fileDragMode { return }; needsDisplay = true }

    private var closeRect: NSRect? {
        onClose == nil ? nil : NSRect(x: bounds.width - pad - fs(26), y: 0, width: fs(24), height: bounds.height)
    }

    /// As in RowView: read at draw time, since the views are rebuilt each second.
    private var cursor: NSPoint? {
        if fileDragMode || rowDragMode { return nil }
        guard let w = window else { return nil }
        let p = convert(w.mouseLocationOutsideOfEventStream, from: nil)
        return bounds.contains(p) ? p : nil
    }

    override func mouseDown(with event: NSEvent) {
        if fileDragMode { return }
        if let r = closeRect, r.contains(convert(event.locationInWindow, from: nil)) { onClose?() } else { onClick() }
    }

    override func menu(for event: NSEvent) -> NSMenu? {
        if fileDragMode { return nil }
        guard onClose != nil else { return nil }
        let m = NSMenu()
        m.delegate = menuDelegate
        let item = NSMenuItem(title: "Close all stale tabs…", action: #selector(closeAll), keyEquivalent: "")
        item.target = self
        item.image = NSImage(systemSymbolName: "xmark.circle", accessibilityDescription: nil)
        m.addItem(item)
        return m
    }

    @objc func closeAll() { onClose?() }

    override func draw(_ dirtyRect: NSRect) {
        let c = cursor
        if !fileDragMode && (hover || c != nil) {
            NSColor.selectedContentBackgroundColor.withAlphaComponent(0.35).setFill()
            NSBezierPath(roundedRect: bounds.insetBy(dx: 4, dy: 1), xRadius: 5, yRadius: 5).fill()
            if let r = closeRect {
                let on = c.map { r.contains($0) } ?? false
                if on {
                    NSColor.labelColor.withAlphaComponent(0.12).setFill()
                    NSBezierPath(roundedRect: r.insetBy(dx: 1, dy: 2), xRadius: 4, yRadius: 4).fill()
                }
                if let img = rowIcon("xmark.circle", on ? .labelColor : .secondaryLabelColor) {
                    img.draw(in: NSRect(x: r.midX - img.size.width / 2, y: (bounds.height - img.size.height) / 2,
                                        width: img.size.width, height: img.size.height))
                }
            }
        }
        func h(_ v: Double) -> String { v == v.rounded() ? "\(Int(v)) h" : "\(v) h" }
        let why = [foldIdleH > 0 ? "idle > \(h(foldIdleH))" : nil, foldWaitingH > 0 ? "waiting > \(h(foldWaitingH))" : nil]
            .compactMap { $0 }.joined(separator: ", ")
        let label = text("\(open ? "▾" : "▸")  \(count) stale (\(why))", infoColor, size: 11)
        label.draw(at: NSPoint(x: pad + fs(14), y: (bounds.height - label.size().height) / 2))
    }
}

/// Root view: hover anywhere on the panel expands it, and file drags over the panel route to Controller.
final class RootView: NSVisualEffectView {
    var onHover: ((Bool) -> Void)?
    var onDragEntered: ((NSDraggingInfo) -> NSDragOperation)?
    var onDragUpdated: ((NSDraggingInfo) -> NSDragOperation)?
    var onDragExited: ((NSDraggingInfo?) -> Void)?
    var onPerformDrop: ((NSDraggingInfo) -> Bool)?
    var onDragEnded: ((NSDraggingInfo) -> Void)?

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        trackingAreas.forEach(removeTrackingArea)
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                       owner: self, userInfo: nil))
    }

    override func mouseEntered(with event: NSEvent) { onHover?(true) }
    override func mouseExited(with event: NSEvent) { onHover?(false) }
    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation { onDragEntered?(sender) ?? [] }
    override func draggingUpdated(_ sender: NSDraggingInfo) -> NSDragOperation { onDragUpdated?(sender) ?? [] }
    override func draggingExited(_ sender: NSDraggingInfo?) { onDragExited?(sender) }
    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool { onPerformDrop?(sender) ?? false }
    override func draggingEnded(_ sender: NSDraggingInfo) { onDragEnded?(sender) }
}

/// Rows are laid out top-down in the scroll view's document.
class FlippedView: NSView {
    override var isFlipped: Bool { true }
}

/// Bounds and metadata of one multi-row agent-bus team frame in listView coordinates.
struct TeamBox {
    let rect: NSRect
    let topRowRect: NSRect
    let topRightInset: CGFloat
    let topHoverIconCount: Int
    let teamName: String?
}

/// The list container: draws a subtle rounded frame behind each multi-row agent-bus team.
final class ListView: FlippedView {
    var teamBoxes: [TeamBox] = []

    private var cursorPoint: NSPoint? {
        guard let w = window else { return nil }
        let p = convert(w.mouseLocationOutsideOfEventStream, from: nil)
        return bounds.contains(p) ? p : nil
    }

    override func draw(_ dirtyRect: NSRect) {
        let p = cursorPoint
        for box in teamBoxes {
            let hovered = p.map { box.rect.contains($0) } ?? false
            let path = NSBezierPath(roundedRect: box.rect, xRadius: 6, yRadius: 6)
            NSColor.labelColor.withAlphaComponent(hovered ? 0.08 : 0.055).setFill()
            path.fill()
            NSColor.labelColor.withAlphaComponent(hovered ? 0.30 : 0.18).setStroke()
            path.lineWidth = 1
            path.stroke()
        }
    }
}

/// Mouse-transparent overlay above rows: shows a team's custom name pill only while hovering that team.
final class TeamOverlayView: FlippedView {
    var teamBoxes: [TeamBox] = []

    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    private var cursorPoint: NSPoint? {
        guard let w = window else { return nil }
        let p = convert(w.mouseLocationOutsideOfEventStream, from: nil)
        return bounds.contains(p) ? p : nil
    }

    override func draw(_ dirtyRect: NSRect) {
        if fileDragMode || rowDragMode { return }
        guard let p = cursorPoint else { return }
        for box in teamBoxes {
            guard let name = box.teamName, !name.isEmpty, box.rect.contains(p) else { continue }
            let hoverIconsW: CGFloat = box.topRowRect.contains(p) ? fs(20) * CGFloat(box.topHoverIconCount) + 4 : 0
            let rightEdge = box.topRowRect.maxX - pad - box.topRightInset - hoverIconsW - 6
            let maxPillW = min(fs(160), rightEdge - pad - fs(40))
            guard maxPillW > fs(36) else { continue }
            let style = NSMutableParagraphStyle()
            style.lineBreakMode = .byTruncatingTail
            let attr = NSAttributedString(string: name, attributes: [
                .font: NSFont.systemFont(ofSize: fs(10), weight: .semibold),
                .foregroundColor: inkText,
                .paragraphStyle: style,
            ])
            let textSize = attr.size()
            let hPad: CGFloat = 6
            let pillW = min(maxPillW, ceil(textSize.width) + hPad * 2)
            let pillH = fs(15)
            let pillRect = NSRect(
                x: rightEdge - pillW,
                y: box.topRowRect.minY + (box.topRowRect.height - pillH) / 2,
                width: pillW,
                height: pillH
            )
            pillBus.withAlphaComponent(0.92).setFill()
            NSBezierPath(roundedRect: pillRect, xRadius: 4, yRadius: 4).fill()
            let textRect = NSRect(
                x: pillRect.minX + hPad,
                y: pillRect.minY + (pillH - ceil(textSize.height)) / 2,
                width: pillW - hPad * 2,
                height: ceil(textSize.height)
            )
            attr.draw(in: textRect)
        }
    }
}

/// Updates a destructive NSAlert confirm button as checkboxes toggle.
final class CloseBoxesTarget: NSObject {
    let boxes: [NSButton]
    let button: NSButton

    init(boxes: [NSButton], button: NSButton) {
        self.boxes = boxes
        self.button = button
    }

    @objc func changed(_ sender: Any?) { update() }

    func update() {
        let n = boxes.filter { $0.state == .on }.count
        button.title = n > 0 ? "Close \(n) Tab\(n > 1 ? "s" : "")" : "Close Tabs"
        button.isEnabled = n > 0
    }
}

struct DragInitialState {
    let expanded: Bool
    let searchMode: Bool
    let foldOpen: Bool
    let docked: Bool
}

struct DropTarget {
    let address: String
    let displayName: String
    let session: String
    let agent: String?
    let nativeId: String?
    let expectedSessionId: String?
    let remoteMeta: [String: String]?
    let isLocal: Bool
    let busRoot: String?  // the daemon's agent-bus folder when the rows were laid out
    let rowView: RowView?
    let remoteView: RemoteBusRowView?
}

/// What a drop of a row on another row does: the dragged session joins `lead`, or (lead nil) the local
/// session of the target row becomes a lead first.
struct JoinTarget {
    let lead: String?
    let leadBinding: [String]?  // [agent, session ID] of a lead on this Mac or on leadHost
    var leadHost: String? = nil  // the remote host of the lead (not of the row under the cursor)
    var leadScope: String? = nil // "windows" or "wsl" when leadHost is a dual-store WindowsHost
    let teamName: String?
    let rowView: RowView?
    let remoteView: RemoteBusRowView?
}

func formatBytes(_ n: Int64) -> String {
    let kb: Double = 1024, mb = kb * 1024, gb = mb * 1024
    let v = Double(n)
    if v >= gb { return String(format: "%.1f GB", v / gb) }
    if v >= mb { return String(format: "%.1f MB", v / mb) }
    if v >= kb { return String(format: "%.1f KB", v / kb) }
    return "\(n) bytes"
}

func resolveRealPath(_ path: String) -> String? {
    guard let ptr = realpath(path, nil) else { return nil }
    defer { free(ptr) }
    return String(cString: ptr)
}

func fallbackVisibleFrame(_ preferred: NSScreen? = nil) -> NSRect {
    (preferred ?? NSScreen.main ?? NSScreen.screens.first)?.visibleFrame
        ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
}

func shortHomePath(_ path: String) -> String {
    let home = realHomeDir.path
    if path == home { return "~" }
    if path.hasPrefix(home + "/") { return "~" + path.dropFirst(home.count) }
    return path
}

func checkedTimespecNs(_ ts: timespec) -> Int64? {
    let (secNs, ov1) = Int64(ts.tv_sec).multipliedReportingOverflow(by: 1_000_000_000)
    if ov1 { return nil }
    let (total, ov2) = secNs.addingReportingOverflow(Int64(ts.tv_nsec))
    return ov2 ? nil : total
}

func fileIdentity(_ path: String) -> [NSNumber]? {
    var st = stat()
    guard stat(path, &st) == 0 else { return nil }
    guard let mtimeNs = checkedTimespecNs(st.st_mtimespec),
          let ctimeNs = checkedTimespecNs(st.st_ctimespec) else { return nil }
    return [
        NSNumber(value: st.st_dev),
        NSNumber(value: st.st_ino),
        NSNumber(value: st.st_size),
        NSNumber(value: mtimeNs),
        NSNumber(value: ctimeNs),
    ]
}

/// A monotonic time that also counts the sleep of the Mac (DispatchTime and systemUptime stop in sleep).
func continuousSeconds() -> Double {
    Double(clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW)) / 1e9
}

/// False for file://other-host/path: its path would name another file on this Mac.
func isLocalFileURL(_ url: URL) -> Bool {
    let host = (url.host ?? "").lowercased()
    return url.isFileURL && (host.isEmpty || host == "localhost")
}

func escapeDisplayPath(_ text: String) -> String {
    var out = ""
    for scalar in text.unicodeScalars {
        switch scalar.value {
        case 0x5C: out += "\\\\"
        case 0x0A: out += "\\n"
        case 0x0D: out += "\\r"
        case 0x09: out += "\\t"
        default:
            let cat = scalar.properties.generalCategory
            if cat == .control || cat == .format || cat == .lineSeparator || cat == .paragraphSeparator {
                let v = scalar.value
                out += v < 0x100 ? String(format: "\\x%02x", v)
                    : (v < 0x10000 ? String(format: "\\u%04x", v) : String(format: "\\U%08x", v))
            } else {
                out.unicodeScalars.append(scalar)
            }
        }
    }
    return out
}

final class Controller: NSObject, NSApplicationDelegate, NSSearchFieldDelegate, NSMenuDelegate {
    let panel: Panel
    let root = RootView()
    let pill = PillView()
    var rowViews: [RowView] = []
    var remoteBusViews: [RemoteBusRowView] = []
    var layoutBusRoot: String?    // snapshot.bus_root of the rows on screen (snapshot itself changes during a drag)
    let scroll = NSScrollView()   // the row list; scrolls when it is taller than the screen allows
    let listView = ListView()
    let teamOverlay = TeamOverlayView()
    struct PanelStatKey: Equatable {
        let dev: dev_t
        let ino: ino_t
        let size: off_t
    }
    static let staleSeconds: Double = 5.0
    var snapshot: Snapshot?
    var lastPanelStat: PanelStatKey?
    var lastPanelMtime: Double = 0
    var panelDecodeFailed = false // log JSONDecoder failures once per streak to stderr
    var expanded = false
    var menuOpen = false
    var modalOpen = false
    var watchTimer: Timer?
    var outsideSince: Date?
    var inLayout = false  // our own setFrame moves the panel too: not a drag
    var animating = false  // the dock animation moves the panel: do not save those positions
    var intentTimer: Timer?
    var intentStart = Date()
    var intentSamples: [(t: Date, p: NSPoint)] = []
    let hotKey = HotKey()
    var hotkeyRegistered: String?  // the spec now registered (nil: none yet)
    var foldOpen = false  // the stale rows are shown (until the list closes)
    var foldView: FoldView?
    var foldHoverSince: Date?
    var foldHoverBlocked = false  // a click closed the fold: no hover-open until the cursor leaves it
    var foldHoverOpened: Date?    // when a hover opened the fold: a click this soon after is ignored
    var blinking = Set<String>()  // sessions whose agent mark blinks: their usage limit is over
    var blinkDone = Set<String>()  // blinked once already (only the first open after the reset)
    var blinkUntil = Date.distantPast
    var blinkTimer: Timer?
    var blinkPhase = true
    var hoverBlocked = false  // just docked under the cursor: do not open until the cursor leaves the bar
    var order: [String: Int] = [:]  // row position by session, kept while the list is open
    var lastTeamSig: [String: String] = [:]  // team/role per session: a change refreshes order
    var pillRow: Row?  // the tab the pill shows; a click on the pill raises it
    // A pin or unpin shows at once: kept here until panel.json agrees (or 5 s pass).
    var pendingPins: [String: (on: Bool, since: Date)] = [:]
    var reopenDismissed: Date?  // the reopen line's x was clicked
    var pendingHides: [String: Date] = [:]  // a hide shows at once (row buried) until panel.json agrees
    var pendingCloses: [String: (last: Double, since: Date)] = [:]  // hides a closed row until panel.json drops or updates it
    // Question preview: a second small panel beside the list, for the waiting row under the mouse.
    let preview = Panel(contentRect: .zero, styleMask: [.nonactivatingPanel, .borderless],
                        backing: .buffered, defer: true)
    let previewText = NSTextField(wrappingLabelWithString: "")
    var previewKey: String?
    // Agent info frame: it stays while the cursor crosses to it, and can open the subagent frame.
    var infoSession: String?   // the row it shows; nil: the frame shows something else
    var infoText: NSAttributedString?  // what it shows, with the subagent line tags
    var infoLeft: Date?        // when the cursor left the mark and the frames
    var markSince: Date?       // when the cursor came on the agent mark
    var subPick: Int?          // the subagent frame shows this (see styledSubagents); nil: closed
    let subFrame = Panel(contentRect: .zero, styleMask: [.nonactivatingPanel, .borderless],
                         backing: .buffered, defer: true)
    let subText = NSTextField(wrappingLabelWithString: "")
    // Search mode and header actions
    let searchIcon = NSButton()
    let closeIdleIcon = NSButton()
    let searchField = NSSearchField()
    let chatToggle = NSButton(checkboxWithTitle: "chat", target: nil, action: nil)
    let searchStatus = NSTextField(labelWithString: "")
    var searchMode = false
    var chatResults: [String: String?] = [:]  // session -> chat snippet, for chatQuery
    var closedResults: [ClosedHit] = []  // recently closed agents that match chatQuery
    var closedViews: [NSView] = []
    var statusNote: (text: String, since: Date)?  // a short message in the search bar ("copied")
    var dockArmed = false  // during a drag: a release now docks the panel
    var zoneSince: Date?   // during a drag: when the panel came into the dock zone
    var chatQuery = ""
    var chatBusy = false
    var chatProcess: Process?
    var chatTimer: Timer?
    let ipcQueue = DispatchQueue(label: "agent-hover.ipc", qos: .userInitiated)
    // File drag-and-drop state: sensitively expands near collapsed pill/bar, freezes rows, confirms drop.
    var dragPollTimer: Timer?
    var globalDragMonitor: Any?
    var localDragMonitor: Any?
    var wasMouseDown = false
    var idleDragChangeCount: Int = NSPasteboard(name: .drag).changeCount
    var lastCheckedDragChangeCount: Int = -1
    var lastCheckedDragValid = false
    var dragInitialState: DragInitialState?
    var polledPressCount: UInt32 = 0  // pressCount() at the last pollFileDrag
    var polledDragChangeCount = -1    // the drag pasteboard's changeCount at the last poll with the button down
    var dragSeq = 0       // draggingSequenceNumber of the drag that is or was over the panel
    var endedDragSeq = 0  // this drag was released and its frozen rows are gone: a late drop can hit another row
    var dragPressCount: UInt32 = 0  // the system's count of button presses when the file drag began
    var dropInFlight = false
    var dropPrepToken = 0
    var draggingOverPanel = false
    var dragDropAllowed = false
    var dragReleaseGraceSince: Date?
    var lastDragAutoScrollAt: Date = .distantPast
    /// Results of file sends, oldest first: a missed one leads to a second send. A failure stays until a click, a
    /// success until the open list showed it for 6 s. macOS can hide a notification (Focus) and still report success.
    var keptNotices: [(notice: BusNotice, shownAt: Double?)] = []
    var highlightedRowView: RowView?
    var highlightedRemoteView: RemoteBusRowView?
    var lastAutoScrollHighlightAt: Double = 0
    // The label at the cursor during a row drag.
    let dragLabel = Panel(contentRect: .zero, styleMask: [.nonactivatingPanel, .borderless],
                          backing: .buffered, defer: true)
    let dragLabelText = NSTextField(labelWithString: "")

    var anchor = NSPoint.zero  // top-right corner of the panel, in screen coordinates
    var docked = false         // edge bar mode: at the right edge of the screen
    let barView = BarView()    // the thin bar, shown when docked and not expanded
    let barW: CGFloat = 6

    override init() {
        panel = Panel(contentRect: NSRect(x: 0, y: 0, width: 120, height: pillHeight),
                      styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        super.init()
        // Only on the first desktop Space (not on full-screen app Spaces or other Spaces):
        // no .canJoinAllSpaces, so the panel stays on its Space; syncSpace() puts it there.
        panel.level = .statusBar
        panel.collectionBehavior = [.ignoresCycle]
        panel.hidesOnDeactivate = false
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        root.material = .hudWindow
        root.state = .active
        root.blendingMode = .behindWindow
        root.wantsLayer = true
        root.layer?.cornerRadius = 9
        root.layer?.masksToBounds = true
        root.onHover = { [weak self] inside in self?.hover(inside) }
        root.registerForDraggedTypes([.fileURL])
        root.onDragEntered = { [weak self] info in self?.handleDragEntered(info) ?? [] }
        root.onDragUpdated = { [weak self] info in self?.handleDragUpdated(info) ?? [] }
        root.onDragExited = { [weak self] info in self?.handleDragExited(info) }
        root.onPerformDrop = { [weak self] info in self?.handlePerformDrop(info) ?? false }
        root.onDragEnded = { [weak self] info in self?.handleDragEnded(info) }
        panel.onMouseDown = { [weak self] in self?.stopBlinks() }
        pill.onDragBegin = { [weak self] in self?.dragBegan() }
        pill.onDragMove = { [weak self] raw in self?.dragMoved(raw) ?? raw }
        pill.onDragEnd = { [weak self] in self?.dragEnded() }
        barView.onDragBegin = { [weak self] in self?.barDragBegan() }
        barView.onDragMove = { [weak self] raw in self?.dragMoved(raw) ?? raw }
        barView.onDragEnd = { [weak self] in self?.dragEnded() }
        pill.onClick = { [weak self] in
            guard let self = self else { return }
            if let r = self.pillRow { self.raise(r) } else if let o = self.reopenOffer { self.confirmReopen(o) }
        }
        pill.onCloseIdle = { [weak self] in self?.closeIdleIconClicked() }
        pill.menuDelegate = self
        // performDrag can return before the move ends, so also save on each window move.
        NotificationCenter.default.addObserver(forName: NSWindow.didMoveNotification, object: panel, queue: .main) {
            [weak self] _ in
            guard let self = self, !self.inLayout, !self.animating else { return }
            self.savePosition()
        }
        panel.contentView = root
        root.addSubview(pill)
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.scrollerStyle = .overlay
        scroll.documentView = listView
        root.addSubview(scroll)
        barView.wantsLayer = true
        barView.layer?.cornerRadius = barW / 2
        barView.isHidden = true
        root.addSubview(barView)
        setUpPreview()
        setUpSearch()
        anchor = loadPosition()
        expanded = alwaysExpanded
        if alwaysExpanded {
            watchTimer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
                self?.checkOutside()
            }
        }
        HotKey.action = { [weak self] in self?.hotkeyPressed() }
        refresh()
        applyForcedSearch()
        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.activeSpaceDidChangeNotification, object: nil, queue: .main
        ) { [weak self] _ in self?.syncSpace() }
        Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in self?.refresh() }
        let dragMask: NSEvent.EventTypeMask = [.leftMouseDown, .leftMouseDragged, .leftMouseUp]
        globalDragMonitor = NSEvent.addGlobalMonitorForEvents(matching: dragMask) { [weak self] event in
            self?.handleMouseDragMonitorEvent(event.type)
        }
        localDragMonitor = NSEvent.addLocalMonitorForEvents(matching: dragMask) { [weak self] event in
            self?.handleMouseDragMonitorEvent(event.type)
            return event
        }
        if (NSEvent.pressedMouseButtons & 1) != 0 {
            startDragPolling()
        }
    }

    func startDragPolling() {
        guard dragPollTimer == nil else { return }
        let dragTimer = Timer(timeInterval: 0.08, repeats: true) { [weak self] _ in
            self?.pollFileDrag()
        }
        RunLoop.main.add(dragTimer, forMode: .common)
        dragPollTimer = dragTimer
    }

    func stopDragPolling() {
        dragPollTimer?.invalidate()
        dragPollTimer = nil
    }

    func handleMouseDragMonitorEvent(_ type: NSEvent.EventType) {
        switch type {
        case .leftMouseDown, .leftMouseDragged:
            if (NSEvent.pressedMouseButtons & 1) != 0 {
                startDragPolling()
                if type == .leftMouseDragged {
                    pollFileDrag()
                }
            }
        case .leftMouseUp:
            pollFileDrag()
            if (NSEvent.pressedMouseButtons & 1) == 0 && !fileDragMode && !dropInFlight {
                stopDragPolling()
            }
        default:
            break
        }
    }

    func loadPosition() -> NSPoint {
        if let data = try? Data(contentsOf: posFile),
           let p = try? JSONSerialization.jsonObject(with: data) as? [String: Double],
           let x = p["x"], let y = p["y"],
           NSScreen.screens.contains(where: { $0.frame.insetBy(dx: -1, dy: -1).contains(NSPoint(x: x - 1, y: y - 1)) }) {
            docked = (p["docked"] ?? 0) == 1
            return NSPoint(x: x, y: y)
        }
        let f = fallbackVisibleFrame()
        return NSPoint(x: f.maxX, y: f.maxY)  // the top-right corner, flush
    }

    /// The screen a drag is on: the one under the cursor (panel.screen lags when crossing screens).
    func dragScreen() -> NSScreen? {
        NSScreen.screens.first { $0.frame.contains(NSEvent.mouseLocation) } ?? panel.screen ?? NSScreen.main
    }

    /// Outer edges of a screen next to the frame: no other screen lies just beyond them, so the
    /// magnet and the dock zone apply there. An edge shared with another monitor is open.
    func outerEdges(_ screen: NSScreen, near f: NSRect) -> (left: Bool, right: Bool, bottom: Bool, top: Bool) {
        let s = screen.frame
        func free(_ p: NSPoint) -> Bool { !NSScreen.screens.contains { $0 !== screen && $0.frame.contains(p) } }
        let midY = min(max(f.midY, s.minY + 1), s.maxY - 1), midX = min(max(f.midX, s.minX + 1), s.maxX - 1)
        return (free(NSPoint(x: s.minX - 1, y: midY)), free(NSPoint(x: s.maxX + 1, y: midY)),
                free(NSPoint(x: midX, y: s.minY - 1)), free(NSPoint(x: midX, y: s.maxY + 1)))
    }

    /// Dock zone: the drag pushes the panel's right side at least dock_px past the screen's right
    /// edge (the raw position, before the magnet), and that edge is an outer one. A panel that only
    /// sits flush at the edge is not in it.
    func inDockZone(_ f: NSRect) -> Bool {
        guard let screen = dragScreen() else { return false }
        return outerEdges(screen, near: f).right && f.maxX >= screen.visibleFrame.maxX + dockPx
    }

    /// A drag of the pill starts. A docked panel starts armed: it stays docked unless pulled out.
    func dragBegan() {
        dockArmed = docked && inDockZone(panel.frame)
        zoneSince = dockArmed ? Date() : nil
        showArmed()
    }

    /// A drag of the bar starts: the bar turns into the pill under the cursor, still armed.
    func barDragBegan() {
        stopIntent()
        docked = false
        expanded = false
        layout()
        dockArmed = true
        zoneSince = Date()
        showArmed()
    }

    /// During a drag (also every 50 ms while the mouse rests): the panel must stay in the dock zone
    /// for dock_delay_ms before a release docks it; out of the zone, it is not armed at once.
    /// So docking needs a push past the edge and a short hold; a small pull back undocks (panel
    /// preferred).
    func dragMoved(_ raw: NSPoint) -> NSPoint {
        let f = NSRect(origin: raw, size: panel.frame.size)
        if inDockZone(f) {
            let now = Date()
            if zoneSince == nil { zoneSince = now }
            if now.timeIntervalSince(zoneSince!) >= dockDelayMs / 1000 { dockArmed = true }
        } else {
            zoneSince = nil
            dockArmed = false
        }
        showArmed()
        return magnetPx > 0 && !NSEvent.modifierFlags.contains(.option) ? snapped(f).origin : raw
    }

    /// Magnet: an edge of the panel within magnet_px of an outer screen edge (or past it) snaps
    /// flush to it. It works on the raw position, so the snap never adds up, and inDockZone reads
    /// the raw position too: a push past the edge still docks. At an edge shared with another
    /// monitor there is no snap, so the panel can move across.
    func snapped(_ raw: NSRect) -> NSRect {
        guard let screen = dragScreen() else { return raw }
        let vis = screen.visibleFrame, outer = outerEdges(screen, near: raw)
        var f = raw
        if outer.right && vis.maxX - f.maxX < magnetPx { f.origin.x = vis.maxX - f.width }
        else if outer.left && f.minX - vis.minX < magnetPx { f.origin.x = vis.minX }
        if outer.bottom && f.minY - vis.minY < magnetPx { f.origin.y = vis.minY }
        if outer.top && vis.maxY - f.maxY < magnetPx { f.origin.y = vis.maxY - f.height }  // top wins
        return f
    }

    /// The accent border: a release now docks the panel.
    func showArmed() {
        root.layer?.borderWidth = dockArmed ? 2 : 0
        root.layer?.borderColor = NSColor.controlAccentColor.cgColor
    }

    /// A drag ended: armed, the panel shrinks into the edge bar at once (no wait for the cursor to
    /// leave); otherwise it stays where it was dropped, kept inside the screen.
    func dragEnded() {
        root.layer?.borderWidth = 0
        savePosition()
        docked = dockArmed
        dockArmed = false
        zoneSince = nil
        if let vis = (panel.screen ?? NSScreen.main)?.visibleFrame {
            anchor.x = docked ? vis.maxX : min(anchor.x, vis.maxX)
        }
        savePosition(keepAnchor: true)
        if !docked { layout(); return }
        if searchMode { endSearch() }
        hidePreview()
        watchTimer?.invalidate()
        watchTimer = nil
        expanded = alwaysExpanded
        order = [:]
        let from = panel.frame
        layout()
        let to = panel.frame
        hoverBlocked = to.contains(NSEvent.mouseLocation)
        // Slide into the edge, so the eye sees where the panel went.
        animating = true
        inLayout = true
        panel.setFrame(from, display: false)
        inLayout = false
        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.15
            panel.animator().setFrame(to, display: true)
        }, completionHandler: { [weak self] in self?.animating = false })
    }

    /// The bar's color: the most urgent state among the shown tabs (stale ones do not count, so an
    /// old unanswered question does not keep the bar orange).
    func barColor() -> NSColor {
        guard let snap = snapshot, fresh else { return infoColor }
        let states = Set(snap.rows.filter { !$0.buried && !isStale($0) }.map { $0.state })
        for s in ["waiting", "done", "working"] where states.contains(s) { return mark(s).1 }
        return infoColor
    }

    func savePosition(keepAnchor: Bool) {
        if !keepAnchor { anchor = NSPoint(x: panel.frame.maxX, y: panel.frame.maxY) }
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        let json = "{\"x\": \(Double(anchor.x)), \"y\": \(Double(anchor.y)), \"docked\": \(docked ? 1 : 0)}"
        try? json.data(using: .utf8)?.write(to: posFile, options: .atomic)
    }

    func savePosition() {
        anchor = NSPoint(x: panel.frame.maxX, y: panel.frame.maxY)
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        let json = "{\"x\": \(Double(anchor.x)), \"y\": \(Double(anchor.y)), \"docked\": \(docked ? 1 : 0)}"
        try? json.data(using: .utf8)?.write(to: posFile, options: .atomic)
    }

    // AGENT_HOVER_PANEL_EXPANDED=1 keeps the list open (for screenshots and tests).
    let alwaysExpanded = ProcessInfo.processInfo.environment["AGENT_HOVER_PANEL_EXPANDED"] == "1"

    // Enter expands. Leaving is found by polling the cursor while the list is open:
    // the exit event can be lost when the panel resizes or rebuilds its rows under the cursor.
    func hover(_ inside: Bool) {
        if fileDragMode || dropInFlight { return }
        if !inside { hoverBlocked = false }
        if alwaysExpanded || !inside || expanded || hoverBlocked { return }
        if hoverMs <= 0 { expand(); return }
        guard intentTimer == nil else { return }
        intentStart = Date()
        intentSamples = []
        intentTimer = Timer.scheduledTimer(withTimeInterval: 0.02, repeats: true) { [weak self] _ in
            self?.checkIntent()
        }
    }

    /// Hover intent: open when the cursor rests on the panel (moves less than 4 px in hover_ms),
    /// or stays on it for 3 × hover_ms. A cursor that only passes over (for example to a menu
    /// bar icon) does not open the list.
    func checkIntent() {
        let p = NSEvent.mouseLocation, now = Date()
        guard panel.frame.contains(p), !expanded, !hoverBlocked else { stopIntent(); return }
        let window = hoverMs / 1000
        intentSamples.append((now, p))
        intentSamples.removeAll { now.timeIntervalSince($0.t) > window }
        let inside = now.timeIntervalSince(intentStart)
        let rested = inside >= window && intentSamples.allSatisfy { hypot($0.p.x - p.x, $0.p.y - p.y) < 4 }
        if rested || inside >= window * 3 {
            stopIntent()
            expand()
        }
    }

    func stopIntent() {
        intentTimer?.invalidate()
        intentTimer = nil
    }

    /// The list opens: agents whose usage limit is over (and that have not blinked yet) blink their
    /// mark for 30 s, or until the first click on the panel.
    func startBlinks() {
        let now = Date().timeIntervalSince1970
        let over = (snapshot?.rows ?? []).filter {
            $0.state == "waiting" && ($0.resets_at ?? .infinity) <= now && !blinkDone.contains($0.session)
        }.map { $0.session }
        guard !over.isEmpty else { return }
        blinking = Set(over)
        blinkDone.formUnion(over)
        blinkUntil = Date().addingTimeInterval(30)
        blinkTimer?.invalidate()
        blinkTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            if Date() > self.blinkUntil { self.stopBlinks(); return }
            self.blinkPhase.toggle()
            self.applyBlink()
        }
    }

    func stopBlinks() {
        guard blinkTimer != nil || !blinking.isEmpty else { return }
        blinkTimer?.invalidate()
        blinkTimer = nil
        blinking = []
        blinkPhase = true
        applyBlink()
    }

    func applyBlink() {
        for v in rowViews {
            let off = blinking.contains(v.row.session) && !blinkPhase
            if v.blinkOff != off { v.blinkOff = off; v.needsDisplay = true }
        }
    }

    func expand() {
        expanded = true
        layout()
        startBlinks()
        outsideSince = nil
        watchTimer?.invalidate()
        watchTimer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            self?.checkOutside()
        }
    }

    func menuWillOpen(_ menu: NSMenu) {
        menuOpen = true
        hidePreview()
    }

    func menuDidClose(_ menu: NSMenu) {
        menuOpen = false
    }

    func checkOutside() {
        if fileDragMode || dropInFlight { outsideSince = nil; hidePreview(); return }
        if menuOpen || modalOpen { outsideSince = nil; hidePreview(); return }
        if alwaysExpanded && previewForced { updatePreview(); return }
        if searchMode { updatePreview(); return }  // typing: keep the list open
        if panel.frame.contains(NSEvent.mouseLocation) { outsideSince = nil; checkFoldHover(); updatePreview(); return }
        if infoFrameHolds() { outsideSince = nil; updatePreview(); return }
        listView.needsDisplay = true
        teamOverlay.needsDisplay = true
        hidePreview()
        if alwaysExpanded { return }
        let now = Date()
        if outsideSince == nil { outsideSince = now }
        if now.timeIntervalSince(outsideSince!) >= 0.4 { collapse() }
    }

    /// Polled (not a timer in the fold line): the list rebuilds each second and would drop it.
    func checkFoldHover() {
        // The same hit test as updatePreview: the cursor in list coordinates, inside the scroll view.
        let inWindow = panel.convertPoint(fromScreen: NSEvent.mouseLocation)
        let onList = scroll.bounds.contains(scroll.convert(inWindow, from: nil))
        let onFold = onList && foldView.map { $0.frame.contains(listView.convert(inWindow, from: nil)) } ?? false
        if !onFold { foldHoverBlocked = false }
        guard foldView != nil, !foldOpen, onFold, !foldHoverBlocked else {
            foldHoverSince = nil
            return
        }
        let now = Date()
        if foldHoverSince == nil { foldHoverSince = now }
        if now.timeIntervalSince(foldHoverSince!) >= max(0.15, hoverMs / 1000) {
            foldHoverSince = nil
            foldOpen = true
            foldHoverOpened = now
            layout()
        }
    }

    func collapse() {
        stopBlinks()
        if searchMode { endSearch() }
        hidePreview()
        watchTimer?.invalidate()
        watchTimer = nil
        expanded = alwaysExpanded
        order = [:]
        foldOpen = false
        layout()
    }

    /// One list in the order of the tab bars (the daemon's "order"), so the rows match the
    /// person's memory of the tabs; buried tabs mix in at their place (dimmed, marked ▾). An
    /// older daemon sends no order: pinned first, then the latest hook event, newest first.
    /// While the list is open, rows keep their place so a row does not move under the cursor;
    /// a new row goes to the end.
    func sorted(_ rows: [Row]) -> [Row] {
        func key(_ r: Row) -> (Int, Double, String) { (r.pinned == true ? 0 : 1, -(r.last ?? r.since), r.name) }
        func before(_ a: Row, _ b: Row) -> Bool {
            switch (a.order, b.order) {
            case let (x?, y?):
                if x != y { return x.lexicographicallyPrecedes(y) }
                return a.name < b.name
            case (.some, nil): return true
            case (nil, .some): return false
            case (nil, nil): return key(a) < key(b)
            }
        }
        let teamSig = Dictionary(uniqueKeysWithValues: rows.compactMap { r -> (String, String)? in
            guard let b = r.bus else { return nil }
            return (r.session, "\(r.host ?? ""):\(b.scope ?? ""):\(b.team ?? ""):\(b.role)")
        })
        if teamSig != lastTeamSig {
            lastTeamSig = teamSig
            order = [:]
        }
        if order.isEmpty || alwaysExpanded {
            let fresh = rows.sorted(by: before)
            order = Dictionary(uniqueKeysWithValues: fresh.enumerated().map { ($1.session, $0) })
        }
        func pos(_ r: Row) -> Int { order[r.session] ?? Int.max }
        return rows.sorted { pos($0) != pos($1) ? pos($0) < pos($1) : before($0, $1) }
    }

    func setUpPreview() {
        setUpFrame(preview, previewText, lines: 20)
        setUpFrame(subFrame, subText, lines: 34)
        preview.ignoresMouseEvents = true
        setUpFrame(dragLabel, dragLabelText, lines: 1)
        dragLabel.ignoresMouseEvents = true
    }

    func setUpFrame(_ frame: Panel, _ label: NSTextField, lines: Int) {
        frame.level = .statusBar
        frame.collectionBehavior = [.ignoresCycle]
        frame.isOpaque = false
        frame.backgroundColor = .clear
        frame.hasShadow = true
        let back = NSVisualEffectView()
        back.material = .hudWindow
        back.state = .active
        back.blendingMode = .behindWindow
        back.wantsLayer = true
        back.layer?.cornerRadius = 9
        back.layer?.masksToBounds = true
        frame.contentView = back
        label.maximumNumberOfLines = lines
        label.cell?.truncatesLastVisibleLine = true
        back.addSubview(label)
    }

    func onInfoFrames(_ mouse: NSPoint) -> Bool {
        preview.frame.contains(mouse) || (subFrame.isVisible && subFrame.frame.contains(mouse))
    }

    /// The info frame stays: the cursor is on it, or left the agent mark less than keepOpenS ago.
    func infoFrameHolds() -> Bool {
        guard infoSession != nil, preview.isVisible else { return false }
        return onInfoFrames(NSEvent.mouseLocation) || infoLeft.map { Date().timeIntervalSince($0) < keepOpenS } ?? true
    }

    /// The subagent line of the info frame under the cursor: its index, -1 = all, nil = none.
    func subLine(at mouse: NSPoint) -> Int? {
        guard let s = infoText, s.length > 0, preview.frame.contains(mouse) else { return nil }
        let storage = NSTextStorage(attributedString: s)
        let layout = NSLayoutManager()
        storage.addLayoutManager(layout)
        let box = NSTextContainer(size: NSSize(width: previewText.frame.width - 4, height: .greatestFiniteMagnitude))
        box.lineFragmentPadding = 0
        layout.addTextContainer(box)
        let p = NSPoint(x: mouse.x - preview.frame.minX - previewText.frame.minX - 2,
                        y: preview.frame.maxY - mouse.y - pad)
        guard p.y >= 0, p.y < layout.usedRect(for: box).maxY else { return nil }
        let nGlyphs = layout.numberOfGlyphs
        guard nGlyphs > 0 else { return nil }
        let glyphIdx = min(layout.glyphIndex(for: p, in: box), nGlyphs - 1)
        let charIdx = min(layout.characterIndexForGlyph(at: glyphIdx), s.length - 1)
        return s.attribute(subTag, at: charIdx, effectiveRange: nil) as? Int
    }

    /// Open, change or close the subagent frame. A subagent line under the cursor picks what it
    /// shows; subAutoS on the agent mark opens it with all. It then stays until the info frame goes.
    func updateSubFrame(_ row: Row, onMark: Bool) {
        if let hit = subLine(at: NSEvent.mouseLocation) {
            subPick = hit
        } else if onMark, subPick == nil, let since = markSince, Date().timeIntervalSince(since) >= subAutoS {
            subPick = -1
        }
        guard let pick = subPick, let sub = row.subagents else { hideSubFrame(); return }
        let s = styledSubagents(sub, pick)
        if s.length == 0 { hideSubFrame(); return }
        if subFrame.isVisible && subText.stringValue == s.string { return }
        subText.attributedStringValue = s
        subText.preferredMaxLayoutWidth = fs(subWidth)
        let size = NSSize(width: fs(subWidth) + pad * 2 + 4, height: min(fs(480), subText.fittingSize.height) + pad * 2)
        let vis = fallbackVisibleFrame(panel.screen)
        let onRight = preview.frame.minX > panel.frame.minX  // away from the list
        var x = onRight ? preview.frame.maxX + 6 : preview.frame.minX - 6 - size.width
        var y = preview.frame.maxY - size.height
        if x < vis.minX || x + size.width > vis.maxX {  // no room beside it: below it
            x = max(vis.minX, min(preview.frame.minX, vis.maxX - size.width))
            y = preview.frame.minY - 6 - size.height
        }
        subFrame.setFrame(NSRect(x: x, y: max(vis.minY, y), width: size.width, height: size.height), display: false)
        subText.frame = NSRect(x: pad + 2, y: pad, width: size.width - pad * 2 - 4, height: size.height - pad * 2)
        subFrame.orderFrontRegardless()
    }

    func hideSubFrame() {
        if subFrame.isVisible { subFrame.orderOut(nil) }
    }

    func infoFrameText(_ row: Row, _ info: NSAttributedString) -> NSAttributedString {
        let s = NSMutableAttributedString(attributedString: text(row.name + "\n", .labelColor, bold: true))
        s.append(info)
        return s
    }

    /// The mouse is on a waiting row (or a chat match in search mode): show its question beside the list (left of the panel, or
    /// right when there is no room). Any other place: hide it.
    func updatePreview() {
        if menuOpen || modalOpen { hidePreview(); return }
        let inWindow = panel.convertPoint(fromScreen: NSEvent.mouseLocation)
        let inList = scroll.convert(inWindow, from: nil)
        let p = scroll.bounds.contains(inList) ? listView.convert(inWindow, from: nil) : NSPoint(x: -1, y: -1)
        let forced = !(alwaysExpanded && previewForced) ? nil : forcedInfo
            ? rowViews.first(where: { $0.row.subagents != nil }) ?? rowViews.first(where: { $0.row.hot == true }) ?? rowViews.first
            : rowViews.first(where: { forcedPeek ? $0.row.state != "waiting" : $0.row.state == "waiting" })
        let mouse = NSEvent.mouseLocation
        let under = rowViews.first(where: { $0.frame.contains(p) })
        // The cursor left the agent mark: keep the info frame, while it stays on the frames or for
        // keepOpenS on its way there (another row's mark takes over at once).
        if forced == nil, expanded, panel.isVisible, preview.isVisible, let held = infoSession,
           onInfoFrames(mouse) || !(under.map { markHitRange($0.row, width: $0.frame.width).contains(p.x) } ?? false) {
            infoLeft = onInfoFrames(mouse) ? nil : infoLeft ?? Date()
            markSince = nil
            if infoFrameHolds() {
                guard let rv = rowViews.first(where: { $0.row.session == held }) else { hidePreview(); return }
                let info = styledInfo(rv.row)
                if held + info.string != previewKey {
                    previewKey = held + info.string
                    infoText = infoFrameText(rv.row, info)
                    showPreview(infoText!, rv, mono: false, keepPlace: true)
                }
                updateSubFrame(rv.row, onMark: false)
                return
            }
            hideInfoFrame()
        }
        infoLeft = nil
        guard expanded, panel.isVisible, let rv = forced ?? under else { hidePreview(); return }
        // Search mode: a chat match shows the whole matched line. A waiting agent: its question.
        // Any other row: after 0.35 s on it, "peek" = the last lines of the tab's screen.
        let onMark = forced != nil ? forcedInfo : markHitRange(rv.row, width: rv.frame.width).contains(p.x)
        let chatLine = searchMode ? rv.note.flatMap { $0.hasPrefix("“") ? $0 : nil } : nil
        let info = onMark ? styledInfo(rv.row) : nil  // its text (with countdowns) is the change key
        var body = onMark ? info!.string : chatLine ?? (rv.row.state == "waiting"
            ? rv.row.question ?? (rv.row.detail.flatMap { $0.isEmpty ? nil : "Waiting for you (\($0))." }
                                  ?? "Waiting for you.") : nil)
        var mono = false
        if body == nil {
            guard let lines = peekLines(for: rv.row.session) else { return }  // asked; not here yet
            body = lines.isEmpty ? "(empty screen)" : lines.joined(separator: "\n")
            mono = true
        }
        if onMark {
            if infoSession != rv.row.session {
                infoSession = rv.row.session
                subPick = nil
                hideSubFrame()
            }
            markSince = markSince ?? Date()
        } else if infoSession != nil {
            hideInfoFrame()
        }
        let key = rv.row.session + (onMark ? "" : "\u{0}\(rv.row.bus?.team_name ?? "")") + "\u{0}" + body!
        if key != previewKey || !preview.isVisible {
            previewKey = key
            preview.ignoresMouseEvents = !onMark
            if onMark {
                infoText = infoFrameText(rv.row, info!)
                showPreview(infoText!, rv, mono: false)
            } else {
                let s = NSMutableAttributedString(attributedString: text(rv.row.name, .labelColor, bold: true))
                if let tn = rv.row.bus?.team_name, !tn.isEmpty {
                    s.append(text("  ·  \(tn)", infoColor, size: 11))
                }
                s.append(text("\n", .labelColor))
                s.append(NSAttributedString(string: body!, attributes: [
                    .font: mono ? NSFont.monospacedSystemFont(ofSize: fs(11), weight: .regular) : NSFont.systemFont(ofSize: fs(12)),
                    .foregroundColor: NSColor.labelColor]))
                showPreview(s, rv, mono: mono)
            }
        }
        if onMark { updateSubFrame(rv.row, onMark: true) }
    }

    /// keepPlace: the info frame while the cursor goes to it or is on it: its top left corner stays.
    func showPreview(_ s: NSAttributedString, _ rv: RowView, mono: Bool, keepPlace: Bool = false) {
        previewText.attributedStringValue = s
        let isInfo = infoSession != nil
        let maxW: CGFloat = isInfo ? fs(infoWidth) : mono ? fs(560) : fs(400)
        previewText.preferredMaxLayoutWidth = maxW
        let fit = previewText.fittingSize
        let size = NSSize(width: (isInfo ? maxW : min(maxW, fit.width)) + pad * 2 + 4, height: min(fs(340), fit.height) + pad * 2)
        let rowTop = min(panel.frame.maxY, panel.convertToScreen(listView.convert(rv.frame, to: nil)).maxY)
        let vis = fallbackVisibleFrame(panel.screen)
        var x = panel.frame.minX - 6 - size.width
        if x < vis.minX { x = panel.frame.maxX + 6 }
        var y = max(vis.minY, rowTop - size.height)
        if keepPlace {
            x = preview.frame.minX
            y = max(vis.minY, preview.frame.maxY - size.height)
        }
        preview.setFrame(NSRect(x: x, y: y, width: size.width, height: size.height), display: false)
        previewText.frame = NSRect(x: pad + 2, y: pad, width: size.width - pad * 2 - 4, height: size.height - pad * 2)
        preview.orderFrontRegardless()
    }

    /// Peek: the hovered row's last screen lines from the daemon. nil while waiting: the request
    /// goes out after 0.35 s on the same row, and the reply (peek.json) comes within about 0.3 s.
    var hoverRow: (session: String, since: Date)?
    var peekAsked: (session: String, at: Date)?

    func peekLines(for session: String) -> [String]? {
        let now = Date()
        if hoverRow?.session != session {
            hoverRow = (session, now)
            if preview.isVisible { hidePreview(); hoverRow = (session, now) }
            return nil
        }
        if now.timeIntervalSince(hoverRow!.since) < 0.35 && !previewForced { return nil }
        if peekAsked?.session != session || now.timeIntervalSince(peekAsked!.at) > 5 {
            peekAsked = (session, now)  // ask again after 5 s, so a long hover shows new output
            sendRequest("peek", session)
        }
        guard let data = try? Data(contentsOf: peekFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              obj["session"] as? String == session,
              let ts = obj["ts"] as? Double, ts >= peekAsked!.at.timeIntervalSince1970 - 6,
              let lines = obj["lines"] as? [String] else { return nil }
        return lines.map { line in
            // A full-width divider (box-drawing characters only) would wrap: show it short.
            if !line.isEmpty, line.unicodeScalars.allSatisfy({ (0x2500...0x257F).contains($0.value) || $0 == " " }) {
                return String(repeating: "─", count: 24)
            }
            return line.count > 120 ? String(line.prefix(119)) + "…" : line
        }
    }

    func hideInfoFrame() {
        infoSession = nil
        infoText = nil
        infoLeft = nil
        markSince = nil
        subPick = nil
        hideSubFrame()
    }

    func hidePreview() {
        hoverRow = nil
        previewKey = nil
        hideInfoFrame()
        if preview.isVisible { preview.orderOut(nil) }
    }

    // AGENT_HOVER_PANEL_PREVIEW=1 (with AGENT_HOVER_PANEL_EXPANDED=1): preview the first waiting row
    // without the mouse, for screenshots.
    // AGENT_HOVER_PANEL_PREVIEW=peek: peek the first row that is not waiting.
    // AGENT_HOVER_PANEL_PREVIEW=info: the agent facts of the first row with a flame (else the first row).
    let previewForced = ["1", "peek", "info"].contains(ProcessInfo.processInfo.environment["AGENT_HOVER_PANEL_PREVIEW"] ?? "")
    let forcedPeek = ProcessInfo.processInfo.environment["AGENT_HOVER_PANEL_PREVIEW"] == "peek"
    let forcedInfo = ProcessInfo.processInfo.environment["AGENT_HOVER_PANEL_PREVIEW"] == "info"

    func setUpSearch() {
        searchIcon.image = NSImage(systemSymbolName: "magnifyingglass", accessibilityDescription: "search")
        searchIcon.isBordered = false
        searchIcon.contentTintColor = infoColor
        searchIcon.toolTip = "Search agent tabs (name, folder, chat)"
        searchIcon.target = self
        searchIcon.action = #selector(searchIconClicked)
        closeIdleIcon.image = NSImage(systemSymbolName: "xmark.circle", accessibilityDescription: "close idle tabs")
        closeIdleIcon.isBordered = false
        closeIdleIcon.contentTintColor = infoColor
        closeIdleIcon.toolTip = "Close idle tabs…"
        closeIdleIcon.target = self
        closeIdleIcon.action = #selector(closeIdleIconClicked)
        searchField.placeholderString = "name or folder"
        searchField.delegate = self
        searchField.font = NSFont.systemFont(ofSize: fs(12))
        searchField.focusRingType = .none
        chatToggle.target = self
        chatToggle.action = #selector(chatToggled)
        chatToggle.font = NSFont.systemFont(ofSize: fs(11))
        chatToggle.toolTip = "Also search the chat text (slower)"
        chatToggle.isEnabled = FileManager.default.isExecutableFile(atPath: searchPython.path)
        searchStatus.font = NSFont.monospacedDigitSystemFont(ofSize: fs(11), weight: .regular)
        searchStatus.textColor = infoColor
        searchStatus.alignment = .right
        for v in [searchIcon, closeIdleIcon, searchField, chatToggle, searchStatus] as [NSView] {
            v.isHidden = true
            root.addSubview(v)
        }
        // A click outside the panel takes the keyboard away: end the search (unless dragging or confirming a drop).
        NotificationCenter.default.addObserver(forName: NSWindow.didResignKeyNotification, object: panel,
                                               queue: .main) { [weak self] _ in
            guard let self = self, self.searchMode, !fileDragMode, !self.dropInFlight else { return }
            self.endSearch()
            if !self.panel.frame.contains(NSEvent.mouseLocation) { self.collapse() }
        }
    }

    // The project folder: the panel binary is <root>/.build/agent-hover-panel (AGENT_HOVER_ROOT overrides).
    lazy var projectRoot: URL = {
        if let r = ProcessInfo.processInfo.environment["AGENT_HOVER_ROOT"], !r.isEmpty {
            return URL(fileURLWithPath: r)
        }
        let exe = (Bundle.main.executableURL ?? URL(fileURLWithPath: CommandLine.arguments[0])).resolvingSymlinksInPath()
        return exe.deletingLastPathComponent().deletingLastPathComponent()
    }()
    var searchPython: URL { projectRoot.appendingPathComponent(".venv/bin/python") }

    @objc func searchIconClicked() {
        if fileDragMode || dropInFlight { return }
        searchMode ? endSearch() : startSearch()
    }
    @objc func closeIdleIconClicked() {
        if fileDragMode || dropInFlight { return }
        let rows = closableIdleRows()
        guard !rows.isEmpty else { return }
        confirmCloseIdle(rows)
    }

    func startSearch(query: String = "") {
        searchMode = true
        expanded = true
        startBlinks()
        panel.allowKey = true
        searchField.stringValue = query
        layout()
        panel.makeKey()
        panel.makeFirstResponder(searchField)
        if watchTimer == nil {
            watchTimer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
                self?.checkOutside()
            }
        }
        scheduleChat()
    }

    func terminateChatProcess(_ proc: Process?, immediateKill: Bool = false) {
        guard let p = proc, p.isRunning else { return }
        let pid = p.processIdentifier
        p.terminate()
        if pid > 1 {
            if immediateKill {
                _ = kill(pid, SIGKILL)
            } else {
                DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 0.5) {
                    if p.isRunning { _ = kill(pid, SIGKILL) }
                }
            }
        }
    }

    func cleanupProcesses() {
        stopDragPolling()
        if let mon = globalDragMonitor {
            NSEvent.removeMonitor(mon)
            globalDragMonitor = nil
        }
        if let mon = localDragMonitor {
            NSEvent.removeMonitor(mon)
            localDragMonitor = nil
        }
        chatTimer?.invalidate()
        chatTimer = nil
        terminateChatProcess(chatProcess, immediateKill: true)
        chatProcess = nil
    }

    func applicationWillTerminate(_ notification: Notification) {
        cleanupProcesses()
    }

    func endSearch() {
        searchMode = false
        searchField.stringValue = ""
        chatToggle.state = .off
        chatResults = [:]
        closedResults = []
        statusNote = nil
        chatQuery = ""
        chatTimer?.invalidate()
        terminateChatProcess(chatProcess)
        chatProcess = nil
        chatBusy = false
        panel.allowKey = false
        if panel.isKeyWindow {  // give the keyboard back to the app in front (iTerm2)
            panel.orderOut(nil)
            panel.orderFrontRegardless()
        }
        layout()
    }

    var query: String { searchField.stringValue.trimmingCharacters(in: .whitespaces) }

    func controlTextDidChange(_ obj: Notification) {
        if query.count < 2 { closedResults = [] }
        layout()
        scheduleChat()
    }

    func control(_ control: NSControl, textView: NSTextView, doCommandBy selector: Selector) -> Bool {
        // The rows are frozen: they can be the results of an earlier query.
        if fileDragMode || dropInFlight {
            return selector == #selector(NSResponder.cancelOperation(_:)) || selector == #selector(NSResponder.insertNewline(_:))
        }
        if selector == #selector(NSResponder.cancelOperation(_:)) {  // Esc
            collapse()
            return true
        }
        if selector == #selector(NSResponder.insertNewline(_:)) {  // Enter: raise the first row
            if let first = rowViews.first { raise(first.row) }
            return true
        }
        return false
    }

    @objc func chatToggled() {
        chatResults = [:]
        chatQuery = ""
        layout()
        scheduleChat()
    }

    /// Chat search runs agent_hover/search.py (0.1–1 s), 0.4 s after the last key.
    func scheduleChat() {
        chatTimer?.invalidate()
        guard searchMode, chatToggle.state == .on || closedDays > 0, query.count >= 2, query != chatQuery else { return }
        chatTimer = Timer.scheduledTimer(withTimeInterval: 0.4, repeats: false) { [weak self] _ in self?.runChat() }
    }

    static let chatTimeoutS: Double = 15.0

    func runChat() {
        let q = query
        terminateChatProcess(chatProcess)
        let p = Process()
        p.executableURL = searchPython
        p.arguments = ["-m", "agent_hover.search", "--json"] + (chatToggle.state == .on ? ["--chat"] : [])
            + (closedDays > 0 ? ["--closed"] : []) + [q]
        p.currentDirectoryURL = projectRoot
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        chatProcess = p
        chatBusy = true
        layout()
        let timeoutWork = DispatchWorkItem { [weak self, weak p] in
            self?.terminateChatProcess(p)
        }
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + Self.chatTimeoutS, execute: timeoutWork)
        DispatchQueue.global().async { [weak self] in
            do {
                try p.run()
            } catch {
                timeoutWork.cancel()
                DispatchQueue.main.async {
                    guard let self = self, self.chatProcess === p else { return }
                    self.chatBusy = false
                    self.chatProcess = nil
                    self.layout()
                }
                return
            }
            let data = out.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            timeoutWork.cancel()
            DispatchQueue.main.async {
                guard let self = self, self.chatProcess === p else { return }
                self.chatBusy = false
                self.chatProcess = nil
                var found: [String: String?] = [:]
                var closed: [ClosedHit] = []
                let home = realHomeDir.path
                if p.terminationReason == .exit, p.terminationStatus == 0,
                   let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                    for r in obj["results"] as? [[String: Any]] ?? []
                    where (r["where"] as? [String])?.contains("chat") == true {
                        if let s = r["session"] as? String { found[s] = r["snippet"] as? String }
                    }
                    for c in obj["closed"] as? [[String: Any]] ?? [] {
                        let cwd = c["cwd"] as? String ?? ""
                        let folder = cwd.hasPrefix(home) ? "~" + cwd.dropFirst(home.count) : cwd
                        let note = (c["snippet"] as? String).map { "“\($0)”" }
                            ?? ((c["where"] as? [String])?.contains("folder") == true ? folder : nil)
                        closed.append(ClosedHit(name: c["name"] as? String ?? "?", agent: c["agent"] as? String ?? "",
                                                agentSession: c["agent_session"] as? String ?? "",
                                                cwd: cwd, last: c["last"] as? Double ?? 0,
                                                resume: c["resume"] as? String ?? "", note: note))
                    }
                }
                self.chatResults = found
                self.closedResults = closed
                self.chatQuery = q
                self.layout()
            }
        }
    }

    /// Search mode: keep the rows that match, each with a note on what matched.
    func filtered(_ rows: [Row]) -> [(Row, String?)] {
        guard searchMode, !query.isEmpty else { return rows.map { ($0, nil) } }
        let useChat = chatToggle.state == .on && chatQuery == query
        let home = realHomeDir.path
        return rows.compactMap { r in
            let cwd = r.cwd ?? ""
            if useChat, let hit = chatResults[r.session] {
                return (r, hit.map { "“\($0)”" } ?? "chat")
            }
            if r.name.localizedCaseInsensitiveContains(query) { return (r, nil) }
            if cwd.localizedCaseInsensitiveContains(query) {
                return (r, cwd.hasPrefix(home) ? "~" + cwd.dropFirst(home.count) : cwd)
            }
            if let b = r.bus {
                if "@\(b.name)".localizedCaseInsensitiveContains(query) { return (r, "@\(b.name)") }
                if let tn = b.team_name, tn.localizedCaseInsensitiveContains(query) { return (r, tn) }
                if let ld = b.lead, formatLead(ld).localizedCaseInsensitiveContains(query) { return (r, formatLead(ld)) }
                if let lbl = b.label, lbl.localizedCaseInsensitiveContains(query) { return (r, "@\(b.name) [\(lbl)]") }
            }
            return nil
        }
    }

    // AGENT_HOVER_PANEL_SEARCH=<text> (with AGENT_HOVER_PANEL_EXPANDED=1): open search mode with this
    // text, for screenshots; AGENT_HOVER_PANEL_SEARCH_CHAT=1 also turns on the chat switch.
    func applyForcedSearch() {
        guard alwaysExpanded, let q = ProcessInfo.processInfo.environment["AGENT_HOVER_PANEL_SEARCH"] else { return }
        if ProcessInfo.processInfo.environment["AGENT_HOVER_PANEL_SEARCH_CHAT"] == "1" { chatToggle.state = .on }
        startSearch(query: q)
    }

    @discardableResult
    func reloadSnapshotFromDisk() -> Bool {
        var st = stat()
        guard stat(panelFile.path, &st) == 0 else {
            snapshot = nil
            lastPanelStat = nil
            lastPanelMtime = 0
            return false
        }
        let mtime = Double(st.st_mtimespec.tv_sec) + Double(st.st_mtimespec.tv_nsec) / 1e9
        let key = PanelStatKey(dev: st.st_dev, ino: st.st_ino, size: st.st_size)
        if snapshot == nil && panelDecodeFailed && key == lastPanelStat {
            // Corrupt panel.json not yet replaced by a new inode/size: skip redundant decode & stderr spam.
            lastPanelMtime = 0
            return false
        }
        if snapshot != nil && !panelDecodeFailed && key == lastPanelStat {
            // Unchanged (dev, ino, size) on an already-valid snapshot (e.g. os.utime heartbeat).
            lastPanelMtime = mtime
            return true
        }
        guard let data = try? Data(contentsOf: panelFile) else {
            snapshot = nil
            lastPanelStat = nil
            lastPanelMtime = 0
            return false
        }
        do {
            snapshot = try JSONDecoder().decode(Snapshot.self, from: data)
            lastPanelStat = key
            lastPanelMtime = mtime
            panelDecodeFailed = false
            return true
        } catch {
            lastPanelStat = key
            lastPanelMtime = 0
            if !panelDecodeFailed {
                panelDecodeFailed = true
                FileHandle.standardError.write(Data("panel.json decode error: \(error)\n".utf8))
            }
            snapshot = nil
            return false
        }
    }

    func refresh() {
        if (NSEvent.pressedMouseButtons & 1) == 0 && !fileDragMode && !dropInFlight {
            idleDragChangeCount = NSPasteboard(name: .drag).changeCount
        }
        if hoverBlocked && !panel.frame.contains(NSEvent.mouseLocation) { hoverBlocked = false }  // lost exit event
        reloadSnapshotFromDisk()
        if fileDragMode || rowDragMode || dropInFlight || modalOpen { return }  // freeze rows while dragging or confirming drop
        _ = reloadAgentMarks()
        let layoutChanged = reloadPanelConfig()
        if hotkeySpec != hotkeyRegistered {
            hotkeyRegistered = hotkeySpec
            let off = ["", "off", "none"].contains(hotkeySpec.lowercased())
            if off { hotKey.unregister() }
            else if !hotKey.register(hotkeySpec) { FileHandle.standardError.write("hotkey not set: \(hotkeySpec)\n".data(using: .utf8)!) }
        }
        if layoutChanged {
            for v in [searchField, chatToggle, searchStatus] as [NSControl] {
                v.font = v === searchField ? NSFont.systemFont(ofSize: fs(12)) : NSFont.systemFont(ofSize: fs(11))
            }
            searchStatus.font = NSFont.monospacedDigitSystemFont(ofSize: fs(11), weight: .regular)
        }
        layout()
        syncSpace()
    }

    /// On the first desktop Space: order the panel in (it joins that Space). Elsewhere: order it
    /// out, so a panel started on another Space, or left on one, never shows there.
    func syncSpace() {
        if fileDragMode || rowDragMode || dropInFlight { return }
        let screen = NSScreen.screens.first { $0.frame.contains(NSPoint(x: anchor.x - 1, y: anchor.y - 1)) }
        let show = onFirstSpace(of: screen) ?? true
        if show && (!panel.isVisible || !panel.isOnActiveSpace) {
            panel.orderFrontRegardless()
        } else if !show && panel.isVisible && !searchMode {  // a search from the hotkey stays
            if expanded { collapse() }
            panel.orderOut(nil)
        }
    }

    /// The daemon wrote or touched (`os.utime`) panel.json in the last 5 s.
    var fresh: Bool {
        guard let snap = snapshot else { return false }
        return Date().timeIntervalSince1970 - max(snap.ts, lastPanelMtime) < Self.staleSeconds
    }

    func pillText() -> NSAttributedString {
        let out = NSMutableAttributedString()
        pillRow = nil
        guard let snap = snapshot, fresh else {
            out.append(text("○ agent-hover: daemon off", infoColor))
            return out
        }
        // The most recently active agent tab (latest hook event) comes first.
        if let r = snap.rows.max(by: { ($0.last ?? $0.since) < ($1.last ?? $1.since) }) {
            pillRow = r
            let name = r.name.count > 32 ? String(r.name.prefix(31)) + "…" : r.name
            var state = r.state
            if r.state == "waiting", let d = r.detail, !d.isEmpty { state += " (\(d))" }
            out.append(stateGlyph(r.state))
            out.append(text(" ", infoColor))
            out.append(text(name, r.buried ? dimColor : .labelColor, bold: true))
            out.append(text("  \(state) \(age(r.last ?? r.since))", infoColor, size: 11))
            out.append(text("     ", infoColor))
        }
        // Folded (stale) rows do not count: an old unanswered question must not keep "? 1" up.
        let visible = snap.rows.filter { !$0.buried && !isStale($0) }
        let counts: [(String, Int)] = [
            ("waiting", visible.filter { $0.state == "waiting" }.count),
            ("done", visible.filter { $0.state == "done" }.count),
            ("working", visible.filter { $0.state == "working" }.count),
        ]
        for (state, n) in counts where n > 0 {
            out.append(stateGlyph(state))
            out.append(text(" \(n)   ", mark(state).1, bold: true))
        }
        let buried = snap.rows.filter { $0.buried && !isStale($0) }.count
        if buried > 0 { out.append(text("▾ \(buried)", infoColor, bold: true)) }
        if out.length == 0 {
            if let n = snap.bus_remote?.count, n > 0 {
                out.append(text("○ \(n) remote", infoColor))
            } else {
                out.append(text("○ \(snap.rows.count) agents", infoColor))
            }
        }
        if !snap.apply { out.append(text("  dry run", dimColor, size: 10)) }
        if snap.update == true { out.append(text("  ↑ update", .systemBlue, size: 10)) }
        if let n = reopenOffer?.sessions.count, n > 0 { out.append(text("  ↻ \(n)", .systemBlue, bold: true)) }
        return out
    }

    func teamKey(_ r: Row) -> String? {
        guard let t = r.bus?.team, !t.isEmpty else { return nil }
        return "\(r.host ?? ""):\(r.bus?.scope ?? ""):\(t)"
    }

    /// Which of `rows` go behind the fold line. Keeps an agent-bus team out of the fold while any teammate is active.
    func foldedStaleTest(_ rows: [Row]) -> (Row) -> Bool {
        let activeTeams = Set(rows.compactMap { !isStale($0) ? teamKey($0) : nil })
        return { r in
            guard self.isStale(r) else { return false }
            if let k = self.teamKey(r), activeTeams.contains(k) { return false }
            return true
        }
    }

    func ageKeptNotices() {
        guard expanded && panel.isVisible else {
            if !keptNotices.isEmpty { keptNotices[0].shownAt = nil }
            return
        }
        let now = Date().timeIntervalSince1970
        if let n = keptNotices.first, n.notice.ok, let t = n.shownAt, now - t >= 6 { keptNotices.removeFirst() }
        if !keptNotices.isEmpty && keptNotices[0].shownAt == nil { keptNotices[0].shownAt = now }
    }

    func layout() {
        if fileDragMode || rowDragMode || dropInFlight { return }  // freeze rows while a drag or drop dialog is active
        layoutBusRoot = snapshot?.bus_root
        ageKeptNotices()
        if docked && !expanded && !searchMode {
            layoutBar()
            return
        }
        if !expanded && !searchMode {
            // Fast collapsed path: skip RowView/FoldView/TeamOverlayView construction & sorting on idle ticks.
            let hadListViews = !rowViews.isEmpty || !closedViews.isEmpty || foldView != nil || teamOverlay.superview != nil
            if hadListViews {
                rowViews.forEach { $0.removeFromSuperview() }
                rowViews = []
                remoteBusViews = []
                highlightedRowView = nil
                highlightedRemoteView = nil
                foldView?.removeFromSuperview()
                foldView = nil
                closedViews.forEach { $0.removeFromSuperview() }
                closedViews = []
                teamOverlay.removeFromSuperview()
                listView.teamBoxes = []
            }
            barView.isHidden = true
            pill.isHidden = false
            root.layer?.cornerRadius = 9
            let newPill = pillText()
            let pillW = max(90, newPill.size().width + pad * 2 + 6)
            let closableCount = fresh ? rowsWithPendingPins(snapshot?.rows ?? []).filter({ isClosableIdle($0) }).count : 0
            pill.closableIdleCount = closableCount
            for v in [searchIcon, closeIdleIcon, searchField, chatToggle, searchStatus, scroll] as [NSView] {
                if !v.isHidden { v.isHidden = true }
            }
            let screen = NSScreen.screens.first(where: { $0.frame.contains(NSPoint(x: anchor.x - 1, y: anchor.y - 1)) })
            var frame = NSRect(x: anchor.x - pillW, y: anchor.y - pillHeight, width: pillW, height: pillHeight)
            if let screen = screen {
                frame.origin.x = max(screen.visibleFrame.minX, frame.origin.x)
                frame.origin.y = max(screen.visibleFrame.minY, frame.origin.y)
            }
            let frameChanged = panel.frame != frame
            if frameChanged {
                inLayout = true
                panel.setFrame(frame, display: false)
                inLayout = false
                root.frame = NSRect(origin: .zero, size: frame.size)
                pill.frame = NSRect(x: 0, y: 0, width: pillW, height: pillHeight)
            } else if pill.frame != NSRect(x: 0, y: 0, width: pillW, height: pillHeight) {
                pill.frame = NSRect(x: 0, y: 0, width: pillW, height: pillHeight)
            }
            if !pill.content.isEqual(to: newPill) || frameChanged || hadListViews {
                pill.content = newPill
                pill.needsDisplay = true
                root.needsDisplay = true
            }
            return
        }
        barView.isHidden = true
        pill.isHidden = false
        root.layer?.cornerRadius = 9
        pill.content = pillText()
        let pillW = max(90, pill.content.size().width + pad * 2 + 6)
        rowViews.forEach { $0.removeFromSuperview() }
        rowViews = []
        remoteBusViews = []
        highlightedRowView = nil
        highlightedRemoteView = nil
        foldView?.removeFromSuperview()
        foldView = nil
        closedViews.forEach { $0.removeFromSuperview() }
        closedViews = []
        let offer = expanded && fresh && !searchMode ? reopenOffer : nil
        let pendingRows = fresh ? rowsWithPendingPins(snapshot?.rows ?? []) : []
        let closableIdle = pendingRows.filter { isClosableIdle($0) }
        pill.closableIdleCount = closableIdle.count
        let all = expanded && fresh ? sorted(pendingRows) : []  // no stale list when the daemon is off
        var rows = filtered(all)
        // Search shows every match; otherwise stale rows go after one fold line.
        let isFoldedStale = foldedStaleTest(rows.map { $0.0 })
        let stale = searchMode ? [] : rows.filter { isFoldedStale($0.0) }
        if !stale.isEmpty { rows = rows.filter { !isFoldedStale($0.0) } + (foldOpen ? stale : []) }
        let foldAt = rows.count - (foldOpen ? stale.count : 0)  // index of the fold line
        // Maximal contiguous runs of 2+ rows sharing a team (never spanning across the fold line).
        var teamOfIndex: [Int: ClosedRange<Int>] = [:]
        var idx = 0
        while idx < rows.count {
            let sectionEnd = idx < foldAt ? foldAt : rows.count
            guard let key = teamKey(rows[idx].0) else { idx += 1; continue }
            var end = idx
            while end + 1 < sectionEnd && teamKey(rows[end + 1].0) == key { end += 1 }
            if end > idx {
                for k in idx...end { teamOfIndex[k] = idx...end }
            }
            idx = end + 1
        }
        let teamStarts = Set(teamOfIndex.values.map { $0.lowerBound })
        let teamEnds = Set(teamOfIndex.values.map { $0.upperBound })
        let teamOuterGap: CGFloat = 2
        let teamInnerPad: CGFloat = 2
        let rawBusRemote = expanded && fresh ? (snapshot?.bus_remote ?? []) : []
        let filteredBusRemote = searchMode && !query.isEmpty ? rawBusRemote.filter { r in
            "\(r.device)/\(r.address)".localizedCaseInsensitiveContains(query)
                || r.role.localizedCaseInsensitiveContains(query)
                || (r.lead.map(formatLead)?.localizedCaseInsensitiveContains(query) == true)
                || (r.cwd ?? "").localizedCaseInsensitiveContains(query)
        } : rawBusRemote
        var remoteBusGroups: [(device: String, items: [BusRemoteSession])] = []
        for item in filteredBusRemote {
            if let lastIdx = remoteBusGroups.indices.last, remoteBusGroups[lastIdx].device == item.device {
                remoteBusGroups[lastIdx].items.append(item)
            } else {
                remoteBusGroups.append((device: item.device, items: [item]))
            }
        }
        let remoteBusLines = remoteBusGroups.reduce(0) { $0 + 1 + $1.items.count }
        let keptNotice = expanded ? keptNotices.first?.notice : nil  // also when the daemon is off
        let daemonNotice = expanded && fresh ? (snapshot?.bus_notice).flatMap {
            Date().timeIntervalSince1970 - $0.ts < 6 ? $0 : nil
        } : nil
        let notices = [daemonNotice, keptNotice].compactMap { $0 }  // from the bottom line up
        let open = !all.isEmpty || !remoteBusGroups.isEmpty || searchMode || offer != nil || !notices.isEmpty
        let barH: CGFloat = searchMode ? fs(30) : 0
        let leftIconsW: CGFloat = open ? fs(22) + (closableIdle.isEmpty ? 0 : fs(22)) : 0
        let width = open ? max(pillW + leftIconsW, listWidth) : pillW
        let screen = NSScreen.screens.first(where: { $0.frame.contains(NSPoint(x: anchor.x - 1, y: anchor.y - 1)) })
        let closed = searchMode && chatQuery == query && query.count >= 2 ? closedResults : []
        let lines = rows.count + (stale.isEmpty ? 0 : 1) + remoteBusLines
            + (closed.isEmpty ? 0 : closed.count + 1) + (offer == nil ? 0 : 1)
        let noticeH = CGFloat(notices.count) * rowHeight  // at the bottom: scrolling cannot hide it
        let teamExtra = CGFloat(teamStarts.count) * (teamOuterGap + teamInnerPad) * 2
        let docH = lines == 0 ? 0 : CGFloat(lines) * rowHeight + teamExtra + 6
        // Stop at the space available below anchor.y so bottom notices never clamp frame.origin.y upward
        // or shift visible session rows under the cursor.
        let availBelowAnchor = screen.map { anchor.y - $0.visibleFrame.minY } ?? 800
        let maxListH = max(rowHeight * 3, availBelowAnchor - pillHeight - barH - noticeH - 8)
        let listH = lines == 0 ? (searchMode ? 4 : 0) : min(docH, maxListH)
        let height = pillHeight + barH + noticeH + listH
        var frame = NSRect(x: anchor.x - width, y: anchor.y - height, width: width, height: height)
        if let screen = screen {
            frame.origin.x = max(screen.visibleFrame.minX, frame.origin.x)
            frame.origin.y = max(screen.visibleFrame.minY, frame.origin.y)
        }
        inLayout = true
        panel.setFrame(frame, display: false)
        inLayout = false
        root.frame = NSRect(origin: .zero, size: frame.size)
        pill.frame = NSRect(x: 0, y: height - pillHeight, width: width, height: pillHeight)
        searchIcon.isHidden = !open
        searchIcon.frame = NSRect(x: pad, y: height - pillHeight + fs(4), width: fs(18), height: fs(18))
        searchIcon.contentTintColor = searchMode ? .controlAccentColor : infoColor
        closeIdleIcon.isHidden = !open || closableIdle.isEmpty
        closeIdleIcon.frame = NSRect(x: pad + fs(22), y: height - pillHeight + fs(4), width: fs(18), height: fs(18))
        closeIdleIcon.toolTip = "Close idle tabs… (\(closableIdle.count) local done/idle)"
        for v in [searchField, chatToggle, searchStatus] as [NSView] { v.isHidden = !searchMode }
        if searchMode {
            let barY = height - pillHeight - barH + 3
            if let n = statusNote, Date().timeIntervalSince(n.since) > 2.9 { statusNote = nil }
            searchStatus.stringValue = statusNote?.text ?? (chatBusy ? "searching…" : query.isEmpty ? ""
                : closed.isEmpty ? "\(rows.count) found" : "\(rows.count) + \(closed.count) closed")
            searchStatus.frame = NSRect(x: width - pad - fs(74), y: barY + 3, width: fs(74), height: fs(16))
            chatToggle.frame = NSRect(x: width - pad - fs(130), y: barY + 1, width: fs(56), height: fs(20))
            searchField.frame = NSRect(x: pad, y: barY, width: width - pad * 3 - fs(130), height: fs(24))
        }
        // Place notices at the bottom of the panel (outside scroll) so appearing or expiring notices
        // expand downward from anchor.y without shifting any session row under the cursor.
        for (i, n) in notices.enumerated() {
            let kept = keptNotice != nil && i == notices.count - 1
            let v = NoticeView(notice: n, waiting: kept ? keptNotices.count - 1 : 0,
                               frame: NSRect(x: 0, y: CGFloat(i) * rowHeight, width: width, height: rowHeight),
                               onClick: !kept ? nil : { [weak self] in
                                   guard let self = self, !self.keptNotices.isEmpty else { return }
                                   self.keptNotices.removeFirst()
                                   self.layout()
                               })
            root.addSubview(v)
            closedViews.append(v)
        }
        scroll.isHidden = lines == 0
        scroll.frame = NSRect(x: 0, y: noticeH, width: width, height: listH)
        listView.frame = NSRect(x: 0, y: 0, width: width, height: max(docH, listH))
        var y: CGFloat = 2
        if let o = offer {
            let v = ReopenLineView(count: o.sessions.count, ended: o.ended,
                                   frame: NSRect(x: 0, y: y, width: width, height: rowHeight),
                                   onDismiss: { [weak self] in self?.dismissReopen(o) },
                                   onClick: { [weak self] in self?.confirmReopen(o) })
            listView.addSubview(v)
            closedViews.append(v)
            y += rowHeight
        }
        func addFold() {
            let f = FoldView(count: stale.count, open: foldOpen, frame: NSRect(x: 0, y: y, width: width, height: rowHeight)) {
                [weak self] in
                guard let self = self else { return }
                // The hover opened it just now: this click meant "open", not "close".
                if self.foldOpen, let t = self.foldHoverOpened, Date().timeIntervalSince(t) < 0.5 { return }
                self.foldHoverOpened = nil
                self.foldOpen.toggle()
                self.foldHoverBlocked = !self.foldOpen  // closed by a click under the cursor
                self.layout()
            }
            let staleRows = stale.map { $0.0 }
            if staleRows.contains(where: { $0.host == nil }) {
                f.onClose = { [weak self] in self?.confirmCloseStale(staleRows) }
            }
            f.menuDelegate = self
            listView.addSubview(f)
            foldView = f
            y += rowHeight
        }
        var teamBoxes: [TeamBox] = []
        var currentTeamTop: CGFloat = 0
        var currentTeamTopRow: NSRect = .zero
        var currentTeamRightInset: CGFloat = 0
        var currentTeamHoverIconCount = 1
        var currentTeamName: String?
        teamOverlay.removeFromSuperview()
        for (i, (r, note)) in rows.enumerated() {
            if !stale.isEmpty && i == foldAt { addFold() }
            if teamStarts.contains(i) {
                y += teamOuterGap
                currentTeamTop = y
                y += teamInnerPad
                currentTeamName = nil
            }
            let v = RowView(row: r, frame: NSRect(x: 0, y: y, width: width, height: rowHeight), note: note) {
                [weak self] row in self?.raise(row)
            }
            v.onPin = { [weak self] row, on in self?.setPin(row, on) }
            v.onHide = { [weak self] row in self?.hide(row) }
            v.onClose = { [weak self] row in self?.confirmCloseRow(row) }
            v.onHoverChange = { [weak self] in
                self?.listView.needsDisplay = true
                self?.teamOverlay.needsDisplay = true
            }
            v.leadChoices = { [weak self] row in self?.leadChoices(row) ?? [] }
            v.busAvailable = busReady(r)
            v.onBusRename = { [weak self] row in self?.promptBusRename(row) }
            v.onBusTeamName = { [weak self] row in self?.promptBusTeamName(row) }
            v.onBusMove = { [weak self] row, lead in self?.sendBusAction("bus_move", row, extra: lead) }
            v.onBusRole = { [weak self] row, role, lead in
                self?.sendBusAction("bus_role", row, extra: lead.merging(["role": role]) { $1 })
            }
            v.onBusEnd = { [weak self] row in self?.confirmBusEnd(row) }
            v.onBusRemove = { [weak self] row in self?.confirmBusRemove(row) }
            v.onBusLead = { [weak self] row in self?.sendRequest("bus_lead", row.session, extra: self?.identity(row) ?? [:]) }
            v.onBusJoin = { [weak self] row, lead in
                self?.sendRequest("bus_join", row.session, extra: (self?.identity(row) ?? [:]).merging(lead) { $1 })
            }
            v.onRowDrag = { [weak self] v, press in self?.trackRowDrag(v, from: press) ?? false }
            v.menuDelegate = self
            v.canHide = r.host == nil && !r.session.hasPrefix("hd-") && !r.buried && snapshot?.apply == true
            v.canClose = isClosableIdle(r) || isClosableFar(r)
            v.blinkOff = blinking.contains(r.session) && !blinkPhase  // rows are rebuilt each second
            if let range = teamOfIndex[i] {
                if r.bus?.role == "orchestrator" {
                    v.teamRole = .lead(hasWorkers: i < range.upperBound)
                } else {
                    v.teamRole = .worker(connectUp: i > range.lowerBound, connectDown: i < range.upperBound)
                }
                if i == range.lowerBound {
                    currentTeamTopRow = v.frame
                    currentTeamRightInset = v.rightWidth()
                    currentTeamHoverIconCount = v.hoverIconCount
                }
                if currentTeamName == nil, let tn = r.bus?.team_name, !tn.isEmpty {
                    currentTeamName = tn
                } else if currentTeamName == nil, let ld = r.bus?.lead, ld.contains("/") {
                    currentTeamName = ld
                }
            }
            listView.addSubview(v)
            rowViews.append(v)
            y += rowHeight
            if teamEnds.contains(i) {
                y += teamInnerPad
                let boxRect = NSRect(x: 4.5, y: currentTeamTop + 0.5, width: width - 9, height: y - currentTeamTop - 1)
                teamBoxes.append(TeamBox(rect: boxRect, topRowRect: currentTeamTopRow,
                                         topRightInset: currentTeamRightInset, topHoverIconCount: currentTeamHoverIconCount,
                                         teamName: currentTeamName))
                y += teamOuterGap
            }
        }
        listView.teamBoxes = teamBoxes
        listView.needsDisplay = true
        teamOverlay.teamBoxes = teamBoxes
        teamOverlay.frame = listView.bounds
        listView.addSubview(teamOverlay)
        teamOverlay.needsDisplay = true
        if !stale.isEmpty && foldAt == rows.count { addFold() }
        for group in remoteBusGroups {
            let h = HeadingView(label: "Remote · \(group.device)",
                                frame: NSRect(x: 0, y: y, width: width, height: rowHeight))
            listView.addSubview(h)
            closedViews.append(h)
            y += rowHeight
            for item in group.items {
                let v = RemoteBusRowView(item: item, frame: NSRect(x: 0, y: y, width: width, height: rowHeight))
                listView.addSubview(v)
                remoteBusViews.append(v)
                closedViews.append(v)
                y += rowHeight
            }
        }
        if !closed.isEmpty {
            let days = closedDays == closedDays.rounded() ? "\(Int(closedDays))" : "\(closedDays)"
            let h = HeadingView(label: "Closed · last \(days) days · click: resume in a new tab",
                                frame: NSRect(x: 0, y: y, width: width, height: rowHeight))
            listView.addSubview(h)
            closedViews.append(h)
            y += rowHeight
            for hit in closed {
                let v = ClosedRowView(hit: hit, frame: NSRect(x: 0, y: y, width: width, height: rowHeight)) {
                    [weak self] hit in self?.resume(hit)
                }
                listView.addSubview(v)
                closedViews.append(v)
                y += rowHeight
            }
        }
        pill.needsDisplay = true
        root.needsDisplay = true
    }

    /// Edge bar: a thin rounded bar at the right edge, as tall as the pill and two rows.
    func layoutBar() {
        rowViews.forEach { $0.removeFromSuperview() }
        rowViews = []
        closedViews.forEach { $0.removeFromSuperview() }  // the notice lines are on root, over the bar
        closedViews = []
        remoteBusViews = []
        highlightedRowView = nil
        highlightedRemoteView = nil
        let anchorScreen = NSScreen.screens.first(where: { $0.frame.contains(NSPoint(x: anchor.x - 1, y: anchor.y - 1)) })
        let vis = fallbackVisibleFrame(anchorScreen)
        let h = pillHeight + rowHeight * 2
        let frame = NSRect(x: vis.maxX - barW, y: max(vis.minY, anchor.y - h), width: barW, height: h)
        inLayout = true
        panel.setFrame(frame, display: false)
        inLayout = false
        root.frame = NSRect(origin: .zero, size: frame.size)
        root.layer?.cornerRadius = barW / 2
        for v in [pill, searchIcon, closeIdleIcon, searchField, chatToggle, searchStatus, scroll] as [NSView] { v.isHidden = true }
        barView.isHidden = false
        barView.frame = root.bounds
        barView.layer?.backgroundColor = barColor().cgColor
        pillRow = nil
    }

    func raise(_ row: Row) {
        sendRequest("raise", row.session)
        collapse()
    }

    /// A closed agent: the daemon opens a new tab, runs `cd <folder>` and types the resume
    /// command without Enter.
    func resume(_ hit: ClosedHit) {
        sendRequest("resume", "", extra: ["agent": hit.agent, "agent_session": hit.agentSession, "cwd": hit.cwd])
        collapse()
    }

    /// The sessions open before a restart, if the daemon offers any.
    var reopenOffer: ReopenOffer? {
        guard fresh, let o = snapshot?.reopen, !o.sessions.isEmpty else { return nil }
        // Dismissed just now: do not wait for the daemon's next panel.json.
        if let t = reopenDismissed, Date().timeIntervalSince(t) < 5 { return nil }
        return o
    }

    /// The reopen line's x: hide the line. The daemon keeps the sessions for `./run.sh reopen`.
    func dismissReopen(_ offer: ReopenOffer) {
        sendRequest("reopen_dismiss", "", extra: ["sessions": offer.sessions.map { $0.agent_session }])
        reopenDismissed = Date()
        layout()
    }

    /// Show a modal alert cleanly above the floating panel and hide any hover preview/info frames.
    /// onVisible runs once, when the dialog is on the screen.
    func runAlert(_ alert: NSAlert, onVisible: (() -> Void)? = nil) -> NSApplication.ModalResponse {
        modalOpen = true
        outsideSince = nil
        hidePreview()
        defer { modalOpen = false; outsideSince = nil }
        let abovePanel = NSWindow.Level(rawValue: NSWindow.Level.statusBar.rawValue + 1)
        alert.window.level = abovePanel
        NSApp.activate(ignoringOtherApps: true)
        // NSAlert.runModal() resets alert.window.level to .modalPanel (8), below .statusBar (25).
        // Lift it back above the floating panel once the modal loop starts. Not with DispatchQueue.main: a
        // caller that runs in a main-queue block holds that queue until the dialog closes.
        RunLoop.main.perform(inModes: [.modalPanel]) {
            guard alert.window.isVisible else { return }
            alert.window.level = abovePanel
            alert.window.makeKeyAndOrderFront(nil)
            onVisible?()
        }
        let answer = alert.runModal()
        NSApp.deactivate()  // the keyboard goes back to the app that had it
        return answer
    }

    /// The reopen line: a dialog lists the sessions (each with a checkbox, all on). Reopen: the
    /// daemon opens a tab per session and runs its resume command. Discard: forget the list.
    func confirmReopen(_ offer: ReopenOffer) {
        let alert = NSAlert()
        let n = offer.sessions.count
        alert.messageText = "Reopen \(n) agent\(n > 1 ? "s" : "")?"
        alert.informativeText = "These Claude Code and Codex sessions were open before the restart. "
            + "Each one opens in a tab in its folder, with its resume command running. Pins and hides come back."
        let boxes = offer.sessions.map { item -> NSButton in
            let folder = (item.cwd ?? "").isEmpty ? "" : "  ·  " + ((item.cwd ?? "") as NSString).lastPathComponent
            let name = (item.name ?? "").isEmpty ? "?" : item.name!
            let b = NSButton(checkboxWithTitle: "\(name)\(folder)  (\(item.agent))", target: nil, action: nil)
            b.state = .on
            b.lineBreakMode = .byTruncatingTail
            return b
        }
        let stack = NSStackView(views: boxes)
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 4
        let width: CGFloat = 380
        for b in boxes { b.widthAnchor.constraint(lessThanOrEqualToConstant: width).isActive = true }
        let fit = stack.fittingSize
        let scrollView = NSScrollView(frame: NSRect(x: 0, y: 0, width: width, height: min(fit.height, 300)))
        scrollView.hasVerticalScroller = fit.height > 300
        scrollView.drawsBackground = false
        stack.frame = NSRect(x: 0, y: 0, width: width, height: fit.height)
        scrollView.documentView = stack
        alert.accessoryView = scrollView
        alert.addButton(withTitle: "Reopen")  // Return
        alert.addButton(withTitle: "Not Now").keyEquivalent = "\u{1b}"  // Esc
        alert.addButton(withTitle: "Discard")  // forget the list; the sessions stay in the search
        let answer = runAlert(alert)
        switch answer {
        case .alertFirstButtonReturn:
            let ids = zip(offer.sessions, boxes).filter { $0.1.state == .on }.map { $0.0.agent_session }
            if !ids.isEmpty { sendRequest("reopen", "", extra: ["sessions": ids]) }
            collapse()
        case .alertThirdButtonReturn:
            sendRequest("reopen_discard", "")
        default:
            break
        }
    }

    /// The hotkey: open the list in search mode, also on another Space; again: close it.
    func hotkeyPressed() {
        if fileDragMode || rowDragMode || dropInFlight { return }
        if searchMode { collapse(); return }
        if !panel.isVisible || !panel.isOnActiveSpace {
            panel.collectionBehavior = [.ignoresCycle, .moveToActiveSpace]
            panel.orderFrontRegardless()
            panel.collectionBehavior = [.ignoresCycle]
        }
        stopIntent()
        hoverBlocked = false
        startSearch()
    }

    /// Folded at the end (not pinned, not new): done or idle for more than fold_idle_h hours, or a
    /// question left unanswered for more than fold_waiting_h hours (an abandoned session).
    func isStale(_ r: Row) -> Bool {
        guard r.pinned != true && r.unseen != true else { return false }
        // Time the Mac slept (lid closed) does not count: a night away does not fold the list.
        let hours = (Date().timeIntervalSince1970 - (r.last ?? r.since) - (r.asleep_s ?? 0)) / 3600
        if r.state == "waiting" { return foldWaitingH > 0 && hours > foldWaitingH }
        return foldIdleH > 0 && ["done", "idle", "ended"].contains(r.state) && hours > foldIdleH
    }

    /// Local rows eligible for the close (×) button: done, idle, or ended (not working or waiting).
    func isClosableIdle(_ r: Row) -> Bool {
        r.host == nil && ["done", "idle", "ended"].contains(r.state)
    }

    /// An idle session in a tmux pane of a trusted device with "close" permission. Not in the bulk close: that is for this Mac only.
    func isClosableFar(_ r: Row) -> Bool {
        r.host != nil && r.canCloseFarCap && r.place != nil && r.agent_session != nil && ["done", "idle"].contains(r.state)
    }

    /// The bus command is there for this row: on this Mac, or on the row's own host.
    func busReady(_ row: Row) -> Bool { row.host == nil ? snapshot?.bus_available == true : row.bus_ok == true }

    /// What the daemon checks before it changes a session: the conversation that the row showed.
    func identity(_ row: Row) -> [String: Any] { ["agent": row.agent, "agent_session": row.agent_session ?? ""] }

    func closableIdleRows() -> [Row] {
        guard fresh else { return [] }
        return sorted(rowsWithPendingPins(snapshot?.rows ?? [])).filter { isClosableIdle($0) }
    }

    /// Close one local done/idle/ended tab after a confirm dialog. The daemon closes it only if
    /// no hook event came since this list ("last") and it is not working (including subagents/tasks).
    func confirmCloseRow(_ row: Row) {
        guard isClosableIdle(row) || isClosableFar(row) else { return }
        let folder = (row.cwd ?? "").isEmpty ? "" : " · " + ((row.cwd ?? "") as NSString).lastPathComponent
        let resumeNote = row.agent == "agy"
            ? "You can resume this conversation later with agy --resume."
            : "Claude Code and Codex sessions can be resumed later from the search."
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Close “\(row.name)”" + (row.host.map { " on \($0)?" } ?? "?")
        alert.informativeText = (row.host.map { "The agent stops, and its tmux pane on \($0) closes. Its subagents and background tasks are not checked. Resume it there later." }
                                 ?? "The agent in this tab stops. \(resumeNote)") + "\n\n"
            + "• \(row.name)\(folder) (\(row.agent), \(row.state) \(shortAge(row.last ?? row.since)))"
        let close = alert.addButton(withTitle: row.host == nil ? "Close Tab" : "Close Pane")
        let cancel = alert.addButton(withTitle: "Cancel")
        close.hasDestructiveAction = true
        close.keyEquivalent = ""
        cancel.keyEquivalent = "\r"  // Return cancels: closing must be a click
        guard runAlert(alert) == .alertFirstButtonReturn else { return }
        let last = row.last ?? row.since
        sendRequest("close", row.session, extra: identity(row).merging(["last": last]) { $1 })
        pendingCloses[row.session] = (last, Date())
        layout()
    }

    /// Bulk close dialog for local done/idle/ended tabs. Unpinned and unfocused tabs start checked;
    /// pinned or focused tabs start unchecked so they are never closed by accident.
    func confirmCloseIdle(_ rows: [Row]) {
        let local = rows.filter { isClosableIdle($0) }
        guard !local.isEmpty else { return }
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Close idle tabs?"
        alert.informativeText = "Choose which local done/idle tabs to close. The agents in checked tabs stop "
            + "(tabs that start working meanwhile stay open). Pinned and focused tabs start unchecked."
        let boxes = local.map { r -> NSButton in
            let folder = (r.cwd ?? "").isEmpty ? "" : " · " + ((r.cwd ?? "") as NSString).lastPathComponent
            var tags: [String] = []
            if r.pinned == true { tags.append("pinned") }
            if r.focused { tags.append("focused") }
            let tagText = tags.isEmpty ? "" : " [\(tags.joined(separator: ", "))]"
            let title = "\(r.name)\(folder)  (\(r.agent), \(r.state) \(shortAge(r.last ?? r.since)))\(tagText)"
            let b = NSButton(checkboxWithTitle: title, target: nil, action: nil)
            b.state = (r.pinned == true || r.focused) ? .off : .on
            b.lineBreakMode = .byTruncatingTail
            return b
        }
        let stack = NSStackView(views: boxes)
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 4
        let width: CGFloat = 400
        for b in boxes { b.widthAnchor.constraint(lessThanOrEqualToConstant: width).isActive = true }
        let fit = stack.fittingSize
        let scrollView = NSScrollView(frame: NSRect(x: 0, y: 0, width: width, height: min(fit.height, 300)))
        scrollView.hasVerticalScroller = fit.height > 300
        scrollView.drawsBackground = false
        stack.frame = NSRect(x: 0, y: 0, width: width, height: fit.height)
        scrollView.documentView = stack
        alert.accessoryView = scrollView
        let close = alert.addButton(withTitle: "Close Tabs")
        let cancel = alert.addButton(withTitle: "Cancel")
        close.hasDestructiveAction = true
        close.keyEquivalent = ""
        cancel.keyEquivalent = "\r"  // Return cancels: closing must be a click
        let helper = CloseBoxesTarget(boxes: boxes, button: close)
        for b in boxes { b.target = helper; b.action = #selector(CloseBoxesTarget.changed(_:)) }
        helper.update()
        let answer = withExtendedLifetime(helper) { runAlert(alert) }
        guard answer == .alertFirstButtonReturn else { return }
        let chosen = zip(local, boxes).filter { $0.1.state == .on }.map { $0.0 }
        guard !chosen.isEmpty else { return }
        let now = Date()
        for r in chosen {
            let last = r.last ?? r.since
            sendRequest("close", r.session, extra: ["last": last])
            pendingCloses[r.session] = (last, now)
        }
        layout()
    }

    /// The stale line's close icon: after a confirm dialog, ask the daemon to close the local stale
    /// tabs. Remote rows stay (the remote scan only reads). The daemon closes a tab only if no hook
    /// event came since this list ("last"): an agent that started work again stays.
    func confirmCloseStale(_ rows: [Row]) {
        let local = rows.filter { $0.host == nil }
        guard !local.isEmpty else { return }
        let n = local.count, plural = local.count > 1 ? "s" : ""
        var lines = local.prefix(12).map { "• \($0.name) (\($0.state) \(shortAge($0.last ?? $0.since)))" }
        if n > 12 { lines.append("and \(n - 12) more") }
        var info = "The agents in these tabs stop. Claude Code and Codex sessions can be resumed later from the search.\n\n"
            + lines.joined(separator: "\n")
        let far = rows.count - n
        if far > 0 { info += "\n\n\(far) remote row\(far > 1 ? "s are" : " is") not closed." }
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Close \(n) stale tab\(plural)?"
        alert.informativeText = info
        let close = alert.addButton(withTitle: "Close \(n) Tab\(plural)")
        let cancel = alert.addButton(withTitle: "Cancel")
        close.hasDestructiveAction = true
        close.keyEquivalent = ""
        cancel.keyEquivalent = "\r"  // Return cancels: closing must be a click
        let answer = runAlert(alert)
        guard answer == .alertFirstButtonReturn else { return }
        let now = Date()
        for r in local {
            let last = r.last ?? r.since
            sendRequest("close", r.session, extra: ["last": last])
            pendingCloses[r.session] = (last, now)
        }
        layout()
    }

    /// Pin or unpin; the daemon keeps the pins.
    func setPin(_ row: Row, _ on: Bool) {
        sendRequest(on ? "pin" : "unpin", row.session)
        pendingPins[row.session] = (on, Date())
        layout()
    }

    /// Hide a tab now (the row's eye icon): the daemon buries it until its state changes.
    func hide(_ row: Row) {
        sendRequest("hide", row.session)
        pendingHides[row.session] = Date()
        pendingPins.removeValue(forKey: row.session)
        layout()
    }

    func sendBusAction(_ action: String, _ row: Row, extra: [String: Any] = [:]) {
        guard let b = row.bus else { return }
        var body = extra
        body["node"] = b.name
        body["agent"] = row.agent
        if let nid = b.native_id { body["native_id"] = nid }
        sendRequest(action, row.session, extra: body.merging(shownIn(row)) { $1 })
    }

    /// The conversation in the row, apart from the node that the action changes ("agent", "native_id").
    func shownIn(_ row: Row) -> [String: Any] { ["row_agent": row.agent, "row_agent_session": row.agent_session ?? ""] }

    func promptBusRename(_ row: Row) {
        guard let b = row.bus else { return }
        let alert = NSAlert()
        alert.messageText = "Rename @\(b.name)"
        alert.informativeText = "Use 1–32 lowercase letters, digits, '-' or '_' (starting with a letter or digit)."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 240, height: 24))
        field.stringValue = b.name
        alert.accessoryView = field
        alert.addButton(withTitle: "Rename")
        alert.addButton(withTitle: "Cancel")
        alert.window.initialFirstResponder = field
        let answer = runAlert(alert)
        guard answer == .alertFirstButtonReturn else { return }
        let raw = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleaned = raw.hasPrefix("@") ? String(raw.dropFirst()) : raw
        guard !cleaned.isEmpty, cleaned != b.name else { return }
        sendBusAction("bus_rename", row, extra: ["new_name": cleaned])
    }

    func promptBusTeamName(_ row: Row) {
        guard let b = row.bus, let leadName = b.team, !leadName.isEmpty, !leadName.contains("/") else { return }
        let alert = NSAlert()
        alert.messageText = "Name team of @\(leadName)"
        alert.informativeText = "Custom team name (max 64 chars). Leave blank to reset to @\(leadName)."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.placeholderString = "@\(leadName)"
        field.stringValue = b.team_name ?? ""
        alert.accessoryView = field
        alert.addButton(withTitle: "Save")
        alert.addButton(withTitle: "Cancel")
        alert.window.initialFirstResponder = field
        let answer = runAlert(alert)
        guard answer == .alertFirstButtonReturn else { return }
        let cleaned = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard cleaned != (b.team_name ?? "") else { return }
        var extra: [String: Any] = ["node": leadName, "team_name": cleaned]
        if b.role == "orchestrator" {
            extra["agent"] = row.agent
            if let nid = b.native_id { extra["native_id"] = nid }
        } else if let nid = b.lead_native_id {
            if let kind = b.lead_kind { extra["agent"] = kind }
            extra["native_id"] = nid
        } else if let leadRow = snapshot?.rows.first(where: { $0.host == row.host && $0.bus?.name == leadName }) {
            extra["agent"] = leadRow.agent
            if let nid = leadRow.bus?.native_id { extra["native_id"] = nid }
        }
        sendRequest("bus_team", row.session, extra: extra.merging(shownIn(row)) { $1 })
    }

    func confirmBusEnd(_ row: Row) {
        guard let b = row.bus else { return }
        let createdTasks = b.created_tasks ?? 0
        let alert = NSAlert()
        alert.messageText = "End group of @\(b.name)?"
        alert.informativeText = "All workers of @\(b.name) become unassigned and are notified."
            + (createdTasks > 0 ? " This lead created \(createdTasks) open task\(createdTasks > 1 ? "s" : "")." : "")
        alert.addButton(withTitle: "End Group")
        if createdTasks > 0 {
            let cancelOpen = alert.addButton(withTitle: "End & Cancel Open Tasks")
            cancelOpen.hasDestructiveAction = true
        }
        alert.addButton(withTitle: "Cancel").keyEquivalent = "\u{1b}"
        let answer = runAlert(alert)
        if answer == .alertFirstButtonReturn {
            sendBusAction("bus_end", row, extra: ["cancel_open": false])
        } else if createdTasks > 0 && answer == .alertSecondButtonReturn {
            sendBusAction("bus_end", row, extra: ["cancel_open": true])
        }
    }

    func confirmBusRemove(_ row: Row) {
        guard let b = row.bus else { return }
        let workerTasks = b.worker_tasks ?? 0
        let blocked = workerTasks > 0
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Remove @\(b.name) from agent-bus?"
        alert.informativeText = blocked
            ? "@\(b.name) owns or is assigned \(workerTasks) open task\(workerTasks > 1 ? "s" : ""). Cancel them or force removal (tasks orphan at lease end)."
            : (b.role == "orchestrator"
                ? "The agent tab stays open; its agent-bus node is removed and its workers become unassigned."
                : "The agent tab stays open; only its agent-bus node is removed.")
        if blocked {
            let cancelBtn = alert.addButton(withTitle: "Remove & Cancel Tasks")
            cancelBtn.hasDestructiveAction = true
            cancelBtn.keyEquivalent = ""
            let forceBtn = alert.addButton(withTitle: "Force Remove")
            forceBtn.hasDestructiveAction = true
            forceBtn.keyEquivalent = ""
            alert.addButton(withTitle: "Cancel").keyEquivalent = "\r"
        } else {
            let rmBtn = alert.addButton(withTitle: "Remove")
            rmBtn.hasDestructiveAction = true
            rmBtn.keyEquivalent = ""
            alert.addButton(withTitle: "Cancel").keyEquivalent = "\r"
        }
        let answer = runAlert(alert)
        if blocked {
            if answer == .alertFirstButtonReturn {
                sendBusAction("bus_rm", row, extra: ["mode": "cancel"])
            } else if answer == .alertSecondButtonReturn {
                sendBusAction("bus_rm", row, extra: ["mode": "force"])
            }
        } else if answer == .alertFirstButtonReturn {
            sendBusAction("bus_rm", row, extra: ["mode": "normal"])
        }
    }

    /// The daemon's rows with the pins, hides and closes not yet in panel.json applied.
    func rowsWithPendingPins(_ rows: [Row]) -> [Row] {
        pendingPins = pendingPins.filter { sid, p in
            Date().timeIntervalSince(p.since) < 5
                && rows.first(where: { $0.session == sid }).map { ($0.pinned == true) != p.on } ?? false
        }
        pendingHides = pendingHides.filter { sid, since in
            Date().timeIntervalSince(since) < 5 && rows.first(where: { $0.session == sid }).map { !$0.buried } ?? false
        }
        pendingCloses = pendingCloses.filter { sid, p in
            guard Date().timeIntervalSince(p.since) < 5,
                  let r = rows.first(where: { $0.session == sid }) else { return false }
            // If the daemon rejected the close because the agent became active or got a new event,
            // clear the pending close at once so the row reappears immediately.
            return r.state != "working" && r.state != "waiting" && abs((r.last ?? r.since) - p.last) <= 0.5
        }
        return rows.compactMap { r in
            if pendingCloses[r.session] != nil { return nil }
            var r = r
            if let p = pendingPins[r.session] { r.pinned = p.on }
            if pendingHides[r.session] != nil { r.buried = true; r.pinned = false }
            return r
        }
    }

    enum SocketSendOutcome {
        case accepted
        case deliveredNoAck
        case rejected(String)
        case unreachable
    }

    static let safeFileFallbackActions: Set<String> = [
        "raise", "peek", "pin", "unpin", "hide", "reopen_dismiss", "dismiss_reopen"
    ]

    static func sendSocketRequest(_ body: Data) -> SocketSendOutcome {
        let pathBytes = Array(requestSock.path.utf8CString)
        var addr = sockaddr_un()
        let maxPathLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard !pathBytes.isEmpty, pathBytes.count <= maxPathLen else { return .unreachable }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return .unreachable }
        defer { _ = Darwin.close(fd) }
        var one: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
        var sndTv = timeval(tv_sec: 0, tv_usec: 250_000)
        _ = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &sndTv, socklen_t(MemoryLayout<timeval>.size))
        var rcvTv = timeval(tv_sec: 0, tv_usec: 500_000)
        _ = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &rcvTv, socklen_t(MemoryLayout<timeval>.size))
        addr.sun_family = sa_family_t(AF_UNIX)
        addr.sun_len = UInt8(min(MemoryLayout<sockaddr_un>.size, 2 + pathBytes.count))
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: maxPathLen) { dst in
                pathBytes.withUnsafeBufferPointer { src in
                    if let base = src.baseAddress {
                        memcpy(dst, base, pathBytes.count)
                    }
                }
            }
        }
        let connected = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.connect(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard connected == 0 else { return .unreachable }
        var packet = body
        packet.append(0x0A)
        var anyBytesSent = false
        let wroteAll = packet.withUnsafeBytes { rawBuf -> Bool in
            guard let base = rawBuf.baseAddress else { return false }
            var sent = 0
            while sent < packet.count {
                let n = Darwin.write(fd, base.advanced(by: sent), packet.count - sent)
                if n < 0 {
                    if errno == EINTR { continue }
                    return false
                }
                if n == 0 { return false }
                anyBytesSent = true
                sent += n
            }
            return true
        }
        if !wroteAll {
            return anyBytesSent ? .deliveredNoAck : .unreachable
        }

        var replyData = Data()
        var buf = [UInt8](repeating: 0, count: 512)
        while replyData.count < 4096 {
            let n = buf.withUnsafeMutableBytes { rawBuf -> Int in
                guard let base = rawBuf.baseAddress else { return -1 }
                return Darwin.read(fd, base, rawBuf.count)
            }
            if n < 0 {
                if errno == EINTR { continue }
                return .deliveredNoAck
            }
            if n == 0 { break }
            replyData.append(contentsOf: buf[0..<n])
            if replyData.contains(0x0A) { break }
        }
        let lineData: Data
        if let nlIdx = replyData.firstIndex(of: 0x0A) {
            lineData = replyData.subdata(in: 0..<nlIdx)
        } else {
            lineData = replyData
        }
        guard !lineData.isEmpty,
              let replyObj = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any],
              let okFlag = replyObj["ok"] as? Bool else {
            return .deliveredNoAck
        }
        if okFlag { return .accepted }
        let errText = (replyObj["error"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        return .rejected((errText?.isEmpty == false) ? errText! : "request rejected by daemon")
    }

    @discardableResult
    func sendRequest(_ action: String, _ session: String, extra: [String: Any] = [:]) -> Bool {
        var obj: [String: Any] = extra
        obj["action"] = action
        obj["session"] = session
        obj["ts"] = Date().timeIntervalSince1970
        guard let body = try? JSONSerialization.data(withJSONObject: obj) else {
            return false
        }
        let allowFileFallback = Self.safeFileFallbackActions.contains(action)
        ipcQueue.async { [weak self] in
            switch Self.sendSocketRequest(body) {
            case .accepted:
                break
            case .deliveredNoAck:
                // Bytes were already written to requests.sock: never replay a duplicate file into requestDir!
                guard !allowFileFallback else { break }
                let msg = "Daemon IPC reply timed out; check state before retrying."
                fputs("agent-hover-panel: \(msg) (action=\(action))\n", stderr)
                DispatchQueue.main.async {
                    self?.setLocalNotice(msg)
                    self?.layout()
                }
            case .rejected(let err):
                fputs("agent-hover-panel: IPC request '\(action)' rejected: \(err)\n", stderr)
                DispatchQueue.main.async {
                    self?.setLocalNotice("Action rejected: \(err)")
                    self?.layout()
                }
            case .unreachable:
                guard allowFileFallback else {
                    let msg = "Daemon IPC socket unavailable; reload or restart agent-hover daemon."
                    fputs("agent-hover-panel: \(msg) (action=\(action))\n", stderr)
                    DispatchQueue.main.async {
                        self?.setLocalNotice(msg)
                        self?.layout()
                    }
                    break
                }
                do {
                    try FileManager.default.createDirectory(at: requestDir, withIntermediateDirectories: true)
                    let id = UUID().uuidString
                    let tmp = requestDir.appendingPathComponent(".\(id).tmp")
                    try body.write(to: tmp)
                    try FileManager.default.moveItem(at: tmp, to: requestDir.appendingPathComponent("\(id).json"))
                } catch {
                    fputs("agent-hover-panel: fallback file request failed (\(action)): \(error)\n", stderr)
                }
            }
        }
        return true
    }

    // MARK: - Row drag (agent-bus: join a team)

    static let busAgents: Set<String> = ["claude", "codex", "agy"]
    static let rowDragStart: CGFloat = 8  // points from the press; a row is about 22 high

    /// A session that agent-bus can move: on this Mac or on a trusted device. Not a row that got its bus
    /// node only from its terminal slot: the node can be of the tab's previous session.
    func canDragRow(_ row: Row) -> Bool {
        row.canAct && fresh && busReady(row) && Self.busAgents.contains(row.agent)
            && row.agent_session?.isEmpty == false && (row.bus == nil || row.bus?.session_verified == true)
    }

    /// True when `row` and `leadScope` belong to the exact same `agent-bus` store on `row.host`
    /// (distinguishing native Windows `effectiveBusScope == "windows"` from WSL/POSIX `scope != "windows"`).
    func sameHostStore(_ row: Row, host leadHost: String?, scope leadScope: String?) -> Bool {
        guard let h = leadHost, h == row.host else { return false }
        return (row.effectiveBusScope == "windows") == (leadScope == "windows")
    }

    func ref(_ l: HostLead) -> LeadRef {
        LeadRef(name: l.name, host: l.host, scope: l.scope,
                address: l.device.map { "\($0)/@\(l.name)" }, binding: [l.agent, l.native_id],
                teamName: l.team_name)
    }

    /// The lead that this Mac names `address`: bare, or "<device>/@<name>". Two hosts with the same device and
    /// lead name: no host, and the daemon refuses it.
    func leadRef(_ address: String) -> LeadRef {
        let found = address.contains("/") ? (snapshot?.bus_host_leads ?? []).map(ref).filter { $0.address == address } : []
        if found.count == 1 { return found[0] }
        return LeadRef(name: address, host: nil, scope: nil, address: address,
                       binding: snapshot?.bus_lead_bindings?[address],
                       teamName: snapshot?.bus_team_names?[address])
    }

    /// The lead of the team that a row shows, or nil. A remote row names its team as its own host/store does.
    func leadRef(of r: Row) -> LeadRef? {
        guard let b = r.bus, b.session_verified == true, let team = b.team, !team.isEmpty else { return nil }
        guard r.host != nil else { return leadRef(team) }
        if !team.contains("/"), let l = snapshot?.bus_host_leads?.first(where: {
            $0.name == team && sameHostStore(r, host: $0.host, scope: $0.scope)
        }) {
            return ref(l)
        }
        if let l = b.join_lead { return leadRef(l) }
        let found = leadRef(team)
        return found.host != nil ? found : nil
    }

    /// The fields of a request that put `source` under this lead, or nil when that cannot work.
    func leadFields(_ source: Row, _ l: LeadRef) -> [String: Any]? {
        var out: [String: Any] = [:]
        if let b = l.binding, b.count == 2 { out = ["lead_agent": b[0], "lead_native_id": b[1]] }
        if let sc = l.scope { out["lead_scope"] = sc }
        if let h = l.host {
            out["lead_host"] = h
            if sameHostStore(source, host: h, scope: l.scope) {
                // Same host & same agent-bus store: its own bare name for the lead, and no cross-device sync.
                out["lead"] = l.name
                return out
            }
            // Another device (or the other store on a dual-store WindowsHost): agent-bus on the source's
            // store must know the lead via `<device>/@<name>`.
            guard let a = l.address else { return nil }
            let far = source.host != nil && (snapshot?.bus_host_leads ?? []).contains {
                $0.host == h && $0.scope == l.scope && $0.trusted
            }
            guard far || snapshot?.bus_leads?.contains(a) == true else { return nil }
            out["lead"] = a
            return out
        }
        guard l.name.contains("/") ? snapshot?.bus_leads?.contains(l.name) == true : l.binding?.count == 2 else { return nil }
        out["lead"] = l.name
        return out
    }

    /// The leads for a row's menus: this Mac, the row's own host/store, then the other devices/stores.
    func leadChoices(_ row: Row) -> [LeadChoice] {
        let hosts = snapshot?.bus_host_leads ?? []
        let known = (snapshot?.bus_leads ?? []).map { leadRef($0) }
        var refs = known.filter { !$0.name.contains("/") && $0.host == nil }
        refs += hosts.filter { sameHostStore(row, host: $0.host, scope: $0.scope) }.map(ref)
        refs += known.filter { $0.name.contains("/") || $0.host != nil }
        if row.host != nil { refs += hosts.filter { $0.trusted }.map(ref) }
        let mine = leadRef(of: row)?.key
        var seen = Set<String>()
        return refs.compactMap { l in
            let here = sameHostStore(row, host: l.host, scope: l.scope)
            // Two hosts with one device name: one line, and the daemon refuses it with the reason.
            guard seen.insert(here ? l.key : l.address ?? l.key).inserted, let f = leadFields(row, l) else { return nil }
            if row.bus?.role == "orchestrator" && l.key == mine { return nil }  // the row itself
            let title = here ? "\(formatLead(l.name)) on \(l.host ?? "")" : formatLead(l.address ?? l.name)
            let team = l.teamName.flatMap { $0.isEmpty ? nil : " — \($0)" } ?? ""
            return LeadChoice(ref: l, title: title + team, remote: !here && (l.address ?? l.name).contains("/"), fields: f,
                              current: l.key == mine)
        }
    }

    /// What a drop of `source` on this row does, or nil when it would change nothing or cannot work.
    func joinTarget(_ source: Row, on rv: RowView) -> JoinTarget? {
        let r = rv.row
        guard r.session != source.session else { return nil }
        if let b = r.bus, b.session_verified != true { return nil }
        if r.bus?.team?.isEmpty == false {  // nil: a team that no one here can reach
            return leadRef(of: r).flatMap { joinTarget(source, lead: $0, rowView: rv, remoteView: nil) }
        }
        guard canDragRow(r) else { return nil }  // it becomes a lead: the same conditions as for the source
        return JoinTarget(lead: nil, leadBinding: nil, teamName: nil, rowView: rv, remoteView: nil)
    }

    func joinTarget(_ source: Row, lead: LeadRef, rowView: RowView?, remoteView: RemoteBusRowView?) -> JoinTarget? {
        guard leadRef(of: source)?.key != lead.key,  // it is that lead, or in that team already
              let f = leadFields(source, lead), let name = f["lead"] as? String else { return nil }
        return JoinTarget(lead: name, leadBinding: lead.binding, leadHost: lead.host, leadScope: lead.scope,
                          teamName: lead.teamName, rowView: rowView, remoteView: remoteView)
    }

    func joinTarget(_ source: Row, at windowPoint: NSPoint) -> JoinTarget? {
        guard !scroll.isHidden, scroll.bounds.contains(scroll.convert(windowPoint, from: nil)) else { return nil }
        let p = listView.convert(windowPoint, from: nil)
        if let rv = rowViews.first(where: { $0.frame.contains(p) }) { return joinTarget(source, on: rv) }
        if let v = remoteBusViews.first(where: { $0.frame.contains(p) }), let l = v.item.join_lead {
            return joinTarget(source, lead: leadRef(l), rowView: nil, remoteView: v)
        }
        return nil
    }

    /// Own mouse loop, as dragLoop: the 1 s refresh does not run in it, so the rows stay in place. The drag
    /// starts when the cursor is out of the row and some points from the press, so a click with a small move
    /// (also at the row's edge) still raises the tab. A release that is not on a target does nothing.
    func trackRowDrag(_ source: RowView, from press: NSPoint) -> Bool {
        guard canDragRow(source.row) else { return false }
        var target: JoinTarget?
        var scrolledAt = -Double.infinity  // when a scroll put another row under the cursor
        while true {
            let e = panel.nextEvent(matching: [.leftMouseDragged, .leftMouseUp], until: Date(timeIntervalSinceNow: 0.05),
                                    inMode: .eventTracking, dequeue: true)
            // The place of the release itself: the cursor can be on another row by the time this runs.
            let win = e.map { $0.locationInWindow } ?? panel.convertPoint(fromScreen: NSEvent.mouseLocation)
            let up = e?.type == .leftMouseUp || (e == nil && (NSEvent.pressedMouseButtons & 1) == 0)
            if !rowDragMode {
                if up { return false }
                if source.bounds.contains(source.convert(win, from: nil))
                    || hypot(win.x - press.x, win.y - press.y) < Self.rowDragStart { continue }
                beginRowDrag(source)
            }
            let old = (highlightedRowView, highlightedRemoteView)
            let scrolled = !up && Date().timeIntervalSince(lastDragAutoScrollAt) >= 0.06 && scrollListAtEdge(win)
            if scrolled { lastDragAutoScrollAt = Date() }
            target = joinTarget(source.row, at: win)
            highlightDrop(target?.rowView, target?.remoteView)
            if scrolled && (highlightedRowView !== old.0 || highlightedRemoteView !== old.1) {
                scrolledAt = continuousSeconds()
            }
            if up { break }
            showDragLabel(source.row, target)
        }
        endRowDrag()
        if let t = target {
            if continuousSeconds() - scrolledAt >= 0.12 {
                dropRow(source.row, t)
            } else {
                setLocalNotice("Nothing changed: the list moved under the cursor. Drag the row again.")
            }
        }
        refresh()
        return true
    }

    func beginRowDrag(_ source: RowView) {
        rowDragMode = true
        stopBlinks()
        hidePreview()
        for v in rowViews { v.rowDropDisabled = joinTarget(source.row, on: v) == nil }
        source.rowDropDisabled = false
        redrawForFileDrag()
    }

    func endRowDrag() {
        rowDragMode = false
        clearDropHighlight()
        dragLabel.orderOut(nil)
        outsideSince = nil
        for v in rowViews { v.rowDropDisabled = false }
        redrawForFileDrag()
    }

    func shortName(_ s: String) -> String { s.count > 32 ? String(s.prefix(31)) + "…" : s }

    func showDragLabel(_ source: Row, _ target: JoinTarget?) {
        let s = NSMutableAttributedString()
        s.append(text(shortName(source.name), .labelColor, bold: true))
        if let t = target {
            if let l = t.lead {
                let on = !l.contains("/") ? t.leadHost.map { " on \($0)" } ?? "" : ""
                s.append(text(" → join \(formatLead(l))\(on)", .controlAccentColor))
                if let tn = t.teamName { s.append(text(" (\(shortName(tn)))", infoColor)) }
            } else if let r = t.rowView?.row {
                s.append(text(" → join \(shortName(r.name))", .controlAccentColor))
                s.append(text(" (becomes a lead)", infoColor))
            }
        } else {
            s.append(text("  drop on a session to join its team", infoColor))
        }
        dragLabelText.attributedStringValue = s
        let fit = dragLabelText.fittingSize
        let size = NSSize(width: ceil(fit.width) + pad * 2, height: ceil(fit.height) + 8)
        let mouse = NSEvent.mouseLocation
        let mouseScreen = NSScreen.screens.first(where: { $0.frame.contains(mouse) }) ?? panel.screen
        let vis = fallbackVisibleFrame(mouseScreen)
        // Below the cursor, and inside the screen: the panel is often at the right edge.
        let x = max(vis.minX, min(mouse.x + 12, vis.maxX - size.width))
        let below = mouse.y - 18 - size.height
        dragLabel.setFrame(NSRect(x: x, y: below < vis.minY ? mouse.y + 14 : below, width: size.width, height: size.height),
                           display: true)
        dragLabelText.frame = NSRect(x: pad, y: 4, width: size.width - pad * 2, height: size.height - 8)
        dragLabel.orderFrontRegardless()
    }

    /// The daemon does the steps (daemon.py _exec_bus_drop) and shows the result in the notice line.
    func dropRow(_ source: Row, _ target: JoinTarget) {
        if let b = source.bus, b.role == "orchestrator" {
            let alert = NSAlert()
            alert.alertStyle = .warning
            let to = target.lead.map(formatLead) ?? "“\(shortName(target.rowView?.row.name ?? "?"))”"
            alert.messageText = "Make @\(b.name) a worker of \(to)?"
            alert.informativeText = "@\(b.name) is a lead now. Its own team ends: its workers become unassigned."
            alert.addButton(withTitle: "Join")
            alert.addButton(withTitle: "Cancel")
            guard runAlert(alert) == .alertFirstButtonReturn else { return }
        }
        var body = identity(source)
        if let b = source.bus {
            body["node"] = b.name
            body["role"] = b.role
            body["current_lead"] = b.lead ?? ""
        }
        if let l = target.lead {
            body["lead"] = l
            if let h = target.leadHost { body["lead_host"] = h }
            if let sc = target.leadScope { body["lead_scope"] = sc }
            if let b = target.leadBinding, b.count >= 2 {
                body["lead_agent"] = b[0]
                body["lead_native_id"] = b[1]
            }
        } else if let r = target.rowView?.row {
            body["target_session"] = r.session
            body["target_agent"] = r.agent
            body["target_agent_session"] = r.agent_session ?? ""
            if let b = r.bus { body["target_node"] = b.name }
        }
        sendRequest("bus_drop", source.session, extra: body)
    }

    // MARK: - File Drag & Drop (agent-bus)

    func hasBusTargets() -> Bool {
        // No bus_root: an older daemon still runs, and bus.py would refuse each send.
        guard let snap = snapshot, fresh, snap.bus_available != false, usableBusRoot(snap.bus_root) else { return false }
        if snap.rows.contains(where: { r in
            guard r.canFileDropCap, let b = r.bus else { return false }
            return b.dropAddress(host: r.host) != nil
        }) { return true }
        return snap.bus_remote?.contains(where: { $0.acceptsDrop }) ?? false
    }

    /// Lightweight type-only pasteboard check used during drag polling and hover.
    /// Never calls `item.string(forType: .fileURL)` so lazy/promised pasteboard providers cannot
    /// block the main thread before the user actually drops.
    func pasteboardAdvertisesFilesOnly(_ pb: NSPasteboard) -> Bool {
        guard pb.types?.contains(.fileURL) == true else { return false }
        guard let items = pb.pasteboardItems, !items.isEmpty else { return false }
        if items.count > 20 { return true }
        for item in items {
            if !item.types.contains(.fileURL) {
                return false
            }
        }
        return true
    }

    func isValidFileDragPasteboard(_ pb: NSPasteboard) -> Bool {
        let cc = pb.changeCount
        if cc == lastCheckedDragChangeCount {
            return lastCheckedDragValid
        }
        let valid = pasteboardAdvertisesFilesOnly(pb)
        lastCheckedDragChangeCount = cc
        lastCheckedDragValid = valid
        return valid
    }

    func isSystemFileDrag() -> Bool {
        guard hasBusTargets() else { return false }
        let pb = NSPasteboard(name: .drag)
        guard pb.changeCount != idleDragChangeCount else { return false }
        return isValidFileDragPasteboard(pb)
    }

    func pollFileDrag() {
        // A release and a new press between two polls: the count of presses shows it, the button state does not.
        let presses = Self.pressCount()
        let ownDrag = fileDragMode && dragPressCount == presses  // the new press started this file drag already
        let graceNewPress = fileDragMode && dragReleaseGraceSince != nil && presses != dragPressCount
        let newPress = (wasMouseDown && presses != polledPressCount && !ownDrag) || graceNewPress
        polledPressCount = presses
        if newPress && fileDragMode && !modalOpen && !dropInFlight {
            endedDragSeq = dragSeq  // its rows are not frozen any more: refuse its late drop
            endFileDrag(restore: true)
        }
        let down = (NSEvent.pressedMouseButtons & 1) != 0 && !newPress
        if !down {
            if wasMouseDown || graceNewPress {
                wasMouseDown = false
                // After a new press, the pasteboard can already hold its drag: only the count of the last poll is old.
                idleDragChangeCount = newPress ? polledDragChangeCount : NSPasteboard(name: .drag).changeCount
                lastCheckedDragChangeCount = -1
                lastCheckedDragValid = false
            }
            if fileDragMode && !modalOpen && !dropInFlight {
                if draggingOverPanel {
                    let now = Date()
                    if dragReleaseGraceSince == nil { dragReleaseGraceSince = now }
                    if now.timeIntervalSince(dragReleaseGraceSince!) >= 0.25 {
                        endedDragSeq = dragSeq
                        endFileDrag(restore: true)
                    }
                } else {
                    endFileDrag(restore: true)
                }
            }
            if !fileDragMode && !dropInFlight {
                stopDragPolling()
            }
            return
        }
        dragReleaseGraceSince = nil
        wasMouseDown = true
        polledDragChangeCount = NSPasteboard(name: .drag).changeCount
        if modalOpen || dropInFlight || animating || rowDragMode { return }
        if !fileDragMode {
            // Check panel visibility and proximity halo BEFORE touching the drag pasteboard.
            guard panel.isVisible else { return }
            let halo = panel.frame.insetBy(dx: -dragExpandPx, dy: -dragExpandPx)
            guard halo.contains(NSEvent.mouseLocation) else { return }
            if isSystemFileDrag() {
                beginFileDrag()
            }
        } else if draggingOverPanel && dragDropAllowed {
            // Intentional spec: once expanded by a file drag, keep the panel expanded and frozen
            // until drop or mouse release (do not collapse mid-drag when cursor briefly leaves).
            autoScrollListDuringDrag()
        }
    }

    func autoScrollListDuringDrag(at windowPoint: NSPoint? = nil) {
        guard fileDragMode, draggingOverPanel, dragDropAllowed, expanded, !scroll.isHidden else { return }
        let now = Date()
        guard now.timeIntervalSince(lastDragAutoScrollAt) >= 0.06 else { return }
        let winPt = windowPoint ?? panel.convertPoint(fromScreen: NSEvent.mouseLocation)
        let prevRow = highlightedRowView
        let prevRem = highlightedRemoteView
        guard scrollListAtEdge(winPt) else { return }
        lastDragAutoScrollAt = now
        _ = updateDropHighlight(at: winPt)
        if highlightedRowView !== prevRow || highlightedRemoteView !== prevRem {
            lastAutoScrollHighlightAt = continuousSeconds()
            panel.displayIfNeeded()
        }
    }

    /// One scroll step when the cursor is near the top or the bottom of the list. True when the list moved.
    func scrollListAtEdge(_ winPt: NSPoint) -> Bool {
        let docH = listView.bounds.height
        let visRect = scroll.documentVisibleRect
        let maxY = max(0, docH - visRect.height)
        guard maxY > 0.5 else { return false }
        let inScroll = scroll.convert(winPt, from: nil)
        guard scroll.bounds.contains(inScroll) else { return false }
        let edgeZone = min(max(rowHeight * 1.5, 28), scroll.bounds.height * 0.25)
        let distFromTop = scroll.isFlipped ? inScroll.y : (scroll.bounds.height - inScroll.y)
        let distFromBottom = scroll.isFlipped ? (scroll.bounds.height - inScroll.y) : inScroll.y
        let sign: CGFloat = listView.isFlipped ? 1 : -1
        var delta: CGFloat = 0
        if distFromBottom < edgeZone {
            let factor = max(0.35, (edgeZone - distFromBottom) / edgeZone)
            delta = sign * rowHeight * 0.9 * factor
        } else if distFromTop < edgeZone {
            let factor = max(0.35, (edgeZone - distFromTop) / edgeZone)
            delta = -sign * rowHeight * 0.9 * factor
        }
        guard delta != 0 else { return false }
        let curY = visRect.origin.y
        let nextY = min(maxY, max(0, curY + delta))
        guard abs(nextY - curY) > 0.5 else { return false }
        scroll.contentView.scroll(to: NSPoint(x: visRect.origin.x, y: nextY))
        scroll.reflectScrolledClipView(scroll.contentView)
        return true
    }

    func hasFoldedBusTargets() -> Bool {
        guard !foldOpen, !searchMode, let snap = snapshot, fresh else { return false }
        let rows = rowsWithPendingPins(snap.rows)
        let folded = foldedStaleTest(rows)
        return rows.contains(where: { r in
            guard folded(r), r.canFileDropCap, let b = r.bus else { return false }
            return b.dropAddress(host: r.host) != nil
        })
    }

    func beginFileDrag() {
        guard !fileDragMode else { return }
        startDragPolling()
        dragInitialState = DragInitialState(expanded: expanded, searchMode: searchMode,
                                            foldOpen: foldOpen, docked: docked)
        dragPressCount = Self.pressCount()
        stopIntent()
        stopBlinks()
        hidePreview()
        hoverBlocked = false
        let needExpand = !expanded
        let needUnfold = hasFoldedBusTargets()
        if needExpand { expanded = true }
        if needUnfold { foldOpen = true }
        if needExpand || needUnfold {
            layout()
        }
        fileDragMode = true
        root.layer?.borderWidth = 1.5
        root.layer?.borderColor = NSColor.controlAccentColor.withAlphaComponent(0.75).cgColor
        redrawForFileDrag()
    }

    func redrawForFileDrag() {
        for v in rowViews { v.needsDisplay = true }
        for v in remoteBusViews { v.needsDisplay = true }
        foldView?.needsDisplay = true
        listView.needsDisplay = true
        teamOverlay.needsDisplay = true
        pill.needsDisplay = true
    }

    func clearDropHighlight() {
        if let rv = highlightedRowView {
            rv.dropHighlight = false
            rv.needsDisplay = true
            highlightedRowView = nil
        }
        if let rbv = highlightedRemoteView {
            rbv.dropHighlight = false
            rbv.needsDisplay = true
            highlightedRemoteView = nil
        }
    }

    func usableBusRoot(_ root: String?) -> Bool { root?.hasPrefix("/") == true }

    func dropTarget(at windowPoint: NSPoint) -> DropTarget? {
        guard expanded, usableBusRoot(layoutBusRoot) else { return nil }
        let inScroll = scroll.convert(windowPoint, from: nil)
        guard scroll.bounds.contains(inScroll) else { return nil }
        let p = listView.convert(windowPoint, from: nil)
        for rv in rowViews where rv.frame.contains(p) {
            guard let addr = rv.dropTargetAddress else { return nil }
            let isLocal = rv.row.host == nil
            let rMeta: [String: String]? = isLocal ? nil : rv.row.bus?.remote_presence.map { rp in
                [
                    "kind": rp.kind,
                    "role": rp.role,
                    "lead": rp.lead ?? "",
                    "cwd": rp.cwd ?? "",
                ]
            }
            let trimmedSid = rv.row.agent_session?.trimmingCharacters(in: .whitespacesAndNewlines)
            let expSid = (trimmedSid?.isEmpty == false) ? trimmedSid : nil
            return DropTarget(
                address: addr,
                displayName: rv.row.name,
                session: rv.row.session,
                agent: rv.row.agent,
                nativeId: isLocal ? rv.row.bus?.native_id : nil,
                expectedSessionId: expSid,
                remoteMeta: rMeta,
                isLocal: isLocal,
                busRoot: layoutBusRoot,
                rowView: rv,
                remoteView: nil
            )
        }
        for rbv in remoteBusViews where rbv.frame.contains(p) {
            guard rbv.item.acceptsDrop else { return nil }
            let addr = "\(rbv.item.device)/\(rbv.item.address)"
            let rMeta: [String: String] = [
                "kind": rbv.item.kind,
                "role": rbv.item.role,
                "lead": rbv.item.lead ?? "",
                "cwd": rbv.item.cwd ?? "",
            ]
            return DropTarget(
                address: addr,
                displayName: addr,
                session: "",
                agent: nil,
                nativeId: nil,
                expectedSessionId: nil,
                remoteMeta: rMeta,
                isLocal: false,
                busRoot: layoutBusRoot,
                rowView: nil,
                remoteView: rbv
            )
        }
        return nil
    }

    func highlightDrop(_ rowView: RowView?, _ remoteView: RemoteBusRowView?) {
        guard rowView !== highlightedRowView || remoteView !== highlightedRemoteView else { return }
        clearDropHighlight()
        if let rv = rowView {
            rv.dropHighlight = true
            rv.needsDisplay = true
            highlightedRowView = rv
        } else if let rbv = remoteView {
            rbv.dropHighlight = true
            rbv.needsDisplay = true
            highlightedRemoteView = rbv
        }
    }

    func updateDropHighlight(at windowPoint: NSPoint) -> NSDragOperation {
        let target = dropTarget(at: windowPoint)
        highlightDrop(target?.rowView, target?.remoteView)
        return target != nil ? .copy : []
    }

    func dragAllowsCopy(_ sender: NSDraggingInfo) -> Bool {
        sender.draggingSourceOperationMask.contains(.copy)
    }

    func adoptDragSequenceIfNeeded(_ seq: Int, pasteboard: NSPasteboard) {
        if fileDragMode && seq != dragSeq {
            // A distinct drag sequence arrived (for example during the 250 ms release grace of the previous drag):
            // refresh press and pasteboard baselines so pollFileDrag tracks the new drag instead of ending it.
            dragPressCount = Self.pressCount()
            polledPressCount = dragPressCount
            wasMouseDown = (NSEvent.pressedMouseButtons & 1) != 0
            polledDragChangeCount = pasteboard.changeCount
        }
        dragSeq = seq
    }

    func handleDragEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        guard !dropInFlight && !modalOpen else { clearDropHighlight(); return [] }
        let seq = sender.draggingSequenceNumber
        guard seq != endedDragSeq else { dragDropAllowed = false; clearDropHighlight(); return [] }
        guard hasBusTargets() else { dragDropAllowed = false; return [] }
        guard isValidFileDragPasteboard(sender.draggingPasteboard) else {
            dragDropAllowed = false
            clearDropHighlight()
            return []
        }
        adoptDragSequenceIfNeeded(seq, pasteboard: sender.draggingPasteboard)
        startDragPolling()
        draggingOverPanel = true
        dragReleaseGraceSince = nil
        if !fileDragMode { beginFileDrag() }
        guard dragAllowsCopy(sender) else {
            dragDropAllowed = false
            clearDropHighlight()
            return []
        }
        dragDropAllowed = true
        return updateDropHighlight(at: sender.draggingLocation)
    }

    func handleDragUpdated(_ sender: NSDraggingInfo) -> NSDragOperation {
        guard !dropInFlight && !modalOpen else { clearDropHighlight(); return [] }
        guard fileDragMode else { return handleDragEntered(sender) }
        let seq = sender.draggingSequenceNumber
        guard seq != endedDragSeq else { dragDropAllowed = false; clearDropHighlight(); return [] }
        draggingOverPanel = true
        dragReleaseGraceSince = nil
        guard dragAllowsCopy(sender), isValidFileDragPasteboard(sender.draggingPasteboard) else {
            dragDropAllowed = false
            clearDropHighlight()
            return []
        }
        adoptDragSequenceIfNeeded(seq, pasteboard: sender.draggingPasteboard)
        dragDropAllowed = true
        autoScrollListDuringDrag(at: sender.draggingLocation)
        return updateDropHighlight(at: sender.draggingLocation)
    }

    func handleDragExited(_ sender: NSDraggingInfo?) {
        if let s = sender, fileDragMode, s.draggingSequenceNumber != dragSeq { return }
        draggingOverPanel = false
        dragDropAllowed = false
        clearDropHighlight()
    }

    /// Capture independent file URL values while the drag session is still active, bounded by a
    /// short timeout so a stalled lazy pasteboard provider cannot freeze the panel permanently.
    enum BoundedURLRead {
        case ok([URL])
        case invalid
        case timedOut
    }

    func captureDroppedFileURLsBounded(_ items: [NSPasteboardItem], timeoutSeconds: Double = 2.0) -> BoundedURLRead {
        let sem = DispatchSemaphore(value: 0)
        var result: BoundedURLRead = .invalid
        DispatchQueue.global(qos: .userInitiated).async {
            var urls: [URL] = []
            urls.reserveCapacity(items.count)
            for item in items {
                guard let raw = item.string(forType: .fileURL),
                      let url = URL(string: raw),
                      isLocalFileURL(url) else {
                    result = .invalid
                    sem.signal()
                    return
                }
                urls.append(url)
            }
            result = .ok(urls)
            sem.signal()
        }
        if sem.wait(timeout: .now() + timeoutSeconds) == .timedOut {
            return .timedOut
        }
        return result
    }

    /// A confirm dialog that is visible only this long after the drop has no Return key for Send: by then the
    /// user can be typing in another app. The time includes the opening of the dialog itself.
    static let promptDropSeconds = 0.4

    static func pressCount() -> UInt32 {
        CGEventSource.counterForEventType(.combinedSessionState, eventType: .leftMouseDown)
    }

    /// When the button was released, in continuousSeconds: a busy main thread gets the drop later than that.
    func releaseTime() -> Double {
        // A click after the drop: its release is not the drop, so the drop is of unknown age. Treat it as old.
        guard Self.pressCount() == dragPressCount else { return -.infinity }
        let now = continuousSeconds()
        let up = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .leftMouseUp)
        let down = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .leftMouseDown)
        // Else the system did not record the release of this drag yet: it is now.
        return up >= 0 && up < down ? now - up : now
    }

    func handlePerformDrop(_ sender: NSDraggingInfo) -> Bool {
        let droppedAt = releaseTime()
        guard !dropInFlight && !modalOpen else {
            dragDropAllowed = false
            clearDropHighlight()
            return false
        }
        guard sender.draggingSequenceNumber != endedDragSeq else {
            dragDropAllowed = false
            clearDropHighlight()
            setLocalNotice("Nothing sent: the drop arrived too late. Drop the files again.")
            layout()
            return false
        }
        guard dragAllowsCopy(sender),
              let target = dropTarget(at: sender.draggingLocation) else {
            dragDropAllowed = false
            clearDropHighlight()
            return false
        }
        let matchesHighlight = (target.rowView != nil && target.rowView === highlightedRowView)
            || (target.remoteView != nil && target.remoteView === highlightedRemoteView)
        guard matchesHighlight, continuousSeconds() - lastAutoScrollHighlightAt >= 0.12 else {
            draggingOverPanel = false
            dragDropAllowed = false
            clearDropHighlight()
            setLocalNotice("Nothing sent: the list moved under the cursor. Drop the files again.")
            endFileDrag(restore: true)
            return false
        }
        let pb = sender.draggingPasteboard
        guard pb.types?.contains(.fileURL) == true,
              let items = pb.pasteboardItems, !items.isEmpty else {
            dragDropAllowed = false
            clearDropHighlight()
            return false
        }
        if items.count > 20 {
            dropInFlight = true
            draggingOverPanel = false
            dragDropAllowed = false
            clearDropHighlight()
            prepareAndConfirmDrop(urls: [], target: target, droppedAt: droppedAt, tooManyCount: items.count)
            return true
        }
        for item in items {
            if !item.types.contains(.fileURL) {
                dragDropAllowed = false
                clearDropHighlight()
                return false
            }
        }
        // Capture independent URL values BEFORE returning from performDragOperation so lazy drag
        // providers cannot release their data or be overwritten by a subsequent drag, while bounding
        // the wait so an unresponsive provider cannot hang the panel.
        switch captureDroppedFileURLsBounded(items) {
        case .ok(let urls):
            guard !urls.isEmpty else {
                dragDropAllowed = false
                clearDropHighlight()
                return false
            }
            dropInFlight = true
            draggingOverPanel = false
            dragDropAllowed = false
            clearDropHighlight()
            prepareAndConfirmDrop(urls: urls, target: target, droppedAt: droppedAt)
            return true
        case .invalid:
            dragDropAllowed = false
            clearDropHighlight()
            return false
        case .timedOut:
            draggingOverPanel = false
            dragDropAllowed = false
            clearDropHighlight()
            let msg = "Timed out reading dropped files from the source app; try again."
            setLocalNotice(msg)
            postMacNotification(title: "agent-bus file send timed out", message: msg)
            endFileDrag(restore: true)
            return false
        }
    }

    func handleDragEnded(_ sender: NSDraggingInfo) {
        if fileDragMode && sender.draggingSequenceNumber != dragSeq { return }
        draggingOverPanel = false
        dragDropAllowed = false
        if !dropInFlight && !modalOpen && fileDragMode {
            endFileDrag(restore: true)
        }
    }

    struct PreparedDrop {
        let tooManyCount: Int?
        let sizeOverflow: Bool
        let missing: [String]
        let folders: [String]
        let originalPaths: [String]
        let resolvedPaths: [String]
        let approvedIds: [[NSNumber]]
        let fileLines: [String]
        let totalBytes: Int64
    }

    /// Inspect dropped file metadata (filePathURL, realpath, stat, size) off the main thread under
    /// a bounded timeout so unresponsive network volumes never block or wedge the panel.
    func prepareAndConfirmDrop(urls: [URL], target: DropTarget, droppedAt: Double, tooManyCount: Int? = nil) {
        dropPrepToken += 1
        let token = dropPrepToken
        if let overCount = tooManyCount ?? (urls.count > 20 ? urls.count : nil) {
            let prep = PreparedDrop(tooManyCount: overCount, sizeOverflow: false,
                                    missing: [], folders: [], originalPaths: [],
                                    resolvedPaths: [], approvedIds: [], fileLines: [], totalBytes: 0)
            DispatchQueue.main.async { [weak self] in
                guard let self = self, self.dropInFlight, self.dropPrepToken == token else { return }
                self.dropPrepToken += 1
                self.confirmAndSendDrop(prep: prep, target: target, droppedAt: droppedAt)
            }
            return
        }
        // Bounded 5 s deadline covering filePathURL / realpath / stat I/O.
        DispatchQueue.main.asyncAfter(deadline: .now() + 5.0) { [weak self] in
            guard let self = self, self.dropInFlight, self.dropPrepToken == token, !self.modalOpen else { return }
            self.dropPrepToken += 1
            self.dropInFlight = false
            let msg = "Timed out reading dropped file metadata; check the volume and try again."
            self.setLocalNotice(msg)
            self.postMacNotification(title: "agent-bus file send timed out", message: msg)
            self.endFileDrag(restore: true)
        }
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let fm = FileManager.default
            var folders: [String] = []
            var missing: [String] = []
            var originalPaths: [String] = []
            var resolvedPaths: [String] = []
            var approvedIds: [[NSNumber]] = []
            var fileLines: [String] = []
            var totalBytes: Int64 = 0
            var sizeOverflow = false
            for rawURL in urls {
                let u = (rawURL as NSURL).filePathURL ?? rawURL
                guard isLocalFileURL(u), !u.path.isEmpty, let real = resolveRealPath(u.path) else {
                    missing.append(u.lastPathComponent.isEmpty ? rawURL.absoluteString : u.lastPathComponent)
                    continue
                }
                var isDir: ObjCBool = false
                if fm.fileExists(atPath: real, isDirectory: &isDir), isDir.boolValue {
                    folders.append((real as NSString).lastPathComponent)
                    continue
                }
                guard let fid = fileIdentity(real) else {
                    missing.append(u.lastPathComponent)
                    continue
                }
                let sz = fid[2].int64Value
                let (nextTotal, overflow) = totalBytes.addingReportingOverflow(sz)
                if sz < 0 || overflow {
                    sizeOverflow = true
                    break
                }
                totalBytes = nextTotal
                originalPaths.append(u.path)
                resolvedPaths.append(real)
                approvedIds.append(fid)
                let realDisp = escapeDisplayPath(shortHomePath(real))
                let origNorm = (u.path as NSString).standardizingPath
                if origNorm != real && (u.lastPathComponent != (real as NSString).lastPathComponent) {
                    fileLines.append("• \(escapeDisplayPath(u.lastPathComponent)) → \(realDisp) (\(formatBytes(sz)))")
                } else {
                    fileLines.append("• \(realDisp) (\(formatBytes(sz)))")
                }
            }
            let prep = PreparedDrop(
                tooManyCount: nil,
                sizeOverflow: sizeOverflow,
                missing: missing,
                folders: folders,
                originalPaths: originalPaths,
                resolvedPaths: resolvedPaths,
                approvedIds: approvedIds,
                fileLines: fileLines,
                totalBytes: totalBytes
            )
            DispatchQueue.main.async {
                guard let self = self, self.dropInFlight, self.dropPrepToken == token else { return }
                self.dropPrepToken += 1
                self.confirmAndSendDrop(prep: prep, target: target, droppedAt: droppedAt)
            }
        }
    }

    /// Re-verify against the latest `panel.json` snapshot that `target` is still live and still has
    /// `file_drop` permission (`canFileDropCap` / `acceptsDrop`). Returns `nil` when allowed, or a
    /// human-readable error message when permission/freshness/session changed while confirming.
    func fileDropValidationError(for target: DropTarget) -> String? {
        guard reloadSnapshotFromDisk(),
              let snap = snapshot, fresh, snap.bus_available != false, usableBusRoot(snap.bus_root) else {
            return "Nothing sent: the agent-hover daemon snapshot is offline or stale."
        }
        guard snap.bus_root == target.busRoot else {
            return "Nothing sent: the agent-bus folder changed while confirming. Drop the files again."
        }
        if !target.session.isEmpty {
            guard let row = snap.rows.first(where: { $0.session == target.session }) else {
                return "Nothing sent: \(target.address) is no longer in the panel."
            }
            guard row.canFileDropCap else {
                return "Nothing sent: file drop permission is not allowed on \(row.host ?? target.address)."
            }
            guard row.bus?.dropAddress(host: row.host) == target.address else {
                return "Nothing sent: \(target.address) changed session while confirming."
            }
            if let ag = target.agent, row.agent != ag {
                return "Nothing sent: \(target.address) changed agent while confirming."
            }
            if let expSid = target.expectedSessionId {
                let curSid = row.agent_session?.trimmingCharacters(in: .whitespacesAndNewlines)
                if curSid != expSid {
                    return "Nothing sent: \(target.address) changed session ID while confirming."
                }
            }
            if target.isLocal, let nid = target.nativeId, row.bus?.native_id != nid {
                return "Nothing sent: \(target.address) changed session ID while confirming."
            }
            return nil
        }
        guard let rem = (snap.bus_remote ?? []).first(where: { "\($0.device)/\($0.address)" == target.address }) else {
            return "Nothing sent: \(target.address) is no longer online."
        }
        guard rem.acceptsDrop else {
            return "Nothing sent: file drop permission is not allowed on \(rem.device)."
        }
        return nil
    }

    func confirmAndSendDrop(prep: PreparedDrop, target: DropTarget, droppedAt: Double) {
        defer {
            dropInFlight = false
            endFileDrag(restore: true)
        }
        if let count = prep.tooManyCount {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "Too many files (\(count))"
            alert.informativeText = "agent-bus allows at most 20 files in one message. Send an archive instead."
            alert.addButton(withTitle: "OK")
            _ = runAlert(alert)
            return
        }
        if prep.sizeOverflow {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "Files are too large"
            alert.informativeText = "Combined file size exceeds the supported limit."
            alert.addButton(withTitle: "OK")
            _ = runAlert(alert)
            return
        }
        if !prep.missing.isEmpty {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "Cannot read file"
            alert.informativeText = "File not found or broken symlink: \(prep.missing[0])."
            alert.addButton(withTitle: "OK")
            _ = runAlert(alert)
            return
        }
        if !prep.folders.isEmpty {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "Cannot send folders"
            alert.informativeText = "agent-bus sends single files only (found folder: \(prep.folders[0])). "
                + "Compress it to a .zip archive first."
            alert.addButton(withTitle: "OK")
            _ = runAlert(alert)
            return
        }
        if let permErr = fileDropValidationError(for: target) {
            setLocalNotice(permErr)
            layout()
            return
        }
        let originalPaths = prep.originalPaths
        let resolvedPaths = prep.resolvedPaths
        let approvedIds = prep.approvedIds
        let fileLines = prep.fileLines
        let totalBytes = prep.totalBytes
        let firstName = escapeDisplayPath((resolvedPaths[0] as NSString).lastPathComponent)
        let summary = resolvedPaths.count == 1
            ? "“\(firstName)” (\(formatBytes(totalBytes)))"
            : "\(resolvedPaths.count) files (\(formatBytes(totalBytes)))"
        let alert = NSAlert()
        alert.messageText = "Send \(summary) to \(target.address)?"
        // The row's name can come from a remote host: escaped, short, and on its own line after the address.
        let rowLine = target.displayName == target.address
            ? "" : "\nSession name: “\(escapeDisplayPath(String(target.displayName.prefix(80))))”"
        if target.isLocal {
            alert.informativeText = "Target: \(target.address)\(rowLine)"
        } else {
            alert.informativeText = "Target: \(target.address) [remote address]\(rowLine)\n"
                + "Remote sends route by address, not session ID. If another session takes \(target.address) before sync finishes, it will receive these files."
        }
        let accW: CGFloat = 380
        let listH: CGFloat = min(180, max(48, CGFloat(fileLines.count) * 18 + 12))
        let noteH: CGFloat = 24
        let gap: CGFloat = 8
        let accessory = NSView(frame: NSRect(x: 0, y: 0, width: accW, height: listH + gap + noteH))
        let fileScroll = NSScrollView(frame: NSRect(x: 0, y: noteH + gap, width: accW, height: listH))
        fileScroll.borderType = .bezelBorder
        fileScroll.hasVerticalScroller = true
        fileScroll.autohidesScrollers = true
        let fileText = NSTextView(frame: NSRect(x: 0, y: 0, width: accW - 2, height: listH - 2))
        fileText.isEditable = false
        fileText.isSelectable = true
        fileText.drawsBackground = true
        fileText.backgroundColor = .textBackgroundColor
        fileText.font = NSFont.systemFont(ofSize: 11.5)
        fileText.textColor = .labelColor
        fileText.textContainerInset = NSSize(width: 4, height: 4)
        fileText.isVerticallyResizable = true
        fileText.isHorizontallyResizable = false
        fileText.autoresizingMask = [.width]
        fileText.textContainer?.widthTracksTextView = true
        fileText.textContainer?.containerSize = NSSize(width: accW - 20, height: CGFloat.greatestFiniteMagnitude)
        fileText.string = fileLines.joined(separator: "\n")
        fileScroll.documentView = fileText
        accessory.addSubview(fileScroll)
        let noteField = NSTextField(frame: NSRect(x: 0, y: 0, width: accW, height: noteH))
        noteField.placeholderString = "Optional note (leave blank for default)"
        accessory.addSubview(noteField)
        alert.accessoryView = accessory
        let sendBtn = alert.addButton(withTitle: "Send")
        sendBtn.keyEquivalent = ""  // Return confirms (default Yes) from the moment that the dialog is visible
        let cancelBtn = alert.addButton(withTitle: "Cancel")
        cancelBtn.keyEquivalent = "\u{1b}"
        alert.window.initialFirstResponder = noteField
        var note = ""
        var firstShow = true
        while true {
            let isFirst = firstShow
            firstShow = false
            let answer = runAlert(alert) {
                // Unless the initial dialog came late: then Send needs a click.
                if !isFirst || continuousSeconds() - droppedAt < Self.promptDropSeconds {
                    sendBtn.keyEquivalent = "\r"
                } else {
                    sendBtn.keyEquivalent = ""
                }
            }
            guard answer == .alertFirstButtonReturn else { return }
            note = noteField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            let noteLen = note.unicodeScalars.count
            if noteLen <= 3000 { break }
            let warn = NSAlert()
            warn.alertStyle = .warning
            warn.messageText = "Note is too long (\(noteLen) > 3,000 characters)"
            warn.informativeText = "Shorten the note and click Send again."
            warn.addButton(withTitle: "OK")
            _ = runAlert(warn)
        }
        if let permErr = fileDropValidationError(for: target) {
            setLocalNotice(permErr)
            let denied = NSAlert()
            denied.alertStyle = .warning
            denied.messageText = "File send canceled"
            denied.informativeText = permErr
            denied.addButton(withTitle: "OK")
            _ = runAlert(denied)
            return
        }
        var payload: [String: Any] = [
            "action": "bus_send_file",
            "session": target.session,
            "to": target.address,
            "expected_bus_root": target.busRoot ?? "",
            "paths": originalPaths,
            "approved_real": resolvedPaths,
            "approved_ids": approvedIds,
        ]
        if !note.isEmpty { payload["note"] = note }
        if target.isLocal {
            if let agent = target.agent { payload["agent"] = agent }
            if let nid = target.nativeId { payload["native_id"] = nid }
        } else if let rm = target.remoteMeta {
            payload["expected_remote"] = rm
        }
        dispatchConfirmedFileSend(payload)
    }

    /// The result line of a file send, or of a row drop that the panel refused (keptNotices).
    func setLocalNotice(_ text: String, ok: Bool = false) {
        keptNotices.append((BusNotice(text: text, ok: ok, ts: Date().timeIntervalSince1970), nil))
    }

    func postMacNotification(title: String, message: String) {
        func asLit(_ s: String) -> String {
            var out = "\""
            for scalar in s.unicodeScalars {
                if scalar.value < 0x20 || scalar.value == 0x7F {
                    out += " "
                } else if scalar.value == 0x5C {
                    out += "\\\\"
                } else if scalar.value == 0x22 {
                    out += "\\\""
                } else {
                    out.unicodeScalars.append(scalar)
                }
            }
            out += "\""
            return out
        }
        let script = "display notification \(asLit(message)) with title \(asLit(title))\n"
        guard let data = script.data(using: .utf8) else { return }
        DispatchQueue.global(qos: .utility).async {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            p.arguments = ["-"]
            let inPipe = Pipe()
            p.standardInput = inPipe
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
            let done = DispatchSemaphore(value: 0)
            p.terminationHandler = { _ in done.signal() }
            do {
                try p.run()
                DispatchQueue.global(qos: .utility).async {
                    try? inPipe.fileHandleForWriting.write(contentsOf: data)
                    try? inPipe.fileHandleForWriting.close()
                }
                if done.wait(timeout: .now() + 10.0) == .timedOut {
                    let pid = p.processIdentifier
                    if p.isRunning { p.terminate() }
                    if pid > 1 {
                        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 0.5) {
                            if p.isRunning { _ = kill(pid, SIGKILL) }
                        }
                    }
                }
            } catch {
                try? inPipe.fileHandleForWriting.close()
            }
        }
    }

    /// Execute a GUI-confirmed file send directly over a private stdin pipe to `agent_hover.bus`
    /// (never via the shared requests/ folder, which other local processes can write to).
    func dispatchConfirmedFileSend(_ payload: [String: Any]) {
        // Several sends can run at the same time: each message names its own (bus.py does it for its messages).
        let sentPaths = payload["paths"] as? [String] ?? []
        let clock = DateFormatter()
        clock.dateFormat = "HH:mm:ss"
        let first = URL(fileURLWithPath: sentPaths.first ?? "?", isDirectory: false)
            .pathComponents
            .filter { $0 != "/" }
            .suffix(2)
            .map { escapeDisplayPath($0) }
        let more = sentPaths.count > 1 ? " + \(sentPaths.count - 1) more" : ""
        let to = escapeDisplayPath(payload["to"] as? String ?? "?")
        let sendLabel = "[\(clock.string(from: Date()))] \(first.joined(separator: "/"))\(more) → \(to)"
        guard let body = try? JSONSerialization.data(withJSONObject: payload) else {
            let msg = "\(sendLabel): failed to encode the file-send request."
            setLocalNotice(msg)
            postMacNotification(title: "agent-bus file send failed", message: msg)
            layout()
            return
        }
        let py = searchPython
        let cwd = projectRoot
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let p = Process()
            p.executableURL = py
            p.arguments = ["-m", "agent_hover.bus", "--send-file-stdin"]
            p.currentDirectoryURL = cwd
            // Strip inherited agent-session env vars (in case the panel was started by an agent shell)
            // while keeping kernel parent-process verification inside agent-bus intact.
            var childEnv = ProcessInfo.processInfo.environment
            for k in ["CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID", "CODEX_SANDBOX",
                      "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS"] {
                childEnv.removeValue(forKey: k)
            }
            p.environment = childEnv
            let inPipe = Pipe()
            let outPipe = Pipe()
            p.standardInput = inPipe
            p.standardOutput = outPipe
            p.standardError = FileHandle.nullDevice
            do {
                try p.run()
            } catch {
                let msg = "\(sendLabel): could not start the agent-bus file sender: \(error.localizedDescription)"
                self?.postMacNotification(title: "agent-bus file send failed", message: msg)
                DispatchQueue.main.async {
                    self?.setLocalNotice(msg)
                    self?.layout()
                }
                return
            }
            // Bound outer helper lifetime (including stdin write and stdout read; inner Python timeout is 60 s)
            // so a wedged AGENT_BUS_DIR mount or stuck startup cannot block pipe I/O without user feedback.
            let doneSem = DispatchSemaphore(value: 0)
            var outData = Data()
            var writeErr: Error?
            DispatchQueue.global(qos: .userInitiated).async {
                let ioGroup = DispatchGroup()
                var localWriteErr: Error?
                ioGroup.enter()
                DispatchQueue.global(qos: .userInitiated).async {
                    do {
                        try inPipe.fileHandleForWriting.write(contentsOf: body)
                    } catch {
                        localWriteErr = error
                    }
                    try? inPipe.fileHandleForWriting.close()
                    ioGroup.leave()
                }
                let data = outPipe.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                ioGroup.wait()
                outData = data
                writeErr = localWriteErr
                doneSem.signal()
            }
            if doneSem.wait(timeout: .now() + 70.0) == .timedOut {
                let pid = p.processIdentifier
                if pid > 1 {
                    if kill(-pid, SIGTERM) != 0 && p.isRunning {
                        p.terminate()
                    }
                    DispatchQueue.global().asyncAfter(deadline: .now() + 1.0) {
                        if kill(-pid, 0) == 0 {
                            _ = kill(-pid, SIGKILL)
                        } else if p.isRunning {
                            _ = kill(pid, SIGKILL)
                        }
                    }
                }
                let msg = "\(sendLabel): timed out waiting for the file sender; check `bus file ls` before retrying"
                self?.postMacNotification(title: "agent-bus file send uncertain", message: msg)
                DispatchQueue.main.async {
                    self?.setLocalNotice(msg, ok: false)
                    self?.layout()
                }
                return
            }
            var noticeText = "\(sendLabel): uncertain send outcome; check `bus file ls` before retrying"
            var noticeOk = false
            var pythonNotified = false
            var noticeTitle = "agent-bus file send uncertain"
            if let obj = try? JSONSerialization.jsonObject(with: outData) as? [String: Any],
               let msg = obj["message"] as? String, !msg.isEmpty {
                let status = obj["status"] as? String ?? ""
                let okFlag = obj["ok"] as? Bool ?? false
                noticeText = msg
                noticeOk = okFlag && status != "queued_warning"
                noticeTitle = okFlag ? "agent-bus file sent or queued" : status == "error" ? "agent-bus file send failed" : noticeTitle
                pythonNotified = obj["notified"] as? Bool ?? false
            } else if let err = writeErr {
                noticeText = "\(sendLabel): file sender closed pipe early (\(err.localizedDescription)); check `bus file ls` before retrying"
            }
            if !pythonNotified {
                self?.postMacNotification(title: noticeTitle, message: noticeText)
            }
            DispatchQueue.main.async {
                self?.setLocalNotice(noticeText, ok: noticeOk)
                self?.layout()
            }
        }
    }

    func endFileDrag(restore: Bool) {
        fileDragMode = false
        draggingOverPanel = false
        dragDropAllowed = false
        dragReleaseGraceSince = nil
        clearDropHighlight()
        root.layer?.borderWidth = 0
        if (NSEvent.pressedMouseButtons & 1) == 0 {
            idleDragChangeCount = NSPasteboard(name: .drag).changeCount
        }
        lastCheckedDragChangeCount = -1
        lastCheckedDragValid = false
        var restoreSearchFocus = false
        if restore, let initState = dragInitialState {
            docked = initState.docked
            foldOpen = initState.foldOpen
            if !initState.expanded && !alwaysExpanded {
                if searchMode && !initState.searchMode { endSearch() }
                expanded = false
                order = [:]
                watchTimer?.invalidate()
                watchTimer = nil
            } else {
                expanded = initState.expanded || alwaysExpanded
                if initState.searchMode {
                    searchMode = true
                    panel.allowKey = true
                    restoreSearchFocus = true
                }
                if expanded && watchTimer == nil {
                    watchTimer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
                        self?.checkOutside()
                    }
                }
            }
        }
        dragInitialState = nil
        refresh()
        if restoreSearchFocus && searchMode {
            panel.makeKey()
            panel.makeFirstResponder(searchField)
        }
        if !expanded {
            hoverBlocked = panel.frame.contains(NSEvent.mouseLocation)
        }
        if (NSEvent.pressedMouseButtons & 1) == 0 && !dropInFlight {
            stopDragPolling()
        }
    }
}

signal(SIGPIPE, SIG_IGN)
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let controller = Controller()
app.delegate = controller
var termSources: [DispatchSourceSignal] = []
for sig in [SIGTERM, SIGINT] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler {
        controller.cleanupProcesses()
        exit(0)
    }
    src.resume()
    termSources.append(src)
}
app.run()
