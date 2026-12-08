# Setup · 安裝

Two machines in the original setup / 原本的配置是兩台：

- **hub machine** · 常駐機 — always on (e.g. a Mac mini). Runs hubd, supervisor, Alex, sessions, workers, dashboard. 一直開著，跑整套 hub。
- **laptop** · 筆電 — optional. Sends permission requests, hands conversations over, pushes its time zone. 選用：發許可請求、交接對話、回報時區。

Everything below assumes the hub lives at `~/code/alex-hub` on the hub machine (the laptop tools default to that path; override with `ALEX_HUB_REMOTE`).
以下假設 hub 放在常駐機的 `~/code/alex-hub`（筆電端工具預設找這裡，可用 `ALEX_HUB_REMOTE` 改）。

---

## 1. Prerequisites on the hub machine · 常駐機的前置

```sh
brew install tmux gh jq
gh auth login
curl -fsSL https://bun.sh/install | bash        # the Discord plugin runs on bun · Discord plugin 要 bun
```

- Install **Claude Code** and log in (in the GUI session, not over SSH — SSH sessions can't read the login keychain; see `bin/gui-run`).
  裝好 Claude Code 並登入（要在 GUI 登入的 session 裡，SSH 拿不到 keychain，見 `bin/gui-run`）。
- Install **Tailscale**, log in, note the machine's IP: `tailscale ip -4`.
  裝 Tailscale、登入，記下 `tailscale ip -4`。
- The hub must run in the logged-in GUI user session (launchd `gui/<uid>`). Turn on automatic login / "start after power failure" if you want it to survive reboots.
  hub 要跑在登入中的 GUI session。想要停電重開後自己回來，就開自動登入和「停電後自動開機」。

## 2. Discord · Discord 設定

1. Create a private server with three text channels: **`#alex`**, **`#status`**, **`#archive`**.
   建一個私人伺服器，開 `#alex`、`#status`、`#archive` 三個頻道。
2. Create a bot in the Discord Developer Portal. Enable the **Message Content** privileged intent. Invite it to your server with: View Channels, Send Messages, Send Messages in Threads, Create Public Threads, Manage Threads, Read Message History, Add Reactions, Embed Links, Attach Files, Use Application Commands.
   在 Developer Portal 建 bot，打開 **Message Content** intent，用上面那些權限邀請進伺服器。
3. Install the official plugin in Claude Code: `/plugin install discord@claude-plugins-official`, and follow its own setup to store the bot token (`~/.claude/channels/discord/.env`, `DISCORD_BOT_TOKEN=…`) and allow your account.
   在 Claude Code 裝官方 Discord plugin，照它的說明存 bot token、放行你的帳號。
4. Check `~/.claude/channels/discord/access.json`: **`allowFrom` must contain exactly one ID — yours.** hubd refuses to act for anyone else and uses this ID for @mentions. Let `#alex` work without @mentioning the bot.
   確認 `access.json` 的 `allowFrom` **剛好只有你一個人的 ID**（hubd 只認這個人，@ 通知也用它）；`#alex` 設成不用 @ bot。
5. Disable the Discord plugin at the **user** level (`~/.claude/settings.json` → `"enabledPlugins": {"discord@claude-plugins-official": false}`). The hub enables it only for Alex (`session/.claude/settings.json`). Otherwise every Claude Code / editor on the machine logs in with the same bot.
   在**使用者層**關掉 Discord plugin，hub 只在 Alex 的專案設定打開；不然這台每個 Claude Code、編輯器都會用同一個 bot 登入。
6. Use a **dedicated** bot. One token can only be used by one program, and the supervisor stops Discord plugin processes that aren't Alex's.
   用一個**專用**的 bot：同一個 token 只能給一支程式用，supervisor 會收掉不屬於 Alex 的 Discord plugin。

## 3. Install the hub · 安裝 hub

```sh
git clone https://github.com/<you>/alex-hub ~/code/alex-hub
cd ~/code/alex-hub
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python hub/setup.py init
```

`init` creates `~/.config/alex-hub/` (700) with an `event_token` (600) and an empty `config.json`, an empty `projects.json`, renders the three Claude Code settings files, and prints a checklist. Re-run `hub/setup.py check` any time.
`init` 會建 `~/.config/alex-hub/`、event token、空的 `config.json` 和 `projects.json`，產生三份 Claude Code 設定，最後列出還缺什麼。之後隨時可以跑 `hub/setup.py check`。

## 4. config.json · 設定

`~/.config/alex-hub/config.json` — minimum · 最少要有：

```json
{
  "notify_channel_id": "<#alex channel id>",
  "dashboard_extra_binds": ["<tailscale-ip>"]
}
```

The guild is derived from `notify_channel_id`. All other keys and their defaults are in `hub/common.py` → `DEFAULTS`. Features that act on their own are off by default — turn them on only if you want them:
伺服器（guild）由 `notify_channel_id` 推出來。其他設定和預設值在 `hub/common.py` 的 `DEFAULTS`。會自己動手的功能預設都關，要才打開：

| key | default | meaning · 意思 |
|---|---|---|
| `auto_merge_after_min` | `0` | Minutes after a Merge button is posted before the hub merges by itself (you can press "not now"). 附 Merge 按鈕後幾分鐘沒按就自己 merge。 |
| `auto_user_reply` | `false` | Allow automatic replies to user feedback (also toggled by `/autoreply on`). 自動回覆用戶回饋。 |
| `plan_window_anchor` | `""` | e.g. `"09:30"`: your daily 5-hour plan window; the 5 hours before are quiet hours. 每天開額度窗的時間，前 5 小時安靜。 |
| `plan_window_kick` | `false` | At the anchor, send one tiny Haiku request to open the window (spends a little usage). 到時間自動送一則最小的請求開窗。 |
| `alex_model` / `alex_effort` | `opus` / `xhigh` | Alex's model. Alex 的模型。 |
| `dashboard_allowed_logins` | – | Optional allow-list of Tailscale login names. 只放行哪些 Tailscale 帳號。 |
| `clear_global_commands_once` | – | `true` = wipe this bot's *global* slash commands once on next start. 下次啟動清一次 bot 的全域指令。 |

## 5. Register the alex_events channel · 登記 alex_events

Alex receives hub events through a development channel registered with **local** scope:
Alex 經由 local scope 登記的開發 channel 收 hub 的事件：

```sh
cd ~/code/alex-hub/session
claude mcp add --scope local alex_events -- ~/code/alex-hub/.venv/bin/python ~/code/alex-hub/hub/event_channel.py
claude mcp get alex_events         # must succeed · 要找得到
```

Since Claude Code 2.1.310 the "project" is the git root, so re-run this if you move the repo or the check fails after an upgrade. Servers loaded via `--mcp-config` are *not* registered as channels — this step is required.
Claude Code 2.1.310 起「專案」認 git 根目錄；搬目錄或升版後 `mcp get` 找不到就重跑。用 `--mcp-config` 載入的不會變成 channel，所以這步一定要做。

## 6. Start it · 啟動

```sh
.venv/bin/python hub/supervisor.py install      # launchd: hubd, dashboard, supervisor (every minute)
```

On the very first start, attach once and answer Claude Code's **folder trust** prompt yourself — the supervisor deliberately never answers it (it only confirms the development-channel warning):
第一次啟動要自己進去回答一次**資料夾信任**的確認框（supervisor 故意不替你按，只會按開發 channel 的警告）：

```sh
tmux attach -t alex        # detach: Ctrl-b d
```

Then check: `/status` in Discord, say hi in `#alex`, open `http://<tailscale-ip>:8780` from another Tailscale device, run `hub/setup.py check`. In Claude Code inside Alex, verify `/permissions` (Deny tab) and `/hooks` show the deny rules and both guard hooks.
然後檢查：Discord 打 `/status`、在 `#alex` 打招呼、從另一台 Tailscale 裝置開儀表板、跑 `hub/setup.py check`；進 Alex 看 `/permissions` 的 Deny 和 `/hooks` 有 deny 規則和兩個 guard。

Something wrong → `bin/reload` (checks code, backs up state, restarts hubd/dashboard, verifies; `--alex` also restarts Alex). Logs: `~/Library/Logs/alex-hub/`.
有問題就 `bin/reload`；log 在 `~/Library/Logs/alex-hub/`。

## 7. Status-line tap (recommended) · statusline 快照（建議）

The panel, `/ctx` and `/usage` read prompt-cache and plan-usage data from Claude Code's status line. Add this to your status-line script (e.g. `~/.claude/statusline-command.sh`, which receives the JSON on stdin):
面板、`/ctx`、`/usage` 的 cache 與方案用量來自 statusline。在你的 statusline 腳本加上：

```sh
input=$(cat)
tap="$HOME/code/alex-hub/bin/statusline-tap"
[ -x "$tap" ] && { printf '%s' "$input" | "$tap" >/dev/null 2>&1 & }
# … the rest of your status line uses "$input" …
```

It stores only cache / usage fields under `~/.cache/alex-hub/statusline/` (no paths, no titles).
只存 cache 和用量欄位，不存路徑和標題。

## 8. Laptop: SSH + discord-notify · 筆電：SSH 與 discord-notify

1. SSH alias for the hub machine (key auth, over Tailscale) · 設 SSH 別名：

   ```
   # ~/.ssh/config
   Host mini
     HostName <hub machine's Tailscale name or IP>
     User <you>
   ```
   Use another name? Set `ALEX_HOST` (and `host` in the skill's config). 別的名字就設 `ALEX_HOST`。

2. Install the skill **on both machines** (sessions on the hub use it too) · 兩台都裝 skill：

   ```sh
   mkdir -p ~/.claude/skills && cp -R ~/code/alex-hub/skills/discord-notify ~/.claude/skills/   # laptop: scp it from the hub
   cp ~/.claude/skills/discord-notify/config.example.json ~/.claude/skills/discord-notify/config.json
   ```
   `config.json`: `host` (SSH name), `hub` (path on the hub, relative to home), `role` (`host` on the hub machine, `client` on the laptop; empty = guess from hostname containing "mini"), `tailscale_ip` (empty = ask the hub with `tailscale ip -4`).

3. Review-page server on the **hub machine** (optional; serves the pages linked from requests) · 審查頁伺服器（常駐機，選用）：

   ```sh
   sed -e "s#__HOME__#$HOME#g" -e "s#__TAILSCALE_IP__#$(tailscale ip -4 | head -1)#g" \
     ~/.claude/skills/discord-notify/app.discordnotify.review.plist.template > ~/Library/LaunchAgents/app.discordnotify.review.plist
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/app.discordnotify.review.plist
   ```

Usage is in `skills/discord-notify/SKILL.md` (Claude Code reads it automatically). 用法見 `SKILL.md`。

## 9. Laptop: handoff · 筆電：交接

```sh
mkdir -p ~/.local/bin
scp mini:code/alex-hub/hub/handoff.py ~/.local/bin/alex-handoff && chmod +x ~/.local/bin/alex-handoff
alex-handoff self-update      # installs alex-pull and the /handoff command (~/.claude/commands/handoff.md)
```

`/handoff` in a laptop Claude Code session → the conversation and code move to the hub as a named session. `alex-pull <name>` brings it back; `alex-handoff list` shows what's there.
筆電 Claude Code 打 `/handoff` 搬到常駐機；`alex-pull <名字>` 收回來。

## 10. Laptop: time-zone push (optional) · 時區推送（選用）

Only matters if you use `plan_window_anchor`. Keeps quiet hours on your local time while travelling.
只有設了 `plan_window_anchor` 才需要：出國時安靜時段跟著你的當地時間。

```sh
mkdir -p ~/Library/Application\ Support/alex-hub
scp mini:code/alex-hub/mac/tz-push.sh ~/Library/Application\ Support/alex-hub/
scp mini:code/alex-hub/mac/app.alexhub.tzpush.plist.template /tmp/
sed "s#__HOME__#$HOME#g" /tmp/app.alexhub.tzpush.plist.template > ~/Library/LaunchAgents/app.alexhub.tzpush.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/app.alexhub.tzpush.plist
```

Different SSH name / hub path? Put `ALEX_HOST=…` / `ALEX_HUB_REMOTE=…` in `~/Library/Application Support/alex-hub/tz-push.env`. Without the laptop: `/tz Asia/Taipei` in Discord.
SSH 名字或 hub 位置不同就寫在 `tz-push.env`。沒帶筆電就在 Discord 打 `/tz`。

## 11. Projects · 專案

Copy entries from `projects.example.json` into `projects.json` and adapt `projects/example/`. After editing, `/restart` Alex (its MCP tools load `projects.json` at start) and run `hub/setup.py settings` if you changed `guard_hooks`. Every path in a `guard_hooks` command must exist — otherwise no session or worker will start (a hook that can't run would silently allow everything).
從 `projects.example.json` 複製到 `projects.json`、照 `projects/example/` 改。改完 `/restart` Alex；改了 `guard_hooks` 就跑 `hub/setup.py settings`。`guard_hooks` 指令裡的路徑都要存在，不然 session、worker 都不會開（hook 起不來＝全部放行）。

## Uninstall · 移除

```sh
.venv/bin/python hub/supervisor.py uninstall
launchctl bootout gui/$(id -u)/app.discordnotify.review 2>/dev/null   # if installed
# stop only the hub's tmux sessions (Alex, named sessions, workers) · 只關 hub 開的 tmux
tmux ls -F '#S' 2>/dev/null | grep -E '^(alex|s-|diag-|fix-|fb-|hub-reload)' | while read -r s; do tmux kill-session -t "=$s"; done
rm -rf ~/.config/alex-hub ~/.cache/alex-hub ~/Library/Logs/alex-hub   # state, caches, logs
```

Conversations stay in `~/.claude/projects/`. 對話紀錄留在 `~/.claude/projects/`。
