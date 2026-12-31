# agent-hover

[English](README.md)

在 **iTerm2** 裡只顯示少數幾個 AI 程式代理分頁。其他代理分頁會隱藏並繼續執行，需要你時再自己回來。一個小型浮動面板讓你一眼看到所有代理。支援 macOS 上的 Claude Code、Codex 與 Antigravity CLI（`agy`）。

![上：面板列出所有代理分頁，沒在工作卻很忙的代理有紅色火焰，舊分頁收合成一行，左邊是該代理的 CPU 與記憶體。下：搜尋與 Closed 區段](docs/panel.png)

- **讓分頁列保持簡短。** 工具最多只顯示 N 個代理分頁。其他分頁會變成 iTerm2 的 **buried sessions**（隱藏工作階段），程式仍在背景執行。
- **需要時分頁會自己回來。** 代理等你回覆或完成工作時，它的分頁會回到原本的位置。但你打字時不會。
- **一眼看到所有代理。** 螢幕右上角的小膠囊顯示最近活動的代理。滑鼠移上去，就會列出所有代理分頁：工作中、等你回覆、已完成、閒置。點一下就會把該分頁和 iTerm2 帶到最前面。

> **狀態：v0.2.0。** 作者每日於 macOS 搭配 iTerm2 使用（支援本機分頁、iTerm2 內的本機與遠端 Linux／WSL／Windows **Herdr `0.9.5` TUI** 工作區，以及選用 `agent-bus` 整合）。測試環境：macOS 15.8、iTerm2 3.7.3、Herdr 0.9.5、Claude Code 2.1、Codex CLI 與 `agy`。浮動面板與分頁管理執行於 macOS 與 iTerm2。

## 功能

