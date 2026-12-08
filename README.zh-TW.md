# alex-hub

**在一台常駐的 Mac 上跑一個一直開著的 Claude Code 助理，用 Discord 操作；本機有控制面、遠端只開給自己的 Tailscale 裝置。**

[English → README.md](README.md)

alex-hub 讓一個**互動式** Claude Code session（「Alex」）24 小時跑在常駐 Mac（原作者用 Mac mini）的 tmux 裡。你在 Discord 跟它講話，它負責**分流**：小事自己答，真的要做事就開一個專用的 Claude Code session。你自己專案的 watcher 開的 GitHub issue，會由拋棄式的 worker session 診斷、修、開 PR，最後給你一顆 **Merge** 按鈕。筆電上的 Claude Code 可以經 Discord 向你要許可，也可以把整段對話（連同程式碼）交給常駐機接著做、之後再收回來。

**不用 `claude -p`**：每個 session 都是真的互動式 Claude Code，對話一直延續、可以接回。

> **安裝前請先讀[安全模型](#安全模型)。** Alex、具名 session、worker 都跑在 `--dangerously-skip-permissions`。防線是 deny 規則、PreToolUse hook、要按按鈕才執行的動作，加上你自己的 GitHub branch protection——不是逐一確認。

> 程式註解、Discord 訊息、給 agent 的 prompt 都是**繁體中文**；agent 預設也用繁中回覆。要換語言就改 `session/CLAUDE.md`、`sessions/CLAUDE.md`、`worker/CLAUDE.md`。

---

## 有什麼

| | |
|---|---|
| **Alex** | 一個常駐的 Claude Code（tmux `alex`）。在 `#alex` 跟它講話；它決定自己答、開 session、開 worker，或把要你決定的事準備好。掛了 supervisor 會自己接回。 |
| **具名 session** | `/session new <名字> [folder:<資料夾>]` 開一個長駐的 Claude Code，有自己的 Discord 討論串：你在串裡打字＝貼進那個 session，它的回答自動貼回來。 |
| **worker** | 一張 GitHub issue 一個拋棄式 session（診斷／修）。在 issue 的討論串回報 🟢／🟡／🔴；修好的附「Merge 並部署」按鈕——merge 的是 hub，不是模型。 |
| **許可請求** | `discord-notify` skill：任何 Claude Code session（筆電或常駐機）發一則請求（Merge、部署、寄信…），在背景等你在 Discord 對那則按**回覆**。 |
| **交接** | 筆電 Claude Code 打 `/handoff`：對話和程式碼（git bundle，不經過 GitHub）搬到常駐機變成具名 session；`alex-pull <名字>` 收回來。 |
| **狀態面板** | `#status` 的即時 embed（機器、hub、每個 session 的 context／cache／goal、方案用量、各專案巡檢）。不花 token。 |
| **儀表板＋遙控器** | `http://<tailscale-ip>:8780`：狀態、log、安全重載，還有 `/remote`——沒有任何依賴的瀏覽器終端機，手機也能操作 hub 的 tmux。只有**你自己的另一台** Tailscale 裝置連得進來。 |
| **專案 plugin** | 在 `projects.json` 登記專案：給 agent 的指引、watcher → issue → worker、`/check` 與外部巡檢、選用的用戶回饋回覆。 |

---

## 架構：三條管線

架構圖見 [README.md](README.md#architecture-the-three-pipelines)。

### 1. Discord
- **你 → Alex**：官方 Claude Code Discord plugin（`discord@claude-plugins-official`）跑在 Alex **裡面**（`--channels`）。只收 `~/.claude/channels/discord/access.json` 的 `allowFrom` 那一個人。
- **你 → hub**：`hubd` 是另一支 discord.py 程式（同一個 token）。斜線指令由 hubd 直接處理，Alex 忙或掛了照樣能用；每個指令都對過同一個 owner ID。
- **討論串**：issue 和具名 session 的討論串都掛在 `#status` 底下。hubd 把對話紀錄貼到串裡，把你在串裡的話用 bracketed paste 貼進對應的 tmux。
- **按鈕**：merge、回覆用戶、轉送請求都是按鈕。LLM 只**提案**，你按了 hubd 才執行。
- **別的 session 的請求**：`discord-notify` 經常駐機的 bot 發（token 不離開常駐機），你對那則按「回覆」就會叫醒在等的 session。

### 2. 本機（localhost）
| Port | 程式 | 綁定 | 用途 |
|---|---|---|---|
| 8790 | hubd | 127.0.0.1 | 專案 watcher 的收件口：`POST /event`，header `X-Alex-Token`（`~/.config/alex-hub/event_token`）。`kind=issue` 開 worker，其他轉給 Alex。 |
| 8791 | alex_events（在 Alex 裡） | 127.0.0.1 | Claude Code 的 channel＋MCP：把事件送進 Alex 的對話，並提供 hub 工具（`open_session`、`start_worker`、`offer_forward`…）。 |
| 8780 | 儀表板 | 127.0.0.1＋`dashboard_extra_binds` | 狀態、log、安全重載、`/remote`。 |
| 8799 | 審查頁（選用） | Tailscale IP | 許可請求附的審查頁。 |

狀態在 `~/.config/alex-hub/`（700），log 在 `~/Library/Logs/alex-hub/`。repo 裡不放任何狀態。

### 3. 遠端（Tailscale＋SSH）
- **儀表板／遙控器**聽在 Tailscale IP。除了 `/healthz`，每一頁都要求來源是**同一個 Tailscale 帳號的另一台裝置**（`tailscale whois`）；常駐機自己連一律拒絕，所以本機的 agent 不能往彼此的輸入框打字。`/remote` 只開放 `alex`、`s-*`、`diag-*`、`fix-*`。
- **SSH**（`ALEX_HOST`，預設 `mini`）負責筆電端的 `discord-notify`、`alex-handoff`／`alex-pull`、`tz-push`。
- 審查頁會複製到常駐機、從它的 Tailscale IP 提供，手機打得開。

---

## 安全模型

**誰能操作**：Discord 上剛好一個人（`access.json` 的 `allowFrom` 唯一那筆），加上你自己的 Tailscale 裝置。

**agent 自己做不到的事**（deny 規則＋hook，加上不可逆的動作都由 hub 執行）：
- merge PR、推 main、force push、跑 `vercel`、讀 `.env`／`~/.config`／`~/.claude/channels`
- Alex 對外送任何東西：`hub/guard_outbound.py` 只放行唯讀的 MCP 呼叫（Alex 會載入你帳號的連接器，沒有這道 hook 它就能寄信、部署）
- 傳訊息給你的用戶：`propose_user_reply` 只貼審稿卡，你按「送出」hubd 才送

**hook 一定要真的跑得起來。** Claude Code 的 hook 起不來＝放行。所以 repo 只追蹤 `*/.claude/settings.template.json`，`hub/setup.py` 照這台的絕對路徑產生 `settings.json`，而且每次開 Claude Code 之前（`bin/alex-session`、`named.launch`、`workers.launch`）都重新確認；產生不了有效的設定（包括專案的 `guard_hooks` 指到不存在的檔案）就**不開**。

**會自己動手的功能預設關**：自動 merge（`auto_merge_after_min: 0`）、自動回覆用戶（`auto_user_reply: false`）、每天自動開額度窗（`plan_window_kick: false`）。

**用戶回饋一律當成惡意輸入**：reply worker 跑在 `--restricted`、只有唯讀快照上的 `Read`／`Grep`／`Glob`、固定查詢的資料工具、每次隨機的不受信任資料標記、有硬期限的白名單 hook；有任何可疑就退回人工審稿。

**殘餘風險**：所有 agent 都是同一個 macOS 使用者。字串比對的 guard 擋的是意外和照抄，不是已經控制了模型、處心積慮繞路的攻擊者。請開 GitHub branch protection、別把密鑰放在 agent 會碰的 repo、不要讓 worker 去處理 issue 內文不可信的專案。每個決定和剩下的風險都寫在[設計紀錄](docs/design-notes.zh-TW.md)。

---

## 需求

- **macOS**（launchd、Homebrew 路徑；tmux 預設在 `/opt/homebrew/bin/tmux`）
- **Claude Code**（已登入）＋官方 **Discord plugin**（`/plugin install discord@claude-plugins-official`）＋**bun**
- 一個 **Discord bot** 和私人伺服器（`#alex`、`#status`、`#archive`）
- 常駐機和你其他裝置都裝 **Tailscale**
- **tmux**、**gh**（已登入）、**jq**、**Python 3.11+**（3.13 測過）
- 選用：Claude Code 的 Codex 橋接 plugin，安裝名稱 `connect@connect-local`、提供 `codex_ask`（有裝的話 worker 和 session 會自動帶）。worker 修好會請 Codex 審；沒有的話照樣回報，但不會附 Merge 按鈕，要自己 merge

## 快速開始

```sh
git clone https://github.com/<you>/alex-hub ~/code/alex-hub
cd ~/code/alex-hub
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python hub/setup.py init      # 狀態資料夾、event token、projects.json、Claude Code 設定，最後列出還缺什麼
```

接著照清單做（bot token 和 `access.json`、`config.json`、登記 `alex_events`、`supervisor.py install`）。完整步驟（含筆電端、審查頁、時區推送）在 **[docs/setup.md](docs/setup.md)**。

## 設定

| 在哪 | 內容 |
|---|---|
| `~/.config/alex-hub/config.json` | hub 設定。必填：`notify_channel_id`（`#alex` 頻道）、`dashboard_extra_binds`（`["<tailscale-ip>"]`）。其他都有預設值，在 `hub/common.py` 的 `DEFAULTS`。 |
| `~/.claude/channels/discord/.env`、`access.json` | Discord plugin：bot token；`allowFrom` 只能有你一個人。 |
| `projects.json`（repo 根目錄，gitignore） | 你的專案。看 `projects.example.json` 和 `projects/example/`。 |
| `skills/discord-notify/config.json` | `host`（常駐機的 SSH 名字）、`hub`（hub 在那台的位置）、`role`（常駐機填 `host`、筆電填 `client`；空的＝看 hostname 有沒有 "mini"）、`tailscale_ip`（空的＝問常駐機）。環境變數 `ALEX_HOST`、`ALEX_HUB_REMOTE`、`ALEX_HUB_ROLE`、`ALEX_HUB_TAILSCALE_IP` 優先。 |
| 筆電的環境變數 | `ALEX_HOST`／`ALEX_HUB_REMOTE` 給 `alex-handoff` 和 `tz-push` 用；`ALEX_HANDOFF_HOST_LACKS`／`ALEX_HANDOFF_LAPTOP_LACKS` 告訴交接過去的 session 另一台缺哪些工具。 |

`ALEX_HUB_STATE`、`ALEX_HUB_PROJECTS`、`ALEX_HUB_*_PORT` 是給測試用的：launchd、具名 session、worker 都不會把它們傳下去，正式安裝不要依賴。

## 加一個專案

1. `projects.json` 加一筆。只要 Alex 認識它：`name`、`path`、`guide` 就夠。
2. 要 issue → worker：專案自己的 watcher 開 GitHub issue（標 `issues.label`），再 `POST http://127.0.0.1:8790/event`（`X-Alex-Token`），body `{"source": "...", "title": "...", "text": "...", "meta": {"kind": "issue", "project": "<key>", "repo": "owner/name", "issue": "12"}}`。加 `watcher`、`issues`，要等部署就加 `merge.deploy_status`。
3. 要 `/check` 和外部巡檢：寫 check 腳本（`--json` 印 `{"items": [[key, "🟢|🟡|🔴", 一行字]], "offline": bool}`），加 `check`。
4. 要回覆用戶回饋：寫回饋 plugin 和檔名含 `reply_push` 的發送程式（介面寫在 `projects/example/`）。
5. 專案自己的 guard hook（例如擋寫正式 DB 的 SQL 閘門）放 `guard_hooks`；額外的密鑰路徑放 `secrets`。

## Discord 指令

`/help`（完整用法）· `/status` · `/check [專案]` · `/usage` · `/ctx` · `/peek` · `/workers` · `/session new|list|end|keep` · `/stop` · `/compact` · `/rc` · `/model` · `/effort` · `/goal` · `/fix` · `/diag` · `/kill` · `/autoreply` · `/tz` · `/reload` · `/restart` · `/system off|on`

## 要知道的事

- **跟 Claude Code 的畫面綁得很緊**：supervisor 和遙控器讀 tmux 畫面（spinner、輸入框、信任框）判斷忙不忙。Claude Code 改了畫面就可能判錯；認的樣式寫在設計紀錄。測過 Claude Code 2.1.3xx。
- **hub 會補 Discord plugin**：每次開 Alex 前，`hub/plugin_patch.py` 在已安裝的 plugin 的 `gate()` 加一小段過濾（你回覆許可請求的話不會叫醒 Alex）。`--check` 看狀態。
- **只有 Alex 可以連 Discord**：supervisor 會收掉不在 Alex 底下的 Discord plugin（例如編輯器載入了 `~/.claude/plugins`）。請用專用的 bot。
- **一個 owner、一台常駐機**：session 的資料夾在 `~/code` 底下。時間顯示和每天 10 點的清單（`session_digest_hour`、舊 issue 清單）用 `Asia/Taipei`（`common.TZ_TAIPEI`），住別的時區就改那裡。安靜時段照 owner 自己的時區（`/tz`）。
- **在 Alex 裡打 `/model`、`/effort`** 會改掉那台所有新 session 的預設值；hub 開的 session 一律明確帶 `--model`／`--effort`。

## 開發

```sh
.venv/bin/python -m pytest tests -q
```

`pytest` 刻意放在 `requirements.txt`：`bin/reload` 重開之前會先跑測試。

測試不碰真的 Discord、`~/.config`，也不讀你的 `projects.json`（用 `projects.example.json`）。

## 授權

[MIT](LICENSE)
