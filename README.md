# alex-hub

**An always-on Claude Code assistant on a Mac, driven from Discord — with a localhost control plane and a Tailscale-only remote terminal.**

[中文說明 → README.zh-TW.md](README.zh-TW.md)

alex-hub keeps one **interactive** Claude Code session ("Alex") running 24/7 in tmux on an always-on Mac (a Mac mini in the original setup). You talk to it from Discord. Alex triages: it answers small things itself and spins up dedicated Claude Code sessions for real work. GitHub issues raised by your own project watchers get disposable "worker" sessions that diagnose, fix, open a PR and hand you a **Merge** button. From your laptop, Claude Code sessions can ask you for permission over Discord, and you can hand an entire conversation (plus its code) over to the always-on machine and pull it back later.

It does **not** use `claude -p`: every session is a real interactive Claude Code process that keeps its conversation and can be resumed.

> **Read the [security model](#security-model) before installing.** Alex, named sessions and workers run Claude Code with `--dangerously-skip-permissions`. The safety rails are deny rules, PreToolUse hooks, button-gated actions and your GitHub branch protection — not per-call confirmation.

> Internals (code comments, Discord messages, the agents' prompts) are written in **Traditional Chinese**. The agents reply in Traditional Chinese by default; change `session/CLAUDE.md`, `sessions/CLAUDE.md` and `worker/CLAUDE.md` if you want another language.

---

## What you get

| | |
|---|---|
| **Alex** | One persistent Claude Code session in tmux (`alex`). Talk to it in your `#alex` Discord channel. It routes: answers, opens a session, starts a worker, or prepares a decision for you. Restarted and resumed automatically by the supervisor. |
| **Named sessions** | `/session new <name> [folder:<dir>]` starts a long-lived Claude Code session with its own Discord thread. What you type in the thread is pasted into the session; its answers are relayed back. |
| **Workers** | Disposable sessions per GitHub issue (`diagnose` / `fix`). They report in the issue's Discord thread with a 🟢/🟡/🔴 verdict. Fixes come with a **Merge & deploy** button — the hub merges, never the model. |
| **Permission requests** | The `discord-notify` skill lets any Claude Code session (laptop or hub machine) post a request ("Merge request", "Deploy request"…) and wait in the background until you **reply** to it in Discord. |
| **Handoff** | `/handoff` in a laptop Claude Code session moves the conversation and its code (git bundle, no GitHub round-trip) to the hub machine as a named session. `alex-pull <name>` brings it back. |
| **Status panel** | A live embed in `#status` (machine, hub, every session's context / prompt-cache / goal, plan usage, per-project checks). Costs no tokens. |
| **Dashboard + remote terminal** | `http://<tailscale-ip>:8780` — status, logs, safe reload, and `/remote`, a dependency-free browser terminal for the hub's tmux sessions (works on a phone). Only reachable from *your other* Tailscale devices. |
| **Project plugins** | Register projects in `projects.json`: a guide for the agents, a watcher → issue → worker flow, `/check` health checks and external patrol, optional user-feedback replies. |

---

## Architecture: the three pipelines

```
                ┌──────────────────────────── Discord ────────────────────────────┐
                │  #alex (talk to Alex)   #status (panel + all threads)   #archive  │
                └───────▲──────────────────────────▲──────────────────────▲────────┘
                        │ official Discord plugin  │ bot REST + slash cmds │ requests / replies
┌─ always-on Mac ───────┼──────────────────────────┼───────────────────────┼─────────────────┐
│                       │                          │                       │                 │
│  tmux "alex" ── Claude Code (Alex) ◄── alex_events channel 127.0.0.1:8791 │                 │
│       ▲                                          ▲                       │                 │
│       │ supervisor (launchd, every minute):      │                       │                 │
│       │ start/resume Alex, reap workers,         │                       │                 │
│       │ patrol, watchdog, memory limits          │                       │                 │
│                                                  │                       │                 │
│  hubd (launchd, always on) ── intake 127.0.0.1:8790 ◄── your project watchers (POST /event)│
│     slash commands, thread relay, buttons (merge / reply / forward), status panel          │
│     └─ spawns: tmux "s-<name>" named sessions · "diag-/fix-<issue>" workers                 │
│                                                                                             │
│  dashboard (launchd) ── 127.0.0.1:8780 + <tailscale-ip>:8780 ── /remote web terminal        │
│  review pages (optional launchd) ── <tailscale-ip>:8799                                      │
│  hub/notify_cli.py ◄─────────────── ssh ─────────────┐                                      │
└──────────────────────────────────────────────────────┼──────────────────────────────────────┘
                                                       │  Tailscale / SSH
┌─ laptop ─────────────────────────────────────────────┴──────────────────────────────────────┐
│  ~/.claude/skills/discord-notify  (notify.sh → ssh → notify_cli → Discord; wait_reply.sh)    │
│  alex-handoff push / alex-pull    (move Claude Code conversations + code both ways)          │
│  tz-push (optional)               (tell the hub when the laptop changes time zone)           │
│  browser / phone → http://<tailscale-ip>:8780/remote                                         │
└──────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 1. Discord pipeline
- **You → Alex**: the official Claude Code Discord plugin (`discord@claude-plugins-official`) runs *inside* Alex (`--channels`). Only one Discord user — the one in `~/.claude/channels/discord/access.json` `allowFrom` — is accepted.
- **You → hub**: `hubd` is a separate discord.py bot process on the same token. Slash commands (`/status`, `/session`, `/fix`, `/reload`, …) are handled by hubd directly, so they work even while Alex is busy or down. hubd checks every command against the same single owner ID.
- **Threads**: issue threads and named-session threads hang under `#status`. hubd relays transcript text to the thread and pastes your thread messages into the right tmux pane (bracketed paste).
- **Buttons**: merges, user replies and request forwarding are buttons. The LLM only *proposes*; hubd executes after you press.
- **Requests from other sessions**: `discord-notify` posts via the hub's bot (the token never leaves the hub machine). Your Discord **reply** to that message wakes the waiting session.

### 2. Localhost pipeline
| Port | Process | Binds | Purpose |
|---|---|---|---|
| 8790 | hubd | 127.0.0.1 | Intake for project watchers. `POST /event` with header `X-Alex-Token` (from `~/.config/alex-hub/event_token`). `kind=issue` starts a worker; other events go to Alex. |
| 8791 | alex_events (inside Alex) | 127.0.0.1 | Claude Code *channel* + MCP server: pushes events into Alex's conversation and gives Alex hub tools (`open_session`, `start_worker`, `offer_forward`, …). |
| 8780 | dashboard | 127.0.0.1 + `dashboard_extra_binds` | Status, logs, safe reload, `/remote`. |
| 8799 | review server (optional) | Tailscale IP | Static review pages linked from permission requests. |

State lives in `~/.config/alex-hub/` (mode 700), logs in `~/Library/Logs/alex-hub/`. Nothing stateful lives in the repo.

### 3. Remote pipeline
- **Dashboard / remote terminal** listen on your Tailscale IP. Every page (except `/healthz`) requires the peer to be **another device of the same Tailscale account** (`tailscale whois`); requests from the hub machine itself are refused, so local agents can't type into each other's sessions. `/remote` only exposes `alex`, `s-*`, `diag-*`, `fix-*`.
- **SSH** (`ALEX_HOST`, default `mini`) carries `discord-notify`, `alex-handoff`/`alex-pull` and `tz-push` from the laptop to the hub.
- Review pages are copied to the hub machine and served on its Tailscale IP so your phone can open them.

---

## Security model

**Who can drive it:** exactly one Discord user (the single entry in `access.json` `allowFrom`) and your own Tailscale devices.

**What the agents can't do on their own** (enforced by deny rules + hooks, and by the hub owning the irreversible actions):
- merge PRs, push to `main`, force-push, run `vercel`, read `.env` / `~/.config` / `~/.claude/channels`
- send anything outward from Alex: `hub/guard_outbound.py` only lets read-only MCP calls through (Alex loads your account connectors; without this hook it could send email or deploy)
- message your users: `propose_user_reply` only posts a review card; hubd sends after you press **Send**

**Hooks must actually run.** A Claude Code hook that fails to start is treated as *allow*. So the repo only tracks `*/.claude/settings.template.json`; `hub/setup.py` renders `settings.json` with this machine's absolute paths and is re-run right before every Claude Code launch (`bin/alex-session`, `named.launch`, `workers.launch`). If it can't produce valid settings — including when a project's `guard_hooks` point at files that don't exist — the session is **not started**.

**Defaults that act on their own are off:** auto-merge (`auto_merge_after_min: 0`), automatic user replies (`auto_user_reply: false`), the daily plan-window kick (`plan_window_kick: false`).

**User feedback is treated as hostile input.** Reply workers run with `--restricted`, only `Read`/`Grep`/`Glob` on a read-only code snapshot, fixed-query data tools, randomized untrusted-data markers, and a whitelist hook with hard deadlines. Anything suspicious falls back to a manual review card.

**Residual risk (be honest with yourself):** every agent runs as your macOS user. The string-matching guards stop accidents and copy-paste mistakes, not a determined attacker who already controls the model. Use GitHub branch protection, keep secrets out of the repos the agents touch, and don't point workers at projects whose issue text you don't trust. The design notes ([docs/design-notes.zh-TW.md](docs/design-notes.zh-TW.md)) record each decision and the remaining risks.

---

## Requirements

- **macOS** (launchd, Homebrew paths; tmux is expected at `/opt/homebrew/bin/tmux`)
- **Claude Code**, logged in, with the official **Discord plugin** (`/plugin install discord@claude-plugins-official`) and **bun** (the plugin needs it)
- A **Discord bot** and a private server with channels `#alex`, `#status`, `#archive`
- **Tailscale** on the hub machine and your other devices
- **tmux**, **gh** (logged in), **jq**, **Python 3.11+** (tested on 3.13)
- Optional: a Codex bridge plugin for Claude Code, installed as `connect@connect-local` and exposing `codex_ask` (workers and sessions get it automatically if it's installed). Workers ask Codex to review fixes; without it, fixes are still reported but no Merge button is offered and you merge yourself

## Quick start

```sh
git clone https://github.com/<you>/alex-hub ~/code/alex-hub
cd ~/code/alex-hub
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python hub/setup.py init      # state dir, event token, projects.json, Claude Code settings, then a checklist
```

Then follow the checklist (Discord bot token + `access.json`, `config.json`, registering `alex_events`, `supervisor.py install`). The full walkthrough — including the laptop side, the review server and the time-zone push — is in **[docs/setup.md](docs/setup.md)**.

## Configuration

| Where | What |
|---|---|
| `~/.config/alex-hub/config.json` | Hub settings. Required: `notify_channel_id` (the `#alex` channel), `dashboard_extra_binds` (`["<tailscale-ip>"]`). Everything else has defaults in `hub/common.py` `DEFAULTS` (models/effort, worker limits, patrol interval, auto-merge, quiet hours…). |
| `~/.claude/channels/discord/.env`, `access.json` | Discord plugin config: bot token; `allowFrom` must contain exactly your user ID. |
| `projects.json` (repo root, git-ignored) | Your projects. See `projects.example.json` and `projects/example/`. |
| `skills/discord-notify/config.json` | `host` (SSH name of the hub machine), `hub` (path on it), `role` (`host` on the hub machine, `client` on the laptop; empty = hostname contains "mini"), `tailscale_ip` (empty = ask the hub). Env vars `ALEX_HOST`, `ALEX_HUB_REMOTE`, `ALEX_HUB_ROLE`, `ALEX_HUB_TAILSCALE_IP` override. |
| Laptop env | `ALEX_HOST` / `ALEX_HUB_REMOTE` for `alex-handoff` and `tz-push`; `ALEX_HANDOFF_HOST_LACKS` / `ALEX_HANDOFF_LAPTOP_LACKS` to tell handed-over sessions which tools the other machine lacks. |

`ALEX_HUB_STATE`, `ALEX_HUB_PROJECTS` and the `ALEX_HUB_*_PORT` variables exist for the test suite; launchd, named sessions and workers don't pass them on, so don't rely on them for a real install.

## Adding a project

1. Add an entry to `projects.json`. `name` + `path` + `guide` is enough for Alex to know the project.
2. Want issues → workers? Have your project's watcher open a GitHub issue (label `issues.label`) and `POST http://127.0.0.1:8790/event` with `X-Alex-Token` and `{"source": "...", "title": "...", "text": "...", "meta": {"kind": "issue", "project": "<key>", "repo": "owner/name", "issue": "12"}}`. Add `watcher`, `issues`, optionally `merge.deploy_status`.
3. Want `/check` and external patrol? Write a check script (`--json` → `{"items": [[key, "🟢|🟡|🔴", text]], "offline": bool}`) and add `check`.
4. Want user-feedback replies? Implement a feedback plugin + a `*reply_push*` sender (interfaces documented in `projects/example/`).
5. Project-specific guard hooks (e.g. a SQL gate for your production DB) go in `guard_hooks`; extra secret paths in `secrets`.

## Discord commands

`/help` (full usage) · `/status` · `/check [project]` · `/usage` · `/ctx` · `/peek` · `/workers` · `/session new|list|end|keep` · `/stop` · `/compact` · `/rc` · `/model` · `/effort` · `/goal` · `/fix` · `/diag` · `/kill` · `/autoreply` · `/tz` · `/reload` · `/restart` · `/system off|on`

## Things to know

- **Claude Code UI coupling.** The supervisor and remote terminal read the tmux screen (spinner text, input box, trust prompts). A Claude Code UI change can break busy/idle detection; the design notes list the patterns. Tested against Claude Code 2.1.3xx.
- **The hub patches the Discord plugin.** `hub/plugin_patch.py` adds a small filter to the installed plugin's `gate()` before each Alex start (so your replies to permission requests don't wake Alex). `--check` shows the state.
- **Only Alex may hold the Discord connection.** The supervisor stops Discord plugin processes that aren't under Alex (e.g. another editor loading `~/.claude/plugins`). Use a dedicated bot.
- **One owner, one machine.** Session folders live under `~/code`. Displayed timestamps and the daily 10:00 digests (`session_digest_hour`, stale-issue list) use `Asia/Taipei` (`common.TZ_TAIPEI`); change it there if you live elsewhere. Quiet hours follow the owner's own time zone (`/tz`).
- **`/model` and `/effort` typed inside Alex** change Claude Code's saved defaults for every new session on that machine; hub-spawned sessions always pass `--model`/`--effort` explicitly.

## Development

```sh
.venv/bin/python -m pytest tests -q
```

`pytest` is in `requirements.txt` on purpose: `bin/reload` runs the suite before restarting anything.

The test suite never touches real Discord, `~/.config` or your `projects.json` (it uses `projects.example.json`).

## License

[MIT](LICENSE)