| 功能 | 說明 |
|---|---|
| 代理狀態 | Claude Code、Codex 與 Antigravity CLI（`agy`）的 hook 會寫入每個分頁的狀態：**工作中**、**等待中**（權限、提問、計畫）、**已完成**、**閒置** |
| N 個使用中分頁 | 背景程式會隱藏閒置或長時間工作的分頁；代理等待或完成時，再把分頁叫回來。它不會改分頁標題 |
| 浮動面板 | 滑鼠移到膠囊上，會依 iTerm2 分頁列的順序（逐一視窗）列出所有代理分頁，讓清單與你對分頁位置的記憶一致。隱藏的分頁列在它回來時的位置。遠端的列排在最後。點一列就會叫出該分頁 |
| 問題預覽 | 等待中的代理有橘色 `?`。滑鼠移到該列，會顯示問題內容：要核准的指令、選項或計畫 |
| 偷看（Peek） | 滑鼠停在其他列上，會顯示該分頁畫面的最後幾行，不必切換過去 |
| CPU 與記憶體 | 滑鼠停在列右端的代理標記上，小框會改為顯示代理、模型，以及代理和它執行的指令所用的 CPU 與記憶體。代理沒在工作卻用掉很多 CPU 時（卡住，或有指令還在跑），會出現紅色火焰標記 |
| 用量額度 | 同一個小框也以 [coralline](https://github.com/Nanako0129/coralline) 狀態列的樣式，每項一行顯示：模型、effort、context 用量（量表、百分比、輸入與輸出 token），以及 5h 與 7d 用量額度（量表、百分比、距重置時間與重置時刻）；資料超過 10 分鐘時加上「as of ...」。不會送出任何請求：Codex 每一輪結束會把額度寫進 session 檔；Claude Code 與 agy 會把額度送給狀態列指令，所以安裝時會在該指令前面加一個小包裝程式（`quota_tee.py`），它存下額度後執行原本的指令。沒有設定狀態列時，Claude 與 agy 不顯示額度（Claude：除非 coralline 狀態列有保存額度）。Claude 或 agy 有多個帳號時（例如另一個 `CLAUDE_CONFIG_DIR` 或 `HOME`）：替每個額外帳號設定 `AGENT_HOVER_ACCOUNT=<名稱>`；`HOME` 改變時也設定 `AGENT_HOVER_HOME=~/.agent-hover`。每一列就會顯示自己帳號的額度 |
| 子代理 | Claude Code、Codex 或 agy 工作階段有子代理在執行時，分頁算作**工作中**，主代理結束回合後也一樣，所以分頁不會被隱藏。該列顯示「2 subagents」。代理標記上的小框顯示執行中與已完成的數量，以及最多 3 個執行中子代理的類型、工作與執行時間。在 0.4 秒內把游標移到小框上，小框就會保持開啟。把滑鼠停在子代理那一行，會開啟第二個小框，顯示該子代理的模型、最後的工具與最後的訊息（agy：只有模型）。把滑鼠停在 ⑂ 那一行，或在代理標記上停留 1.5 秒，可看到所有執行中的子代理與最後結束的 3 個。此功能只讀取代理自己寫的檔案。Codex 則讀取它的 SubagentStart 與 SubagentStop hook 存在 `~/.agent-hover/subagents/` 的資料。agy 則讀取 agy 狀態列輸入中的 `subagents` 清單，由 `quota_tee.py` 存下；需要 agy 1.5.x 與狀態列包裝程式。只支援本機分頁 |
| 「新」圓點 | 藍色圓點標示已完成、但你還沒看過的分頁 |
| 釘選 | 游標移到某列，點列尾的圖釘圖示（或按右鍵 → **Pin**）。釘選的分頁不會被隱藏，在清單中保持原位。iTerm2 當機或更新後還原，釘選仍會保留 |
| 立即隱藏 | 游標移到某列，點眼睛斜線圖示（或按右鍵 → **Hide now**）。分頁立即隱藏，正在用的分頁也可以。狀態改變時（等待你，或結束這一輪）或你點該列時，它會回來。隱藏釘選的分頁會取消釘選。iTerm2 還原後，隱藏的分頁會再次隱藏。乾跑模式不提供 |
| 關閉閒置分頁 | 游標移到本機已完成、閒置或已結束的列，點列尾的 **×** 圖示（或按右鍵 → **Close tab…**），經確認視窗後即可關閉該分頁（按 Return 會取消）。點放大鏡旁的 **×** 圖示（或在膠囊上按右鍵 → **Close idle tabs…**），可一次勾選關閉多個本機閒置分頁；已釘選或目前焦點分頁預設不勾選，且過程中重新開始工作的分頁不會被關閉 |
| 搜尋 | 點放大鏡。可依分頁名稱、代理資料夾篩選，也可選擇搜尋對話內容。最近 7 天關閉的代理列在 **Closed** 下方；點一下會在該資料夾開新分頁，並輸入恢復對話的指令（按 Enter 才執行） |
| 重新開機後還原 | 重新開機、登出或結束 iTerm2 後，代理都會停止。背景程式會保存開著的 Claude Code、Codex 與 agy 工作階段，所以下次啟動時，膠囊會顯示 **↻ N**，清單第一行是 **Reopen N agents**。點一下會列出它們，每個都有勾選框。按 **Reopen** 會在各自的資料夾開一個分頁，並執行恢復對話的指令（含原本的選項）。同一個舊視窗的分頁會放在同一個視窗；iTerm2 在同一資料夾還原的一般 shell 分頁會優先使用（你正在用的分頁除外）。釘選與隱藏也會還原。重新開機前 60 秒內結束的工作階段也算開著。按 **Discard** 會忘掉這份清單（工作階段仍可從搜尋找到）。行尾的 **×** 只會隱藏這一行：3 天內仍可用 `./run.sh reopen` 列出這些工作階段。若已安裝 `agent-bus`，還原後會執行 `bus recover --apply`（僅不支援 daemon 探索的舊版 `agent-bus`，或開啟 `daemon.reopen_agy_bus_capture: true` 時，才會加上 `-i` 擷取喚醒權杖） |
| 邊緣細條 | 把膠囊拖到螢幕右邊緣，再往外推一點並停一下（出現藍框），然後放開，它會變成一條細條，顏色代表最緊急的狀態。滑鼠移上去就會展開面板；把它拖離邊緣即可還原 |
| 模型 | 滑鼠停在某列，會顯示代理與所用的模型（也包含自訂供應商，例如 Codex 接本機模型） |
| 安全輸入 | 自動叫回分頁前，會等你停止打字 3 秒，避免按鍵送到錯的代理 |
| 遠端主機 | 其他機器（Linux、WSL 或 Windows，經 SSH）上 tmux 窗格或 [Herdr](https://herdr.dev)（`0.9.5` TUI）工作區裡的代理，也會列在同一個面板，並帶伺服器標記。除了[信任的裝置](#信任的裝置)以外都是唯讀。見[遠端主機](#遠端主機) |
| 本機與遠端 Herdr（iTerm2 內 `0.9.5` TUI，選用） | 建議配置：在 iTerm2 開一個分頁跑本機 `herdr`，每台遠端主機各開一個分頁跑 `hd-ssh <主機>` 或 `herdr --remote <主機>`。`agent-hover` 直接透過 Herdr 的 Unix socket（`session.snapshot` 與 `events.subscribe`）讀取窗格、自動隱藏宿主終端機中重複的 `herdr` 分頁、將 `completion_seq` 對應為藍色「新」圓點，並在點擊時聚焦遠端或本機 Herdr 窗格，同時重用既有的 iTerm2 `hd-ssh`／`herdr client` 分頁（絕不對斷線重連等待中的分頁輸入指令）。可在 `config.json` 設 `"herdr": false` 關閉。（`herdr-app`／`herdr-core` `hc` 使用獨立伺服器，目前不在支援範圍。） |
| 代理團隊（`agent-bus`，選用） | 選用整合 [agent-bus](https://github.com/scsnake/agent-bus)（預設啟用；可在 `config.json` 設 `"bus": false` 或 `{"enabled": false, "herdr_metadata": false}` 關閉）。當 `~/.agent-bus/bus.db` 存在時（唯讀；沒有安裝時自動略過），同團隊的分頁會以細框群組在一起，組長在最上方、成員以樹狀線（`├─`／`└─`）連接；只要任一成員仍在活動中就不會被收進陳舊折疊列，也會同步至本機 Herdr 窗格資訊（`pane.report_metadata`），並支援遠端 tmux 與 Herdr 主機。自訂團隊名稱會在滑鼠移到該團隊時顯示；在本機列按右鍵可操作團隊（設為組長、加入團隊、重新命名、命名團隊、移動成員、切換角色、結束團隊、移除節點）；啟用[跨裝置模式](https://github.com/scsnake/agent-bus/blob/main/CROSS_DEVICE.md)時，遠端工作階段會顯示於唯讀的 **Remote** 區塊。`agent-bus` 的安裝與細節請見 [agent-bus](https://github.com/scsnake/agent-bus) |
| 設定 | `~/.agent-hover/config.json`：字型大小、面板寬度、N、閒置時間 |

## 需求

- macOS（測試於 15.8）與 **iTerm2 3.7 以上**，並開啟 Python API（**Settings → General → Magic → Enable Python API**）。
- [uv](https://docs.astral.sh/uv/)（Python 套件管理工具）。
- Xcode Command Line Tools（`xcode-select --install`）。面板是一個 Swift 檔，第一次執行 `./run.sh panel` 時會在你的 Mac 上編譯。所以不需要下載未簽署的 App。
- Claude Code 和／或 Codex CLI。

`./run.sh doctor` 會檢查以上所有項目，並為每個問題提供修正方法。

## 安裝

1. 取得程式碼：
   ```sh
   git clone https://github.com/scsnake/agent-hover.git
   cd agent-hover
   ```
2. 先看安裝會改什麼。這一步不會寫入任何檔案：
   ```sh
   ./install.sh
   ```
3. 加入 hook 與狀態列包裝程式。它會先備份 `~/.claude/settings.json`、`~/.codex/config.toml`，以及（有安裝 agy 時）`~/.gemini/config/hooks.json` 與 `~/.gemini/antigravity-cli/settings.json`：
   ```sh
   ./install.sh --apply
   ```
4. 只有 Codex 需要：啟動 `codex`，輸入 `/hooks`，信任新的 hook。Codex 會略過未信任的 hook。更新後若新增了 Codex hook（例如 SubagentStart 與 SubagentStop），請再執行一次步驟 3，並信任新的 hook。
5. 先用 **dry run**（試跑）啟動背景程式。它只記錄會做什麼：
   ```sh
   ./run.sh start
   ./run.sh log
   ```
6. 確認決定合理後，正式啟動背景程式與面板：
   ```sh
   ./run.sh stop
   ./run.sh            # 等同 ./run.sh up
   ```
7. 選用：登入時、以及每次 iTerm2 執行時自動啟動：
   ```sh
   ./run.sh autostart on
   ```
   macOS 可能會詢問一次是否允許它控制 iTerm2，請允許。`./run.sh autostart off` 可移除。

請在一般的 shell 分頁啟動背景程式，不要在代理的工作階段裡啟動。

## 使用

| 動作 | 結果 |
|---|---|
| 滑鼠移到膠囊上 | 展開清單 |
| 滑鼠移開 | 0.4 秒後收起清單 |
| 點某列，或點膠囊 | 該分頁回來（若被隱藏）並被選取，iTerm2 移到最前面 |
| 滑鼠停在等待中的列 | 清單旁的小框顯示代理的問題 |
| 滑鼠停在其他列 | 0.35 秒後，小框顯示該分頁畫面的最後幾行（偷看） |
| 游標移到某列 | 圖釘圖示：**Pin** / **Unpin**。眼睛斜線圖示：**Hide now**（本機、顯示中的分頁） |
| 在某列按右鍵 | **Pin** / **Unpin**（釘選／取消釘選）、**Hide now**（立即隱藏） |
| 點放大鏡 | 搜尋模式：輸入文字即篩選。勾選 **chat** 可搜尋對話內容。**Enter** 叫出第一個分頁；**Esc** 結束搜尋 |
| 把本機的列，或[信任的裝置](#信任的裝置)的列，拖到另一列（`agent-bus`） | 該工作階段會以成員身分加入另一列的團隊。對方若還沒有團隊，會先成為組長。放開前，游標旁的標籤會顯示結果。在目標以外的地方放開即取消。被拖曳的工作階段若本身是組長，會先跳出確認視窗，因為它原本的團隊會解散 |
| 拖曳膠囊 | 移動面板。放到螢幕右邊緣就會變成邊緣細條 |

面板只顯示在第一個桌面空間（Space）。在其他空間與全螢幕 App 上會隱藏。

終端機裡也能用同樣的搜尋：`./run.sh search [--chat] [--closed] 關鍵字`。

## 規則：分頁何時隱藏、何時回來

背景程式每秒檢查一次。

- **回來：** 代理在**等你**，或已**完成**但你還沒看過（完成後的 20 分鐘內）。代理結束時也會回來。
- **隱藏：** **已完成**（看過）或**閒置**的分頁，在 20 分鐘後。**工作中**的分頁只會因下方的 N 上限而隱藏（設定 `daemon.working_park_s` 可讓它在你離開該秒數後也隱藏）。Mac 睡眠（闔上螢幕）的時間不算閒置時間，這裡和收合舊分頁（`panel.fold_idle_h`、`panel.fold_waiting_h`）都一樣。清單中的「ago」時間仍是實際經過的時間。
- **分頁太多：** 顯示的代理分頁超過 N（5）個時，最久沒有活動的分頁先隱藏，不論狀態。活動時間取「你離開分頁」和「狀態改變」中較晚的一個。所以你在兩個分頁間切換時，隱藏的是較舊的分頁，不是這兩個之一。最近 5 分鐘內有活動的分頁不會因這個上限而隱藏：你同時使用超過 N 個分頁時，它們都會保留，只隱藏較舊的分頁。已完成但你還沒看過的分頁，會保留位置 20 分鐘。之後它也可能被隱藏，且不會自己回來，清單仍會標示它是新的。沒有代理的分頁不計入。
- **永不隱藏：** 你正在用的分頁、每個視窗目前選取的分頁、等待中的分頁、釘選的分頁、視窗的最後一個分頁、有分割窗格的分頁。**Hide now** 可略過前兩項。
- **打字時不打擾：** 自動叫回分頁前，會等到 3 秒內沒有按鍵。之後，你打字的視窗會拿回鍵盤焦點。

安裝前就啟動的代理分頁，會在 5 秒內依程式名稱（`claude`、`codex`）被找到，隱藏（buried）的分頁也一樣。還原時，若工作階段原本的分頁（登出後 iTerm2 會保留分頁 ID）是一般 shell，就會回到那個分頁。

其他分頁（shell、SSH、其他程式）完全不會被動到。

## 設定

把 `config.example.json` 複製到 `~/.agent-hover/config.json`，再修改需要的項目：

```json
{
  "terminal": "iterm2",
  "herdr":  {"enabled": true},
  "bus":    {"enabled": true, "herdr_metadata": true},
  "panel":  {"font_size": 12, "list_width": 440, "hover_ms": 120,
             "hotkey": "ctrl+opt+space", "fold_idle_h": 12, "fold_waiting_h": 24, "closed_days": 7,
             "dock_px": 4, "dock_delay_ms": 500, "magnet_px": 24},
  "daemon": {"n_active": 5, "cap_grace_min": 5, "idle_min": 20, "working_park_s": 0,
             "cpu_hot_pct": 50, "cpu_hot_min": 2, "notify_limit_reset": true, "reopen": true},
  "agents": {"extra": []},
  "remote": {"terminal": "auto", "trusted": false, "hosts": []},
  "update_check": false
}
```

- `panel` 的變更 1 秒內生效。`daemon` 的變更要執行 `./run.sh stop` 與 `./run.sh start --apply` 後才生效。
- 命令列參數會覆蓋設定檔，例如 `./run.sh start --apply --n 8`。
- `panel.hover_ms`：游標要在膠囊或邊條上停留這麼久（毫秒）清單才展開，只是經過的游標不會打開它。預設 120。`0` 表示立刻展開。
- `panel.hotkey`：在任何 App 中按下，以搜尋模式打開清單，在其他桌面空間也可以。再按一次關閉。修飾鍵：`ctrl`、`opt`、`cmd`、`shift`；按鍵：字母、數字、`space`、`return`、`tab`、`f1`–`f12` 與部分標點。`"off"` 表示關閉。如果沒有反應，很可能有其他 App 用了同一組按鍵（例如 Alfred 或 Raycast 的 `opt+space`）。
- `panel.fold_idle_h`：已完成或閒置超過這麼多小時的分頁，會收合成清單最後的一行。游標停在這一行上，或點它，就會展開。游標停留展開後 0.5 秒內的點擊會被忽略，所以停留後再點擊不會立刻又收合。收合的分頁不計入膠囊上的數字。釘選的分頁、新的（還沒看過的）分頁與搜尋結果不會收合。`0` 表示關閉。
- `panel.fold_waiting_h`：問題超過這麼多小時沒有回覆（被遺忘的對話），也會收合，且不再決定邊緣細條的顏色，也不計入膠囊上的數字。預設 24。`0` 表示等待中的分頁永遠不收合。
- 關閉收合的分頁：游標停在收合的那一行，點它尾端的關閉圖示（或按右鍵 → **Close all stale tabs…**）。會先跳出對話框列出這些分頁；按 Return 會取消。這些分頁裡的代理會停止。Claude Code 與 Codex 的工作階段之後可從搜尋恢復。隱藏的分頁會直接關閉，不會先顯示出來。清單顯示後才又開始工作的分頁不會被關閉。遠端列不會被關閉。
- `panel.closed_days`：搜尋時也列出最近 N 天關閉的代理（只算真正的對話，不含 `claude -p` 或 `codex exec`）。點一下：新分頁會執行 `cd <資料夾>`，並輸入 `claude --resume <id>`（或 `codex resume <id>`），但不按 Enter。指令會沿用該對話啟動時的選項（例如 `--model`、`--effort`、`--permission-mode`、`--dangerously-skip-permissions`，Codex 的 `-m`、`-s`、`-c`），並去掉提示詞、`--continue`/`--resume`、對話 ID、`--name` 與 `--worktree`。若你在對話中換過模型（`/model`），`--model`（Codex 為 `-m`）的值會改用對話紀錄中最後使用的模型。Codex 的 `-c model_reasoning_effort=...` 也會改用最後一輪的 effort。重新啟動後的還原使用同一個指令，但會直接執行。背景程式把每個啟動指令存在 `~/.agent-hover/commands.json`（保留 60 天）。背景程式沒看過就結束的對話，使用不帶選項的指令。`0` 表示關閉。
- `panel.dock_px`、`panel.dock_delay_ms`：螢幕邊緣有多「黏」。拖曳中的面板要推過右邊緣至少 `dock_px`，並停留 `dock_delay_ms`（此時出現藍框），放開才會變成邊緣細條。稍微拉回就會變回面板。
- `panel.magnet_px`：拖曳中的面板離螢幕邊緣在這個距離以內時，會貼齊邊緣（從邊緣細條拉出來後也一樣）。拖曳時按住 ⌥（Option）就不吸附。`0` 表示關閉。
- `daemon.cap_grace_min`：最近 N 分鐘內有活動的分頁，不會因 `n_active` 上限而隱藏。所以你同時使用的分頁可以超過 `n_active` 個。預設 `5`。`0` 讓 `n_active` 成為硬上限。
- `daemon.working_park_s`：你離開工作中的分頁這麼多秒後就隱藏它。預設 `0`：只有在可見的代理分頁超過 `n_active` 時，工作中的分頁才會隱藏。
- `daemon.cpu_hot_pct`、`daemon.cpu_hot_min`：代理沒在工作，但 CPU 用量至少這個百分比、持續這麼多分鐘時，顯示紅色火焰。`cpu_hot_pct: 0` 表示關閉。
- `daemon.notify_limit_reset`：Codex 分頁因用量上限而等待時，把滑鼠停在它的代理標記上，即可看到重置時間。到了重置時間，macOS 會跳出通知，告訴你代理可以繼續（Codex 不會自己繼續）；之後你第一次展開清單時，該代理標記會閃爍 30 秒，或直到你在面板上點一下。`false` 表示不通知。第一次通知時，系統可能會要求你允許 Script Editor 的通知。
- `daemon.reopen`：`false` 表示重新啟動後不提供還原。背景程式仍會把開著的工作階段存在 `~/.agent-hover/sessions.json`（還原清單在 `reopen.json`，保留 3 天）。
- `update_check`：設為 `true` 時每天檢查一次新版本。有新版時膠囊會顯示 **↑ update**，`./run.sh doctor` 也會提示。執行 `./run.sh update` 即可更新。預設關閉。
- `~/.agent-hover/log/` 裡的紀錄檔超過 5 MB 會改名為 `<名稱>.1`，只保留一個舊檔。
- `agents.extra`：要額外辨識的程式名稱（例如 `qwen`）。這類代理也需要設定 hook，以 Claude 格式的事件呼叫 `agent_hover/hook.py <名稱>`。
- `herdr`：`{"enabled": true}`（設為 `false` 可停用本機 Herdr socket 探索）。
- `bus`：`{"enabled": true, "herdr_metadata": true}`（設為 `false` 可停用所有 `agent-bus` 整合；設 `herdr_metadata: false` 則保留面板團隊分組而不寫入本機 Herdr 窗格資訊）。
- 代理標記：`~/.agent-hover/agents.json`，例如 `{"codex": {"mark": "◇", "color": "#10A37F"}}`。
- `remote.hosts`：見[遠端主機](#遠端主機)。預設為空：不會連線。

## 遠端主機

在另一台機器（例如 GPU 伺服器）的 tmux 裡執行的代理，可以和本機分頁列在同一個面板。那台機器上不安裝任何東西：沒有檔案、沒有 hook、沒有背景程式，也不改設定。

**設定步驟：**

1. 確認 `ssh <主機>` 用金鑰即可登入，不會詢問密碼。
2. 在 `~/.agent-hover/config.json` 加入主機：

   ```json
   "remote": {"hosts": [
     {"name": "gpu-box", "connect": ["ssh", "gpu-box"]}
   ]}
   ```

3. 測試：`./run.sh remote check gpu-box`，會列出找到的代理窗格。
4. 重新啟動背景程式：`./run.sh stop && ./run.sh start --apply`。

**主機設定：**

| 鍵 | 意義 |
|---|---|
| `name` | 必填。面板上顯示的名稱 |
| `type` | `"tmux"`（預設）或 `"herdr"`。`"herdr"` 主機透過 `herdr --machine <名稱> api snapshot` 讀取窗格、以 `pane read` 預覽畫面，並在點擊時聚焦及執行 `herdr --remote <目標>`（支援 Linux、WSL 與 Windows，無須安裝 tmux） |
| `machine` | `"type": "herdr"` 選用（預設同 `name`）：已儲存的 `herdr machine` 名稱或 ID |
| `connect` | `"tmux"` 與 Windows 主機必填（`"type": "herdr"` 選用）。在主機上執行 shell 指令的命令：要執行的指令會加在最後一個參數。任何連線方式都可以：`["ssh", "-p", "2222", "me@10.0.0.5"]`、`["ssh", "-J", "jump", "gpu-box"]` |
| `attach` | 點一下某列時，輸入到新本機分頁的指令。會填入 `{pane}`、`{session}`、`{window}`、`{host}`。ssh 的 `connect` 預設為：`ssh -t gpu-box 'tmux attach -t {pane} \; select-window -t {pane} \; select-pane -t {pane}'` |
| `interval_s` | 每次掃描間隔秒數。預設 5 |
| `share_connection` | `false`：不共用 ssh 連線（見下文）。預設 `true` |
| `enabled` | `false`：略過這台主機 |
| `os`、`wsl` | 只用於 Windows 電腦：見 [Windows 電腦](#windows-電腦) |

**在主機上執行什麼：** 每 `interval_s` 秒，背景程式透過 `connect` 執行一段唯讀的 shell 腳本。`./run.sh remote script` 會印出它。它只讀取：

- 主機與 tmux 伺服器識別資訊：`hostname`、登入使用者名稱（`id -un`）、`WSL_DISTRO_NAME`（若有）、`/etc/machine-id` 的 SHA-256（或 `cksum`）雜湊值，以及 tmux socket 路徑。
- `tmux list-panes`：窗格、所在視窗與標題。
- `ps`：哪些窗格在執行 `claude`、`codex` 或 `agy`，以及 CPU 與記憶體。每行指令只送出前兩個字。
- `~/.claude/sessions/*.json`：Claude Code 為每個執行中 session 寫的狀態檔（busy、idle 或 waiting；資料夾；tmux 窗格）。
- 每個執行中 Codex session 檔（`~/.codex/sessions`）的最後 64 KB，以及每分鐘一次各代理對話紀錄中的模型名稱。
- `tmux capture-pane -p`：每個 Codex 與 agy 窗格最後 30 行非空白的畫面。Codex 等待核准時不寫任何檔案。窗格標題為「Action Required」，或底部幾行出現核准、提問、信任或更新提示時，該列顯示 **waiting**，並以該提示為問題。
- agy 列的狀態完全來自畫面：權限、提問或信任對話框為 **waiting**；「esc to cancel」頁尾或轉圈符號為 **working**；其他為 **idle**。agy 的終端機標題固定為「agi」，所以該列顯示 agy 的對話標題（取自它的摘要資料庫），沒有標題時顯示第一個提示的第一行。提示文字取自 [herdr](https://github.com/herdrdev/herdr) 的 Codex 與 Antigravity 偵測規則（Apache-2.0）。

懸停預覽執行 `tmux capture-pane -p`。只有點擊會改變東西。若已有本機分頁連到該 tmux session，就在那裡選取該列的 tmux 視窗與窗格（`tmux select-window`、`select-pane`）；否則開一個執行 `attach` 的本機分頁。你自己連上的分頁，依 ssh 連線找出：背景程式執行 `tmux list-clients`，讀取每個 client 的 `SSH_CONNECTION`（Linux 主機），再與本機 ssh 的連接埠（`lsof`）比對。經由 ControlMaster 的 ssh 分頁，使用 master 的連線。多個分頁共用同一條連線時，選 ssh 啟動時間與遠端 ssh session 相同的那個分頁。背景程式的紀錄（`./run.sh log`）會記下啟動時的腳本，以及每次 peek 與 select 指令。

**共用一條連線：** 對 ssh 的 `connect`，背景程式會加上 `BatchMode=yes`（不詢問密碼）、`ConnectTimeout=5`、`Compression=yes` 與共用連線（`ControlMaster=auto`、`ControlPersist=120`，控制 socket 放在 `~/.agent-hover/`）。只有你的指令沒設定該選項時才會加。第一次掃描登入一次；之後的掃描都重用這條連線（約 0.1 秒，而不是 1–2 秒）。這是 OpenSSH 用戶端的功能，伺服器不需要任何改動。Windows 的 OpenSSH 不支援：請設 `"share_connection": false`。

**和本機分頁（hook）相比的限制：**

- 狀態變化最多晚 `interval_s` 秒才顯示。
- Claude：busy、idle、waiting 來自 Claude 的狀態檔。Claude 不會寫「完成」：背景程式看到代理從工作中變成閒置時，會顯示為**完成**，直到你看過它。比一次掃描還短的回合可能漏掉。因用量上限或登入問題而停止時，會顯示為閒置，列上也沒有問題文字（預覽會顯示畫面）。
- Codex：工作中、完成、錯誤、中斷與用量上限（含重設時間）來自 session 檔的結尾。Codex 等待核准時可能顯示為工作中（未驗證）。
- 只顯示 tmux 窗格裡的代理（Windows 電腦也會顯示 tmux 外的 Claude）。Codex 的 session 檔透過 `/proc`（Linux）或 `lsof` 找到。
- 遠端列不會被隱藏或移動：本機沒有可以隱藏的分頁。

### Herdr 遠端主機（`"type": "herdr"`）

遠端機器（Linux、WSL 或 Windows）安裝 [Herdr](https://herdr.dev)（`0.9.5` TUI）後，加入 `"type": "herdr"` 即可由 `agent-hover` 直接輪詢 `herdr --machine <名稱> api snapshot`，Windows 上也不再需要 tmux 或 WSL／PowerShell 橋接：

```json
"remote": {
  "terminal": "iterm2",
  "trusted": "tailscale",
  "hosts": [
    {"name": "gpu-box", "type": "herdr", "machine": "gpu-box", "device": "gpu-box"},
    {"name": "office-win", "type": "herdr", "machine": "office-win", "os": "windows", "device": "office-win"}
  ]
}
```

- **iTerm2 工作流（每台主機一個分頁）：** 在 iTerm2 保持一個本機 `herdr` 分頁，以及每台遠端主機各一個執行 `hd-ssh <主機>`（自動重連的 `herdr --remote <主機>` 包裝腳本）或 `herdr --remote <主機>` 的分頁。
- **點擊聚焦：** 點擊遠端 Herdr 列時，背景程式會執行 `herdr --machine <名稱> pane focus` 並喚起該主機既有的 iTerm2 分頁（優先順序：已連線的 `herdr client` 分頁 > 包裝腳本分頁 > 斷線重連等待中的分頁；完全找不到時才開新分頁）。
- **不依賴 tmux：** Herdr 在每台主機上各自執行獨立伺服器，因此新機器（Linux、WSL 或 Windows）只需安裝 Herdr 即可同時具備多工器與 `agent-hover` 監控能力。

### 信任的裝置

面板預設只讀取遠端主機。在信任的裝置上，它的列還有這些動作：

- **團隊（`agent-bus`）：** 拖曳該列，或按右鍵：加入、移動、設為組長、重新命名、命名或結束團隊、離開。可用於這台 Mac 與該裝置之間，也可用於兩台信任的裝置之間。
- **Close on 主機…：** 關閉閒置工作階段的 tmux 窗格，裡面的代理會停止。會先跳出對話框確認。

可以為單一主機設定 `"trusted"`，或寫在 `"remote"` 裡套用到所有主機。主機自己的值優先。

| `"trusted"` | 何時信任該主機 |
|---|---|
| `false`（預設） | 永不 |
| `true` | 一律信任 |
| `"tailscale"` | 它的 ssh 位址目前是你自己 tailnet 的裝置時。經過跳板主機或 proxy 指令的不算，其他 tailnet 分享給你的裝置也不算 |

```json
"remote": {
  "trusted": "tailscale",
  "hosts": [
    {"name": "gpu-box", "connect": ["ssh", "gpu-box"]},
    {"name": "lab", "connect": ["ssh", "lab"], "trusted": false}
  ]
}
```

`./run.sh remote check gpu-box` 會顯示該主機是否受信任。修改後請重新啟動背景程式。

- **警告：** 在這台 Mac 上以你的身分執行的任何程式（包括代理）都能寫入面板請求。在信任的裝置上，這種請求可以更改團隊、關閉閒置的工作階段，但不能執行其他指令。
- 不在 `remote.hosts` 裡的 tailnet 裝置永遠不受信任，也不會連線。
- 信任是單向的：這台 Mac 可以操作該主機，該主機不會因此取得這台 Mac 的存取權。
- 每次變更之前（包括拖放的各個步驟之間），背景程式會重新檢查信任。它也會重新讀取主機，若該窗格現在執行的是另一個工作階段，就會拒絕。
- 最後一次檢查在主機上執行，與變更在同一個腳本裡：bus 名稱必須仍是面板顯示的工作階段，窗格也必須仍屬於該代理。若組長在另一台裝置上，會在加入前到那台裝置上檢查，前提是它是這台 Mac 或信任的主機。組長若在不受信任的主機上，agent-bus 只會檢查該名稱是不是運作中的組長。
- `"tailscale"` 檢查的是 ssh 設定裡的名稱，不是 ssh 實際連到的位址。錯誤的 `/etc/hosts` 或 DNS 項目可能把該名稱指向另一台機器。這時只有 ssh 主機金鑰檢查能擋下連線，所以不要對這些主機關閉 `StrictHostKeyChecking`。
- 同一台主機上的團隊不需要跨裝置模式，這台 Mac 也不必安裝 agent-bus。兩台信任的主機之間的團隊，這台 Mac 同樣不必安裝。跨裝置的團隊需要兩邊都開啟 agent-bus 的跨裝置模式（`bus remote init`），而且裝置名稱不同。新組長最多可能要 90 秒才會同步到另一台裝置，通知列會顯示等待中。
- 關閉時不會檢查主機上的子代理或背景工作。無法讀取 Codex 或 agy 的畫面，或主機無法判斷該程序開啟的是哪個對話時，會拒絕關閉。
- 主機上的 agy 工作階段必須先自己執行一次 `/bus`，面板才能把它加入團隊。
- Windows 電腦（包括它的 WSL）目前還不能設為信任的裝置。

### Windows 電腦

Windows 電腦上的 Claude Code 工作階段也能顯示，不論是否在 WSL 的 tmux 裡。電腦上不安裝任何東西。Codex 與 agy 只有在 WSL 本身的 tmux 裡執行時才會顯示。

1. 確認 `ssh <電腦>` 用金鑰即可登入（Windows OpenSSH 伺服器）。
2. 加入這台電腦，並設定 `"os": "windows"`。沒有在 WSL 使用 tmux 時，省略 `wsl`：

   ```json
   {"name": "office", "os": "windows", "connect": ["ssh", "office"], "wsl": "Ubuntu-24.04"}
   ```

3. 測試：`./run.sh remote check office`，然後重新啟動背景程式。

背景程式每隔 `interval_s` 秒（這裡預設 10）在電腦上執行一段唯讀的 PowerShell 腳本，可用 `./run.sh remote script office` 印出。它讀取 Claude 的狀態檔與程序清單，只傳回 Claude 的資料。WSL 系統已在執行時，才會接著在裡面執行 Linux 主機用的腳本。若你也將這個 WSL 系統另外加為獨立的 Linux 主機項目（例如透過獨立的 SSH 連接埠），可在 Windows 項目設定 `"wsl_agents": false`，讓它只讀取 WSL 的 tmux 窗格來對應 Windows 工作階段，避免重複列出 WSL 內部的代理程式與 `agent-bus` 節點。掃描絕不會啟動 WSL，因為透過 ssh 啟動的 WSL，其中的 Windows 程式沒有桌面。

**預覽與點擊需要 tmux。** WSL 看不到 tmux 窗格裡是哪個 Windows 程式，所以要由窗格裡的 shell 標明。`win-pwsh` 腳本、tmux 按鍵設定與讓 WSL 持續執行的設定，見英文版 [A Windows PC](README.md#a-windows-pc)。

## 指令

| 指令 | 作用 |
|---|---|
| `./run.sh` 或 `./run.sh up` | 啟動背景程式（`--apply`）與面板 |
| `./run.sh down` | 停止面板與背景程式（會先叫回它隱藏的分頁）。也會暫停自動啟動，直到下次 `up` |
| `./run.sh doctor` | 檢查設定，並為每個問題提供修正方法 |
| `./run.sh update` | 取得新版本（`git pull --ff-only`、`uv sync`），並重新啟動正在執行的背景程式與面板 |
| `./run.sh autostart on` / `off` / `status` | 登入時與 iTerm2 執行時自動啟動（LaunchAgent）；`off` 會移除 |
| `./run.sh start [--apply]` | 只啟動背景程式。沒有 `--apply` 時是試跑 |
| `./run.sh stop` | 只停止背景程式。停止前會叫回它隱藏的所有分頁 |
| `./run.sh status` | 模式、隱藏數量、最後幾行記錄 |
| `./run.sh restore` | 叫回它隱藏的所有分頁（當機後也可用） |
| `./run.sh log` | 持續顯示決策記錄 |
| `./run.sh panel` / `panel-stop` | 啟動／停止面板 |
| `./run.sh search [--chat] [--closed] 關鍵字` | 依名稱、資料夾、對話內容找代理分頁；`--closed` 會加上最近關閉的代理與恢復指令 |
| `./run.sh reopen [--all\|--discard]` | 重新啟動前開著的代理：列出、全部還原或忘掉 |
| `./run.sh remote script` / `remote check 名稱` | 印出遠端主機用的唯讀腳本／在主機上掃描一次、列出代理窗格並顯示是否受信任 |

## 會改什麼，以及如何復原

- **Hook：** 在 `~/.claude/settings.json` 加入有標記的項目，在 `~/.codex/config.toml` 加入有標記的區塊，在 `~/.gemini/config/hooks.json` 加入 `agent-hover` 項目（有安裝 agy 且檔案不存在時會建立；還原時會再刪除）。這些檔案的其他內容不會變。安裝前會先備份到 `~/.agent-hover/backup/<時間>/`。
- **agy：** Antigravity 的 agy CLI、Antigravity IDE 與 app 都讀 `~/.gemini/config/hooks.json`。在 IDE 與 app 裡，hook 找不到 iTerm2 分頁，因此不做任何事。它對 PreToolUse 一律回答 `allow`，所以仍由 agy 自己的權限規則決定。
- **資料：** `~/.agent-hover/` 存放狀態檔、記錄、釘選與備份。只有你的使用者帳號能讀取。
- **自動啟動（只有你開啟時）：** `~/Library/LaunchAgents/local.agent-hover.plist`。
- **iTerm2：** 它會隱藏與叫回代理分頁，並把叫回的分頁移回原位。iTerm2 內建的 Claude Code 整合不會被更動。

復原方式：

```sh
./uninstall.sh                        # 試跑：顯示會移除什麼
./uninstall.sh --apply                # 移除自動啟動、停止、叫回所有分頁、只移除本工具的 hook
./uninstall.sh --restore-backup       # 試跑：還原安裝前的原始檔案
./uninstall.sh --restore-backup --apply
```

**注意：** 搭配 `--restore-backup` 使用 `--force` 前請先讀這段。如果檔案在安裝後有變動，還原會拒絕執行，以保護之後的修改。`--force` 會強制還原，那些修改會遺失。

## 隱私

所有資料都留在你的 Mac 上，不會連網；例外只有：

- 你開啟的更新檢查（`"update_check": true`）：每天一次用 `git ls-remote` 向 GitHub 查詢最新的 commit ID。它只顯示標記，不會下載或安裝。
- 你加入的遠端主機（`"remote"`）：透過你自己的 `connect` 指令做唯讀掃描（見[遠端主機](#遠端主機)）。結果只留在記憶體與 `~/.agent-hover/panel.json`。在[信任的裝置](#信任的裝置)上，還有你啟動的團隊與關閉動作。

- hook 會儲存每個代理的狀態、資料夾，以及待回覆問題的文字。
- 對話搜尋與小框中的模型名稱會讀取代理自己的對話紀錄檔（`~/.claude/projects`、`~/.codex/sessions`），只在你搜尋時，或針對目前開著的分頁讀取。
- 對話搜尋會在 `~/.agent-hover/chatcache/` 保存一份訊息文字的副本（不含工具輸出），所以一次搜尋遠少於 0.1 秒。對話紀錄檔被刪除後，下次對話搜尋時會一併移除它的副本。這個資料夾可以隨時刪除，下次搜尋會重新建立。
- 對還沒有 hook 事件的代理分頁，背景程式會讀取 Claude Code 自己的程序檔（`~/.claude/sessions/<pid>.json`），取得對話 ID、資料夾與狀態。它也會讀取程序清單（`ps`）來計算 CPU 與記憶體。
- Claude Code 分頁的等待只對應一個工具呼叫。`PermissionRequest` 開始等待。只有該呼叫的 `PreToolUse` 或 `PostToolUse`，或 `UserPromptSubmit`、`Stop`、`Interrupt`、`SessionEnd` 才會結束等待。平行呼叫或子代理的工具事件不會結束等待（在 `events.jsonl` 記為 `kept_waiting`）。
- 安全網：背景程式每 2 秒比對每個工作中或等待中的 Claude 分頁與 Claude 自己的程序檔。提示或對話框顯示時，Claude 在其中寫入 `waiting`；關閉時寫入 `busy`、`shell`（指令執行中）或 `idle`。若該狀態已維持 1.5 秒且與分頁狀態不同，就以它為準（記為 `claude_status`）。這能結束沒有 hook 事件的等待（Esc、未附文字的拒絕、核准後執行很久的指令），也能找到 hook 漏掉的提示。
- 沒有 iTerm2 分頁的 Claude Code 事件（其他終端機、ssh、背景工作）不會改變任何狀態，但會在 `events.jsonl` 記為 `unrouted`，附上對話 ID 與資料夾。`claude -p` 的執行不記錄。
- Claude Code 會透過 hook 回報自己的用量上限：一輪因用量上限或帳號問題停止（`StopFailure`），或上限在 Mac 睡眠時重置（`quota_auto_resume_stale`），都會顯示為**等待中**，並附上 Claude 的訊息。
- 對工作中的 Codex 分頁，背景程式每 5 秒讀取其對話紀錄檔（`~/.codex/sessions`）的結尾。Codex 在一輪因錯誤結束時不會送出 hook，所以要靠這個方法，把用量上限的停止顯示為**等待中**（Codex 接著會詢問是否改用較小的模型）。還沒有 hook 事件的 Codex 分頁，會透過其程序開啟的檔案（`lsof`）對應到它的對話紀錄檔。
- 較新的 Codex 版本在 `codex app-server` 背景程式中執行 hook，而不是在分頁裡的 `codex` 底下。該背景程式保留啟動它的那個分頁的環境，所以 `$ITERM_SESSION_ID` 指向錯誤的分頁。hook 會看出其父程序是 `codex app-server`，改用對話 ID 找分頁（紀錄中有該 ID 的已開啟 Codex 分頁），否則依資料夾找：同一資料夾的已開啟 Codex 分頁，優先選還沒有對話的分頁。同一資料夾有兩個新的 Codex 分頁時，略過該事件（不猜測），並在 `events.jsonl` 記為 `unrouted`。
- app-server 重新啟動時（例如 Codex 更新後）會結束其對話，但分頁裡的 `codex` 仍繼續執行。所以來自 app-server 的 `SessionEnd` 不會結束分頁：分頁保留其狀態與對話。分頁裡不再有代理程式時，背景程式才將其標為已結束。
- 偷看功能透過 iTerm2 讀取滑鼠所指分頁的畫面，並把最後幾行存在 `~/.agent-hover/peek.json`。
- 背景程式每 10 秒與停止時，把每個代理分頁的最後使用時間與目前狀態的開始時間存在 `~/.agent-hover/activity.json`。10 分鐘內重新啟動時會讀取它，分頁保有真實的最後活動時間：多出的分頁會立即隱藏，不必等 5 或 20 分鐘。停止較久後，仍以啟動時間當作最後活動時間，與以前相同。
- 登出後（包括 WindowServer 當掉造成的登出），背景程式與面板可能留在新登入工作階段之外，無法連到 iTerm2。背景程式每 5 秒檢查自己的 loginwindow：該登入工作階段結束時，它會自行停止（記錄為 `login_session_ended`）。開啟自動啟動時，監督程式也會結束早於目前 loginwindow 啟動的背景程式或面板，再啟動新的。
- 為了子代理小框，背景程式會讀取每個子代理記錄檔的結尾，並在分頁開啟期間把它最後的工具呼叫與最後的訊息存在 `~/.agent-hover/panel.json`。

## 運作方式

```
Claude Code / Codex hooks ──► ~/.agent-hover/state/<分頁>.json
                                        │
                     背景程式（iTerm2 Python API，每秒一次）
                       │ 規則：隱藏／叫回             │ 寫入 panel.json
                       ▼                             ▼
                 iTerm2 分頁                  浮動面板（Swift）
                                             點擊 ──► requests/ ──► 背景程式
```

| 檔案 | 用途 |
|---|---|
| `agent_hover/hook.py` | hook 本體。只用標準函式庫，一律以 0 結束，不輸出任何內容 |
| `agent_hover/states.py` | hook 事件 → 狀態；狀態檔；問題文字 |
| `agent_hover/rules.py` | 何時隱藏與叫回（純邏輯） |
| `agent_hover/marks.py` | 釘選與隱藏，依分頁與代理工作階段 ID 保存（`pins.json`、`hidden.json`） |
| `agent_hover/reopen.py` | 保存開著的工作階段，供重新啟動後還原（`sessions.json`、`reopen.json`） |
| `agent_hover/sleeps.py` | Mac 睡眠（闔上螢幕）的時間，不計入閒置時間（`sleeps.json`） |
| `agent_hover/daemon.py` | iTerm2 背景程式 |
| `agent_hover/backends/` | 終端機介面（`base.py`）、iTerm2（`iterm2_backend.py`）、本機與遠端 Herdr `0.9.5`（`herdr_backend.py`、`herdr_cli.py`、`herdr_remote.py`）以及 WezTerm（`wezterm_backend.py`）的實作 |
| `agent_hover/bus.py` | 選用的 `agent-bus` 讀取、團隊分組與右鍵操作（未安裝 `agent-bus` 時自動略過） |
| `agent_hover/search.py` | 依名稱、資料夾、對話搜尋；從對話紀錄讀出模型 |
| `agent_hover/config_edit.py` | 安裝、移除、還原 hook 項目 |
| `panel/AgentHoverPanel.swift` | 浮動面板 |

測試：`uv run pytest`。端對端測試 `tests/e2e_sandbox.py` 會開一個測試視窗與假的代理分頁。**請先停止背景程式**（`./run.sh stop`）。

## 限制

- 只支援 macOS 與 iTerm2。只有 iTerm2 能隱藏分頁並讓它繼續執行。
- 當掉的子代理不會回報結束：最後一次寫入後，分頁最多可能顯示工作中 15 分鐘。15 分鐘沒有寫入的子代理不算執行中。
- 遠端列不顯示子代理。子代理結束時 agy 不一定更新狀態列，所以 15 秒後，「執行中」的 agy 子代理只在 agy 摘要資料庫列出執行中子代理時才算執行中。agy 子代理的開始與結束時間是背景程式第一次看到的時間。Codex 子代理來自它的 SubagentStart 與 SubagentStop hook，所以只顯示衍生的子代理，不顯示內部子代理（例如審查執行緒）。加入這兩個 hook 之前啟動的子代理不會顯示。
- 預設只支援 Claude Code、Codex 與 agy。
- agy 沒有「詢問權限」的 hook 事件。背景程式每 2 秒讀取每個工作中 agy 分頁的對話資料庫（`~/.gemini/antigravity-cli/conversations/<id>.db`，唯讀）：若有步驟標記為等待，該列會顯示為**等待中**，並以指令作為問題。這依賴 agy 的內部格式，日後可能改變。`agy -p` 的執行（例如另一個代理在它的分頁裡啟動的審查）會被忽略。
- 遠端代理來自 `remote.hosts` 中設定的 tmux 或 Herdr（`"type": "herdr"`）主機。它們的狀態用輪詢取得，不如本機 hook 精確（見[遠端主機](#遠端主機)）。
- 有分割窗格的分頁會列出，但不會被隱藏或移動。
- 面板與背景程式依賴 iTerm2 與 macOS 的行為，未來版本可能改變。例如空間檢查使用 macOS 私有呼叫；若失敗，面板就會在每個空間顯示。

## 相關專案

很多工具都能顯示代理狀態。就我們所查（2026 年 10 月），沒有一個會隱藏並叫回 iTerm2 分頁。請依你的使用方式挑選：

| 工具 | 介面 | 代理 | 隱藏分頁 | 說明 |
|---|---|---|---|---|
| **本工具** | 浮動面板 + iTerm2 分頁管理 | Claude Code、Codex | **會**（顯示 N 個，其餘隱藏） | 不改分頁標題；你打字時會等待 |
| [iTerm2 3.7 內建](https://iterm2.com/claude-code-integration.html) | iTerm2 的 Session Status | Claude Code | 不會 | 原生功能；狀態點、說明列、點擊跳轉。本工具可與它並存 |
| [Megadesk](https://github.com/saugon/megadesk) | 浮動面板 + 選單列 | Claude Code、Codex | 不會 | 可聚焦 iTerm2 與 Ghostty 的分頁或窗格；快捷鍵；PR/CI 追蹤 |
| [cc-status-bar](https://github.com/usedhonda/cc-status-bar) | 選單列 | Claude Code、Codex | 不會 | 可自動聚焦等待中的終端機；快捷鍵跳到最緊急的工作階段 |
| [CodeIsland](https://github.com/wxtsky/CodeIsland)、[Notchi](https://github.com/sk-ruban/notchi) | MacBook 瀏海 | 多種 | 不會 | 可在瀏海上核准或回答 |
| [cmux](https://github.com/manaflow-ai/cmux) | 自己的終端機（基於 Ghostty） | 任何 | — | 垂直分頁、通知光圈。適合想換新終端機的人 |

代理事件的設計參考了 [agent-board](https://github.com/WenyuChiou/agent-board)（給多個代理共用的進度看板）。

選用的多代理團隊整合搭配另一個獨立專案 [agent-bus](https://github.com/scsnake/agent-bus)（[跨裝置說明](https://github.com/scsnake/agent-bus/blob/main/CROSS_DEVICE.md)）。`agent-hover` 不需要安裝 `agent-bus` 就能正常運作；`agent-bus` 的詳細說明與指令請參考其主專案。

## 授權

MIT。請見 [LICENSE](LICENSE)。
