#!/usr/bin/env python3
"""Alex 常駐 session 的看門狗。launchd 每分鐘跑一次 `ensure`。

    supervisor.py ensure      活著就好；死了就開；只認得的確認框才幫按
    supervisor.py start|stop|restart
    supervisor.py status [--json]
    supervisor.py send "訊息"  經 alex_events 丟一則訊息給 Alex（測試、儀表板用）
    supervisor.py install      裝 launchd（supervisor 每分鐘、dashboard 常駐）
    supervisor.py uninstall

## 為什麼要幫按確認框

自訂 channel 要 `--dangerously-load-development-channels`，每次啟動 Claude Code 都會先跳
一個全螢幕警告，沒人按 session 就卡在那裡。這裡**只**在畫面同時出現警告標題與
「❯ 1. I am using this for local development」（游標已經在那個選項上）時送一個 Enter。
其他任何畫面（資料夾信任、權限確認…）一律不碰——權限確認會經 Discord 問 owner。

## 為什麼 tmux 一定要從 launchd 開

SSH 進來的 session 拿不到 login keychain。tmux server 第一次被誰開，裡面所有東西就
跟著誰的權限走；從 SSH 開的話 claude 會像沒登入。所以 `start` 在 SSH 裡會改走
`bin/gui-run`。
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import claude_live, common  # noqa: E402

TMUX = "/opt/homebrew/bin/tmux"
STATE_FILE = common.STATE_DIR / "supervisor.json"
LAUNCHER = common.HUB_DIR / "bin" / "alex-session"
GUI_RUN = common.HUB_DIR / "bin" / "gui-run"
PYTHON = common.HUB_DIR / ".venv" / "bin" / "python"

SUPERVISOR_LABEL = "app.alexhub.supervisor"
DASHBOARD_LABEL = "app.alexhub.dashboard"
TAILSCALE_BIN = common.tailscale_bin()
HUBD_LABEL = "app.alexhub.hubd"
WATCHER_STALE_S = 30 * 60
WATCHER_WARN_FAILURES = 3         # 面板上 watcher 連續失敗幾輪才變黃（≈15 分鐘；一次 gh 503 不算）
# 連續重啟這麼多次（30 分鐘內）就停手、發 Discord，不要無限重開燒額度
MAX_RESTARTS_30M = 5

DEV_WARNING = "WARNING: Loading development channels"
DEV_OPTION_SELECTED = "❯ 1. I am using this for local development"
PERMISSION_HINTS = ("Do you want to", "❯ 1. Yes")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def log(msg: str) -> None:
    print(f"[{common.now_taipei()}] {msg}", flush=True)


def tmux(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run([TMUX, *args], capture_output=True, text=True, encoding="utf-8",
                          env=dict(os.environ, PATH=common.PATH), check=check)


def alive() -> bool:
    return tmux("has-session", "-t", common.TMUX_SESSION).returncode == 0


def pane_text(lines: int = 60, target: str | None = None) -> str:
    proc = tmux("capture-pane", "-p", "-J", "-t", common.tmux_pane(target or common.TMUX_SESSION), "-S", f"-{lines}")
    return _ANSI.sub("", proc.stdout) if proc.returncode == 0 else ""


def screen_state(text: str) -> str:
    """畫面現在是什麼狀態（純函式，有測試）。
    輸入框在畫面最下面＝沒有開著的確認框：上面捲動紀錄裡出現那些字（例如 Alex 在讀 hub 自己的程式）不算，
    不然 supervisor 會每分鐘對 Alex 按 Enter、兩分鐘後 @owner（2026-11-20 審查）。"""
    from hub import session_ctl
    if session_ctl.screen_info("\n".join(text.splitlines()[-20:]))["input_box"]:
        return "ok"
    if DEV_WARNING in text and DEV_OPTION_SELECTED in text:
        return "dev_warning"
    if "Is this a project you created or one you trust" in text:
        return "trust_dialog"
    if all(h in text for h in PERMISSION_HINTS):
        return "permission_prompt"
    return "ok"


STUCK_NOTIFY_AFTER_S = 120


def stuck_notice(state: dict, screen: str, now: float) -> str | None:
    """卡在 supervisor 不肯按的確認框太久 → 回傳要發給 owner 的通知（只發一次）。

    2026-10-26 實例：Claude Code 2.1.310 換了專案身分（改認 git 根目錄），重開後跳出
    資料夾信任框，**預設選項是「No, continue without these permissions」**——按下去
    deny 規則和 hook 很可能不會載入。所以這裡只通知、絕不替人按。"""
    if screen not in ("trust_dialog", "permission_prompt"):
        state.pop("stuck_since", None)
        state.pop("stuck_notified", None)
        return None
    since = state.setdefault("stuck_since", now)
    if now - since < STUCK_NOTIFY_AFTER_S or state.get("stuck_notified"):
        return None
    state["stuck_notified"] = True
    what = "資料夾信任" if screen == "trust_dialog" else "權限"
    return (f"⚠️ Alex 卡在{what}確認框 {int((now - since) // 60)} 分鐘了，supervisor 不會替你按。"
            f"ssh 進 mini 跑 `{TMUX} attach -t alex` 處理"
            + ("（預設選項是 No，要選「Yes, I trust this folder」）。" if screen == "trust_dialog" else "。"))


def channel_health() -> dict:
    try:
        with urllib.request.urlopen(
                f"http://{common.EVENT_HOST}:{common.EVENT_PORT}/health", timeout=3) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}


def load_state() -> dict:
    return common.load_json(STATE_FILE, {})


def save_state(state: dict) -> None:
    # ensure() 讀進來到存回去之間（巡檢最多 150 秒），hubd 的 /restart、reload --alex 可能已經 start() 過：
    # 檔案裡的 started_at 比較新就用它的，不然補送漏掉的訊息會以為這次啟動已經核對過（2026-11-20 審查）
    on_disk = load_state()
    if float(on_disk.get("started_at") or 0) > float(state.get("started_at") or 0):
        state["started_at"], state["restarts"] = on_disk["started_at"], on_disk.get("restarts") or []
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _tmux_server_running() -> bool:
    return tmux("list-sessions").returncode == 0


def start() -> None:
    if alive():
        return
    from hub import system
    if system.is_off():
        log("系統關著（hub/system.py），不開 Alex")
        return
    if os.environ.get("SSH_CONNECTION") and not _tmux_server_running():
        # 從 SSH 開的 tmux server 拿不到 keychain，改到 GUI session 裡開
        subprocess.run([str(GUI_RUN), str(PYTHON), str(Path(__file__).resolve()), "start"], check=True)
        return
    tmux("new-session", "-d", "-s", common.TMUX_SESSION, "-x", "200", "-y", "50",
         "-c", str(common.SESSION_DIR), str(LAUNCHER), check=True)
    tmux("set-option", "-t", common.TMUX_SESSION, "history-limit", "20000")
    state = load_state()
    now = time.time()
    state["started_at"] = now
    state["restarts"] = [t for t in state.get("restarts", []) if now - t < 1800] + [now]
    save_state(state)
    log("已開啟 Alex session")


def stop() -> None:
    if alive():
        tmux("kill-session", "-t", common.TMUX_SESSION)
        log("已關閉 Alex session")


def ensure() -> int:
    state = load_state()
    from hub import system
    if system.is_off():
        # 整套系統關著（owner 按的）：什麼都不開、不巡檢、不收討論串。checked_at 照記（面板看得出 supervisor 活著；
        # mini 關機那段沒記到，開回來 watcher 照樣有寬限）
        state["checked_at"] = time.time()
        save_state(state)
        return 0
    if not alive():
        # Alex 起不來的時候，worker、巡檢、一直開著的 session、清 log 也要照顧：以前直接 return，
        # 剛好在 hub 出問題的時候整個外部監控都停了（2026-11-20 審查）。先開 Alex 再照顧（巡檢可能跑兩分鐘）；
        # start() 自己寫的 started_at 比較新，save_state 會留它的
        recent = [t for t in state.get("restarts", []) if time.time() - t < 1800]
        gave_up = len(recent) >= MAX_RESTARTS_30M
        if gave_up:
            if not state.get("gave_up_notified"):
                state["gave_up_notified"] = bool(common.discord_post(
                    f"⚠️ Alex session 30 分鐘內重開了 {len(recent)} 次，先停手。"
                    f"請 ssh 進 mini 看 `{TMUX} attach -t alex` 或 dashboard。"))   # 沒發出去下一分鐘再試
            log("重開太多次，這次不開")
        else:
            start()
        try:
            housekeeping(state)
        except Exception as exc:  # noqa: BLE001
            log(f"照顧失敗（Alex 不在時）：{type(exc).__name__}: {exc}")
        state["checked_at"] = time.time()
        save_state(state)
        return 1 if gave_up else 0
    state.pop("gave_up_notified", None)
    screen = screen_state(pane_text(40))
    if screen == "dev_warning":
        tmux("send-keys", "-t", common.TMUX_SESSION, "Enter")
        log("已確認開發 channel 警告")
    note = stuck_notice(state, screen, time.time())
    if note:
        if common.discord_post(note):
            log(f"卡在確認框（{screen}），已通知 owner")
        else:
            state.pop("stuck_notified", None)          # 沒發出去（多半斷網）：下一分鐘再試
    housekeeping(state)
    state["screen"] = screen
    health = channel_health()
    state["channel_ok"] = bool(health.get("ok"))
    started = state.get("started_at") or 0
    # 開機兩分鐘後 channel 還不通，通知一次
    if not state["channel_ok"] and time.time() - started > 120:
        if not state.get("channel_down_notified"):
            state["channel_down_notified"] = bool(common.discord_post(
                "⚠️ Alex 的 alex_events channel 沒有回應：watcher 的工作送不進來。看 dashboard 或重開 session。"))
    elif state["channel_ok"]:
        state.pop("channel_down_notified", None)
    if screen == "ok" and check_discord(state, time.time()):
        save_state(state)
        return 0
    if screen == "ok" and self_restart(state, time.time()):
        save_state(state)
        return 0
    if state["channel_ok"] and screen == "ok":
        try:
            deliver_then(state, time.time())
        except Exception as exc:  # noqa: BLE001
            log(f"重開後交回待辦失敗：{type(exc).__name__}: {exc}")
        try:
            recovered = recover_missed(state, time.time())
            if recovered:
                log(f"Alex 重開時漏掉 {len(recovered)} 則 owner 的訊息，補送了")
        except Exception as exc:  # noqa: BLE001
            log(f"補送漏掉的訊息失敗：{type(exc).__name__}: {exc}")
    state["checked_at"] = time.time()
    save_state(state)
    return 0


# ---------------------------------------------------------------------------
# Alex 重開時漏掉的訊息（2026-11-05 22:04 那句「先不要 merge」就是這樣不見的）
# Discord plugin 只收連線之後的訊息，Alex 停掉到開好之間 owner 打的字不會補送。
# 每次 Alex 開起來，等開機的時間窗過了、Alex 閒著的時候核對一次（核對過就記 missed_done_for，不再看）：
# #alex 最近 100 則裡 owner 在「重開前 2 小時～開好後 3 分鐘」打的，沒有以 plugin 的 <channel> 訊息送進過
# Alex 的對話紀錄（最新兩份，整份解析：送進去、排隊中都算；tool 結果、引用的字不算），就經 alex_events 補送。
# ---------------------------------------------------------------------------

MISSED_BEFORE_S = 2 * 3600          # 重開前多久打的都算（真的收到的會在對話紀錄裡，照樣跳過）
MISSED_AFTER_S = 180                # 開好之後打的 plugin 收得到；開機（含開發 channel 警告）最多到這裡
MISSED_GRACE_S = 120                # 時間窗結束後再等一下：最後幾則可能還在路上
MISSED_GIVE_UP_S = 6 * 3600         # Alex 一直忙到這時候還沒核對：放棄（記 log）
MISSED_PAGES = 10                   # 一頁 100 則；翻到重開前 MISSED_BEFORE_S 為止
_CHANNEL_TAG = re.compile(r'^\s*<channel source="plugin:discord:discord" chat_id="(\d+)" message_id="(\d+)"')


def _snowflake_ts(message_id: str) -> float:
    return ((int(message_id) >> 22) + 1420070400000) / 1000


def delivered_ids(lines, chat: str) -> set[str]:
    """純函式（有測試）：對話紀錄裡真的送進 Alex 的 Discord 訊息 id（這個頻道的）。
    認三種寫法（2026-11 Alex 的紀錄）：type=user 的字串、排隊時的 queue-operation、queued_command 附件。
    tool 結果、assistant 引用、說明書裡的範例都不算。"""
    out: set[str] = set()
    for line in lines:
        if b"plugin:discord:discord" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        kind, text = row.get("type"), None
        if kind == "user":
            text = (row.get("message") or {}).get("content")
        elif kind == "queue-operation":
            text = row.get("content")
        elif kind == "attachment" and (row.get("attachment") or {}).get("type") == "queued_command":
            text = row["attachment"].get("prompt")
        if not isinstance(text, str):
            continue
        m = _CHANNEL_TAG.match(text)
        if m and m.group(1) == str(chat):
            out.add(m.group(2))
    return out


def missed_messages(msgs: list, delivered: set[str], started: float, owner: str, seen: set,
                    since: float | None = None) -> list[dict]:
    """純函式（有測試）：owner 在重開前後打、Alex 沒收到的訊息，舊的在前。
    since：從什麼時候算起（預設重開前 MISSED_BEFORE_S；Discord plugin 斷掉才重開的，從它最後一次還在的時候算）。"""
    lower = started - MISSED_BEFORE_S if since is None else min(since, started - MISSED_BEFORE_S)
    out = []
    for m in msgs if isinstance(msgs, list) else []:
        mid = str(m.get("id") or "")
        if not mid.isdigit() or mid in seen or mid in delivered or str((m.get("author") or {}).get("id")) != owner:
            continue
        if not (lower <= _snowflake_ts(mid) <= started + MISSED_AFTER_S):
            continue
        out.append({"id": mid, "content": m.get("content") or "", "ts": m.get("timestamp") or "",
                    "attachments": len(m.get("attachments") or [])})
    return sorted(out, key=lambda r: int(r["id"]))


def _alex_transcript_lines() -> list[bytes]:
    files = sorted(common.transcript_dir(common.SESSION_DIR).glob("*.jsonl"),
                   key=lambda f: f.stat().st_mtime, reverse=True)[:2]
    lines: list[bytes] = []
    for path in files:
        try:
            lines.extend(path.read_bytes().splitlines())
        except OSError:
            continue
    return lines


def recover_missed(state: dict, now: float) -> list[str]:
    from hub import session_ctl
    started = float(state.get("started_at") or 0)
    if not started or state.get("missed_done_for") == started or now < started + MISSED_AFTER_S + MISSED_GRACE_S:
        return []
    if now - started > MISSED_GIVE_UP_S:
        state["missed_done_for"] = started
        state.pop("missed_from", None)
        log("這次 Alex 啟動超過 6 小時都沒核對漏掉的訊息（一直在忙，或這次啟動早於這個功能），這次不補")
        return []
    if session_ctl.busy():                # 在跑：等它閒下來（排隊的也記在對話紀錄裡，但不急）
        return []
    chat, owner = common.config().get("notify_channel_id"), common.owner_discord_id()
    if not (chat and owner):
        return []
    since = missed_since(state, started)
    msgs, how = _messages_since(chat, since)
    if how == "failed":
        return []                         # Discord 沒回（哪一頁都一樣）：下一分鐘整個重來，這次不算核對完
    seen = set(state.get("missed_seen") or [])
    sent = []
    for m in missed_messages(msgs, delivered_ids(_alex_transcript_lines(), chat), started, owner, seen, since):
        files = f"（附了 {m['attachments']} 個檔，用 download_attachment 拿）" if m["attachments"] else ""
        text = (f"Alex 重開時漏掉的 owner 訊息（Discord 不會補送，hub 從 #alex 撿回來的）。照平常處理，"
                f"回覆用 Discord 的 reply（chat_id={chat}，reply_to={m['id']}）{files}：\n"
                f"<message_id={m['id']} ts={m['ts']}>\n{m['content']}")
        try:
            send(text, source="supervisor")
        except Exception:  # noqa: BLE001 — 送不進去就下一分鐘再試，這次不算核對完
            state["missed_seen"] = sorted(seen, key=int)[-50:]
            return sent
        seen.add(m["id"])
        sent.append(m["id"])
    state["missed_seen"] = sorted(seen, key=int)[-50:]
    if how == "pages":
        log(f"補送核對：翻了 {MISSED_PAGES} 頁還沒翻到 {datetime.fromtimestamp(since, common.TZ_TAIPEI):%m-%d %H:%M}，更早的沒核對")
    state["missed_done_for"] = started
    state.pop("missed_from", None)
    return sent


MISSED_MAX_BACK_S = 24 * 3600       # Discord plugin 斷了很久才發現：最多往回撿一天


def missed_since(state: dict, started: float) -> float:
    """純函式（有測試）。補送從什麼時候算起：平常是重開前 2 小時；
    因為 Discord plugin 斷掉才重開的（missed_from＝它最後一次還在的時候），從那時算，最多一天。"""
    since = started - MISSED_BEFORE_S
    frm = state.get("missed_from")
    if isinstance(frm, (int, float)) and frm < since:
        since = max(float(frm), started - MISSED_MAX_BACK_S)
    return since


def _messages_since(chat: str, since: float) -> tuple[list, str]:
    """#alex 從現在往回翻到 since 為止的訊息（一頁 100 則，最多 MISSED_PAGES 頁）。
    回傳 (訊息, 怎麼結束的)："covered" 翻到 since 或頻道到底、"pages" 頁數用盡、"failed" 有一頁 Discord 沒回。"""
    out: list = []
    before = ""
    for _ in range(MISSED_PAGES):
        page = common.discord_api("GET", f"/channels/{chat}/messages?limit=100{before}")
        if not isinstance(page, list):
            return out, "failed"
        out.extend(page)
        ids = [int(m["id"]) for m in page if str(m.get("id") or "").isdigit()]
        if len(page) < 100 or not ids or _snowflake_ts(str(min(ids))) < since:
            return out, "covered"
        before = f"&before={min(ids)}"
    return out, "pages"


def watcher_notice(state: dict, project: str, last_ok: str | None, now: float) -> str | None:
    """watcher 太久沒成功跑完一輪 → 通知一次（恢復就重置）。純函式，有測試。

    watcher 自己連續失敗 12 次會發告警，但它要是根本沒在跑（launchd 被移掉、python 壞了）
    就沒人會說話——監控要有人看著監控。"""
    key = f"watcher_stale_{project}"
    try:
        age = now - datetime.fromisoformat(last_ok).timestamp() if last_ok else None
    except ValueError:
        age = None
    if age is not None and age < WATCHER_STALE_S:
        state.pop(key, None)
        return None
    if state.get(key):
        return None
    state[key] = True
    when = "從來沒有成功過" if age is None else f"上次成功是 {round(age / 60)} 分鐘前"
    return f"⚠️ {project} 的 watcher {when}——新故障不會被發現。看 `~/Library/Logs/{project}-autofix.log`"


PATROL_RECHECK_S = 120


def patrol_notes(ps: dict, items: list, now: float) -> list[str]:
    """巡檢燈號 → 要發的通知。純函式，有測試。

    同一項連兩次紅才發（第一次常是網路抖一下，2 分鐘後會再看一次）；發過的那項
    轉回不紅才發「恢復」。這次沒出現的項目（DB 掛了，進站／AI 那幾行就算不出來）
    維持原狀，不當成恢復。watcher 那行由 watcher_notice 管。"""
    red = ps.setdefault("red", {})
    notes = []
    for key, mark, text in items:
        if key == "watcher":
            continue
        entry = red.get(key)
        if mark == "🔴":
            if entry is None:
                red[key] = {"since": now, "seen": 1, "notified": False}
                continue
            entry["seen"] += 1
            if not entry["notified"] and entry["seen"] >= 2:
                entry["notified"] = True
                notes.append(f"🔴 {text}")
        elif entry is not None:
            del red[key]
            if entry["notified"]:
                notes.append(f"✅ 恢復：{text}（紅了 {round((now - entry['since']) / 60)} 分鐘）")
    return notes


def patrol_due(ps: dict, now: float, every_s: int) -> bool:
    if every_s <= 0:
        return False
    unconfirmed = any(not e["notified"] for e in ps.get("red", {}).values())
    return now - ps.get("at", 0) >= (PATROL_RECHECK_S if unconfirmed else every_s)


def patrol(state: dict) -> None:
    """外部巡檢：每 patrol_min 分鐘從 mini 這邊跑一次 check（不花 token），變紅／恢復才發 Discord。

    專案自己的告警在它整個掛掉時發不出來（例：告警靠部署在 Vercel 上的程式送，Vercel 掛了就一起斷）；
    這裡從外面跑 projects.json 登記的 check，補上「誰來看著監控」那一塊。"""
    every = int(common.setting("patrol_min") or 0) * 60
    now = time.time()
    from hub import projects
    for key, (python, script) in projects.checks().items():
        ps = state.setdefault("patrol", {}).setdefault(key, {})
        if not patrol_due(ps, now, every):
            continue
        ps["at"] = now
        name = common.projects().get(key, {}).get("name", key)
        try:
            proc = subprocess.run([python, script, "--json"], capture_output=True, text=True,
                                  timeout=150, env={"PATH": common.PATH, "HOME": str(Path.home()),
                                                    "LANG": "en_US.UTF-8"})
            result = json.loads(proc.stdout)
        except Exception as exc:  # noqa: BLE001
            log(f"巡檢 {key} 跑不起來：{type(exc).__name__}: {exc}")
            if not ps.get("broken_notified"):
                ps["broken_notified"] = True
                common.discord_post(f"⚠️ {name} 巡檢跑不起來（{type(exc).__name__}），"
                                    f"網站掛了也不會有人說。看 `~/Library/Logs/alex-hub/supervisor.log`")
            continue
        ps.pop("broken_notified", None)
        if result.get("offline"):
            log(f"巡檢 {key}：網站和 GitHub 都連不上，多半是 mini 自己斷網，這次不判定")
            ps["offline_at"] = now
            continue
        ps["items"], ps["ok_at"] = result["items"], now       # /status 面板顯示上一次的燈號
        notes = patrol_notes(ps, result["items"], now)
        if notes:
            common.discord_post(f"🔍 **{name} 巡檢**\n" + "\n".join(notes) + "\n打 `/check` 看全部")
            log(f"巡檢 {key}：" + "；".join(n.splitlines()[0] for n in notes))


def housekeeping(state: dict) -> None:
    """每分鐘：收 worker、看 watcher 有沒有在跑、到時間就巡檢。任何一項壞掉都不能讓 ensure 整個失敗。"""
    try:
        from hub import workers
        for note, channel in workers.reap():
            common.discord_post(note, channel, ping_owner=common.headline_pings_owner(note))
            log(note.splitlines()[0])
    except Exception as exc:  # noqa: BLE001
        log(f"收 worker 失敗：{type(exc).__name__}: {exc}")
    try:
        from hub import issues
        for line in issues.mark_unreported_failed():     # 沒報告就收掉的 worker：GitHub 當下標 failed，不等 watcher 2 小時
            log(line)
    except Exception as exc:  # noqa: BLE001
        log(f"補標 issue 失敗：{type(exc).__name__}: {exc}")
    from hub import projects
    for key, proj in common.projects().items():
        path = projects.watcher_state_path(proj)
        if not path:
            continue
        last_ok = common.load_json(path, {}).get("last_ok_tick")
        if time.time() - float(state.get("checked_at") or 0) > WATCHER_STALE_S:
            state["watcher_grace_until"] = time.time() + WATCHER_STALE_S
        if time.time() < float(state.get("watcher_grace_until") or 0):
            continue        # supervisor 自己也停了這麼久（mini 關機、剛開機）：給 watcher 同樣長的時間跑起來，不算它的錯
        note = watcher_notice(state, key, last_ok, time.time())
        if note:
            if common.discord_post(note):
                log(note)
            else:
                state.pop(f"watcher_stale_{key}", None)    # 沒發出去：下一分鐘再試
    try:
        patrol(state)
    except Exception as exc:  # noqa: BLE001
        log(f"巡檢失敗：{type(exc).__name__}: {exc}")
    try:
        revived = revive_kept(state, time.time())
        if revived:
            log("一直開著的 session 不在了，開回來：" + "、".join(revived))
        if session_digest(state, time.time()):
            log("發了每天的 session 清單")
    except Exception as exc:  # noqa: BLE001
        log(f"一直開著／session 清單失敗：{type(exc).__name__}: {exc}")
    try:
        if issue_digest(state, time.time()):
            log("發了每天的舊 issue 清單")
    except Exception as exc:  # noqa: BLE001
        log(f"舊 issue 清單失敗：{type(exc).__name__}: {exc}")
    try:
        from hub import user_tmux
        user_tmux.sync_live()
        opened = user_tmux.revive()
        if opened:
            log("owner 自己的 tmux 不在了，開回來：" + "、".join(opened))
    except Exception as exc:  # noqa: BLE001
        log(f"owner 自己的 tmux 開回來失敗：{type(exc).__name__}: {exc}")
    try:
        from hub import threads
        if time.time() - state.get("threads_swept_at", 0) >= threads.SWEEP_EVERY_S:
            state["threads_swept_at"] = time.time()
            hidden = threads.sweep()
            if hidden:
                log("收起討論串：" + "、".join(hidden))
    except Exception as exc:  # noqa: BLE001
        log(f"收討論串失敗：{type(exc).__name__}: {exc}")
    try:
        closed = close_stale_sessions(state, time.time())
        if closed:
            log("3 天沒動，自動收掉（同名 /session new 接回）：" + "、".join(closed))
    except Exception as exc:  # noqa: BLE001
        log(f"收 3 天沒動的 session 失敗：{type(exc).__name__}: {exc}")
    try:
        did = watch_dashboard(state, time.time())
        if did:
            log(did)
            if state.get("dashboard_fails", 0) >= DASHBOARD_FAILS_BEFORE_KICK * 3:   # 重開過還是起不來才吵 owner
                common.discord_post(f"⚠️ {did}；看 `~/Library/Logs/alex-hub/dashboard.log`")
    except Exception as exc:  # noqa: BLE001
        log(f"儀表板看門狗失敗：{type(exc).__name__}: {exc}")
    try:
        note = watch_listeners(state, time.time())
        if note:
            log("對外監聽：" + note.splitlines()[1] if len(note.splitlines()) > 1 else note)
            common.discord_post(note, ping_owner=True)
    except Exception as exc:  # noqa: BLE001
        log(f"對外監聽巡檢失敗：{type(exc).__name__}: {exc}")
    try:
        bound_memory(state)
    except Exception as exc:  # noqa: BLE001
        log(f"記憶體上限檢查失敗：{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 記憶體上限（owner 2026-11-05：「make sure Alex will not have anything that cause memory goes huge as time goes」）
# 全部安靜地做，只寫 log，不發 Discord：停掉 session 和重開 Alex 都不會掉對話。
# ---------------------------------------------------------------------------

ALEX_RSS_LIMIT_MB = 2048            # 正常約 600MB（claude＋MCP），長到三倍多才動手
ALEX_RESTART_IDLE_S = 15 * 60
ALEX_RESTART_EVERY_S = 6 * 3600     # 重開完還是超過（例如對話太大）也不會一直重開
SESSION_STOP_IDLE_S = 6 * 3600      # 具名 session 不會自己結束、每個約 500MB；下一則訊息 deliver() 會 --resume 接回
LOG_TRIM_AT = 5 * 1024 * 1024
LOG_KEEP = 1024 * 1024
TRANSCRIPT_TAIL = 256 * 1024


def process_table() -> list[tuple[int, int, int, str]]:
    """(pid, ppid, rss KB, command)。"""
    out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,rss=,command="], capture_output=True, text=True).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
    return rows


def process_tree(rows: list[tuple[int, int, int, str]], root: int) -> list[tuple[int, int, int, str]]:
    """root 和它所有子孫（純函式）。"""
    children: dict[int, list] = {}
    for row in rows:
        children.setdefault(row[1], []).append(row)
    tree = [row for row in rows if row[0] == root]
    for row in tree:                # 邊走邊長：子孫的子孫也會走到
        tree.extend(children.get(row[0], []))
    return tree


def tree_rss_mb(tree: list[tuple[int, int, int, str]]) -> float:
    return sum(row[2] for row in tree) / 1024


def runs_bash_tool(tree: list[tuple[int, int, int, str]]) -> bool:
    """Claude Code 的 Bash 工具（包括背景指令）都從 shell-snapshots 起；有的話 session 其實還在等結果。"""
    return any("shell-snapshots" in row[3] for row in tree)


def pane_info(name: str) -> tuple[int, int] | None:
    """(pane 的 PID, 畫面最後變動的時間)；tmux session 不在就 None。"""
    proc = tmux("display-message", "-p", "-t", f"{common.tmux_session(name)}:", "#{pane_pid} #{window_activity}")
    parts = proc.stdout.split()
    return (int(parts[0]), int(parts[1])) if proc.returncode == 0 and len(parts) == 2 else None


def should_stop_session(idle_s: float, transcript_idle_s: float, screen: str, busy: bool, bash: bool) -> bool:
    return (min(idle_s, transcript_idle_s) >= SESSION_STOP_IDLE_S
            and screen == "ok" and not busy and not bash)


def should_restart_alex(rss_mb: float, idle_s: float, screen: str, busy: bool, bash: bool, since_last_s: float) -> bool:
    return (rss_mb >= ALEX_RSS_LIMIT_MB and idle_s >= ALEX_RESTART_IDLE_S
            and screen == "ok" and not busy and not bash and since_last_s >= ALEX_RESTART_EVERY_S)


def last_activity(path: Path | None) -> float:
    """對話最後真的有動靜的時間。不能只看檔案 mtime：閒著的 Claude Code 也會一直往檔案補中繼資料
    （沒有 timestamp 的行），2026-11-05 實測閒了 24 小時的 session，mtime 還是 20 分鐘前。
    背景 subagent 寫在旁邊的資料夾，一起算。判斷不了就退回 mtime：寧可不收。"""
    if not path:
        return 0
    try:
        mtime = path.stat().st_mtime
        with open(path, "rb") as fh:
            fh.seek(max(0, path.stat().st_size - TRANSCRIPT_TAIL))
            chunk = fh.read()
        side = path.with_suffix("")
        sidecars = [f.stat().st_mtime for f in side.rglob("*.jsonl")] if side.is_dir() else []
    except OSError:
        return 0
    latest = mtime
    for line in reversed(chunk.splitlines()):
        try:
            stamp = json.loads(line).get("timestamp")
            if stamp:
                latest = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                break
        except (ValueError, AttributeError):    # 切在半行、或不是物件
            continue
    return max([latest, *sidecars])


def stop_idle_sessions(rows: list[tuple[int, int, int, str]], now: float) -> list[str]:
    """停掉閒太久的具名 session：只關 tmux，登記還是開著（面板顯示「沒開（下一則訊息會接回）」）。"""
    from hub import named, session_ctl
    stopped = []
    for entry in list(named.load().values()):
        if entry.get("state") != named.ACTIVE or entry.get("keep"):     # 一直開著（keep）：owner 自己選的，不收
            continue
        name = named.tmux_name(entry["name"])
        info = pane_info(name)
        if not info:
            continue
        pid, activity = info
        idle = now - activity
        if idle < SESSION_STOP_IDLE_S:                  # 大多數情況到這裡就結束，不用每分鐘讀對話、抓畫面
            continue
        quiet = now - last_activity(named.transcript(entry))
        if quiet < SESSION_STOP_IDLE_S:
            continue
        if should_stop_session(idle, quiet, screen_state(pane_text(40, name)), session_ctl.busy(name),
                               runs_bash_tool(process_tree(rows, pid))):
            tmux("kill-session", "-t", common.tmux_session(name))
            common.append_event({"ts": common.now_taipei(), "source": "named", "kind": "session_idle_stop",
                                 "title": entry["name"], "meta": {"idle_hours": round(idle / 3600, 1)}})
            stopped.append(entry["name"])
    return stopped


SESSION_CLOSE_IDLE_S = 3 * 86400   # owner 2026-12-03：具名 session 3 天沒動就收掉（keep 的不收）
SESSION_CLOSE_EVERY_S = 3600


def close_stale_sessions(state: dict, now: float, rows: list | None = None) -> list[str]:
    """3 天沒動靜的具名 session 收掉：跟 /session end 一樣（named.end：關 tmux、登記成結束、對話留著，
    同名 /session new 接回），再把討論串藏起來、每天清單那一列劃掉。設了 keep 的不收；還在等 owner 的（審稿卡、按鈕）不收；
    tmux 還開著就要畫面也 3 天沒動、沒在跑、沒有背景指令。每小時看一次，安靜地做（只寫 log 和事件）。"""
    from hub import named, session_ctl, threads
    if now - state.get("sessions_closed_at", 0) < SESSION_CLOSE_EVERY_S:
        return []
    state["sessions_closed_at"] = now
    closed = []
    for entry in list(named.load().values()):
        if entry.get("state") != named.ACTIVE or entry.get("keep"):
            continue
        name = entry["name"]
        last = max(last_activity(named.transcript(entry)), float(entry.get("started_at") or 0),
                   float(entry.get("created_at") or 0))
        if now - last < SESSION_CLOSE_IDLE_S:
            continue
        tmux_name = named.tmux_name(name)
        info = pane_info(tmux_name)
        if info:                                         # tmux 還開著（keep 以外閒 6 小時本來就會關，多半是剛被訊息接回過）
            pid, activity = info
            if now - activity < SESSION_CLOSE_IDLE_S:
                continue
            rows = process_table() if rows is None else rows
            if not should_stop_session(now - activity, now - last, screen_state(pane_text(40, tmux_name)),
                                       session_ctl.busy(tmux_name), runs_bash_tool(process_tree(rows, pid))):
                continue
        if entry.get("channel_id") and threads.waiting_on_owner(entry["channel_id"]):
            continue
        try:
            done = named.end(name, named.generation(entry))
        except named.SessionError:                       # 這之間被重開過：下一輪再看
            continue
        if not done:
            continue
        try:
            threads.hide_ended(name)
            named.strike_digest(name, f"`{name}` 3 天沒動，自動收了")
        except Exception as exc:  # noqa: BLE001
            log(f"{name} 收了，但藏討論串失敗：{type(exc).__name__}: {exc}")
        common.append_event({"ts": common.now_taipei(), "source": "named", "kind": "session_auto_closed",
                             "title": name, "meta": {"idle_days": round((now - last) / 86400, 1)}})
        closed.append(name)
    return closed


DASHBOARD_FAILS_BEFORE_KICK = 3     # 每分鐘看一次，連 3 次沒回應才重開（reload 中間會斷幾秒）
DASHBOARD_KICK_EVERY_S = 10 * 60


def dashboard_ok() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{common.DASHBOARD_PORT}/healthz", timeout=5) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def watch_dashboard(state: dict, now: float, ok: bool | None = None) -> str | None:
    """看門狗：launchd 的 KeepAlive 只管「行程不在」，行程在但卡住（不回應）它不會管。
    連 3 分鐘 /healthz 沒回應 → kickstart -k；launchd 裡根本沒有這個 job（被 bootout）→ 照 plist 載回去。
    10 分鐘最多動一次。回傳做了什麼（沒做回 None）。"""
    ok = dashboard_ok() if ok is None else ok
    if ok:
        state.pop("dashboard_fails", None)
        return None
    fails = state["dashboard_fails"] = int(state.get("dashboard_fails") or 0) + 1
    if fails < DASHBOARD_FAILS_BEFORE_KICK or now - state.get("dashboard_kicked_at", 0) < DASHBOARD_KICK_EVERY_S:
        return None
    state["dashboard_kicked_at"] = now
    domain = f"gui/{os.getuid()}"
    if _launchctl("print", f"{domain}/{DASHBOARD_LABEL}") != 0:
        plist = Path.home() / "Library" / "LaunchAgents" / f"{DASHBOARD_LABEL}.plist"
        if not plist.exists():
            return "儀表板沒有在 launchd 裡，plist 也不見了（跑 supervisor.py install）"
        rc = _launchctl("bootstrap", domain, str(plist))
        return f"儀表板不在 launchd 裡，載回去{'了' if rc == 0 else '失敗'}"
    rc = _launchctl("kickstart", "-k", f"{domain}/{DASHBOARD_LABEL}")
    return f"儀表板 {fails} 分鐘沒回應，重開{'了' if rc == 0 else '失敗'}"


# ---------------------------------------------------------------------------
# 對外監聽巡檢（2026-12-03 第三批：某個專案的預覽伺服器 python -m http.server 聽在所有介面，防火牆關著，
# 整個 repo 連 .env 都對 en0 那個網路開了 6 天）。有程式聽在 loopback 和 Tailscale 以外的地址就講一次。
# ---------------------------------------------------------------------------
LISTEN_EVERY_S = 3600
LISTEN_IGNORE = frozenset({"ControlCe", "ControlCenter", "rapportd", "sharingd", "launchd", "AirPlayXPCHelper"})


def parse_listeners(lsof_out: str) -> list[dict]:
    """`lsof -nP -iTCP -sTCP:LISTEN -F pcn` → [{"pid", "cmd", "addr", "port"}]（純函式）。"""
    out, pid, cmd = [], 0, ""
    for line in lsof_out.splitlines():
        tag, val = line[:1], line[1:]
        if tag == "p":
            pid = int(val) if val.isdigit() else 0
        elif tag == "c":
            cmd = val
        elif tag == "n" and ":" in val:
            addr, _, port = val.rpartition(":")
            out.append({"pid": pid, "cmd": cmd, "addr": addr.strip("[]"), "port": port})
    return out


def exposed(listeners: list[dict], tailscale_ips: set[str], ignore=LISTEN_IGNORE) -> list[dict]:
    """聽在 loopback、自己的 Tailscale IP 以外（* 或 LAN 位址）的。系統自己的服務（AirPlay 之類）不算。"""
    safe = {"127.0.0.1", "::1", "localhost", *tailscale_ips}
    return [x for x in listeners if x["addr"] not in safe and x["cmd"] not in ignore]


def _lsof() -> str | None:
    try:
        return subprocess.run(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"],
                              capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _tailscale_ips() -> set[str]:
    try:
        proc = subprocess.run([TAILSCALE_BIN, "ip"], capture_output=True, text=True, timeout=5,
                              env=dict(os.environ, SHLVL="1"))
        return {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}
    except (OSError, subprocess.SubprocessError):
        return set()


def watch_listeners(state: dict, now: float, lsof_out: str | None = None, ts_ips: set[str] | None = None) -> str | None:
    """每小時看一次。新冒出來的對外監聽（同一個 pid＋port 只講一次）回傳要發的訊息；沒有回 None。"""
    if lsof_out is None:
        if now - state.get("listen_checked_at", 0) < LISTEN_EVERY_S:
            return None
        state["listen_checked_at"] = now
        lsof_out = _lsof()
        if lsof_out is None:
            return None
    found = exposed(parse_listeners(lsof_out), _tailscale_ips() if ts_ips is None else ts_ips)
    seen = set(state.get("listen_seen") or [])
    keys = {f"{x['pid']}:{x['port']}" for x in found}
    new = [x for x in found if f"{x['pid']}:{x['port']}" not in seen]
    state["listen_seen"] = sorted(keys)                 # 關掉的就忘掉：之後同一個 pid＋port 再開會再講
    if not new:
        return None
    rows = "\n".join(f"- `{x['cmd']}` pid {x['pid']} 聽在 `{x['addr']}:{x['port']}`" for x in new[:10])
    return (f"{common.owner_mention()}有程式聽在所有網路介面（不只 127.0.0.1／Tailscale），同網路的人連得到：\n{rows}\n"
            "預覽伺服器請改綁 127.0.0.1 或這台的 Tailscale IP（`tailscale ip -4` 查），用完關掉。"
            "要留著就不用理，同一個不會再講")


KEEP_REVIVE_EVERY_S = 10 * 60      # keep 的一開就掛：不要每分鐘一直重開


def revive_kept(state: dict, now: float) -> list[str]:
    """一直開著（keep）的 session，tmux 不在（mini 重開、掛了）就開回來（--resume 接回同一段對話）。
    不等輸入框：supervisor 每分鐘跑一次，不能卡 45 秒。"""
    from hub import named
    tried = state.setdefault("kept_revived_at", {})
    revived = []
    for entry in list(named.load().values()):
        name = entry.get("name", "")
        if entry.get("state") != named.ACTIVE or not entry.get("keep") or named._alive(named.tmux_name(name)):
            continue
        if now - tried.get(name, 0) < KEEP_REVIVE_EVERY_S:
            continue
        tried[name] = now
        try:
            if named.ensure_running(entry):
                revived.append(name)
        except Exception as exc:  # noqa: BLE001
            log(f"一直開著的 {name} 開不回來：{type(exc).__name__}: {exc}")
    for name in [n for n in tried if now - tried[n] >= 24 * 3600]:
        tried.pop(name)
    return revived


def digest_due(state: dict, when: datetime, hour) -> bool:
    """每天一次，台北時間到了 hour 之後。hour 是 None＝關掉。"""
    return hour is not None and when.hour >= int(hour) and state.get("session_digest_date") != when.date().isoformat()


def issue_digest(state: dict, now: float) -> bool:
    """每天跟 session 清單同一個小時：列出處理完很久還開著的 issue，附關掉／不再追／重跑／晚點再問（hubd 接）。"""
    from hub import issues
    when = datetime.fromtimestamp(now, common.TZ_TAIPEI)
    hour = common.setting("session_digest_hour")
    if hour is None or when.hour < int(hour) or state.get("issue_digest_date") == when.date().isoformat():
        return False
    state["issue_digest_date"] = when.date().isoformat()       # 先記：發失敗也不要每分鐘重試洗版
    return issues.send_digest(now)


def session_digest(state: dict, now: float) -> bool:
    """每天在 Alex 頻道列出還開著、沒設 keep 的 session，附「一直開著」「結束」按鈕（hubd 接）。發了回傳 True。"""
    from hub import named
    when = datetime.fromtimestamp(now, common.TZ_TAIPEI)
    if not digest_due(state, when, common.setting("session_digest_hour")):
        return False
    state["session_digest_date"] = when.date().isoformat()     # 先記：發失敗也不要每分鐘重試洗版
    rows = []
    for e in named.load().values():
        if e.get("state") == named.ACTIVE:
            last = last_activity(named.transcript(e))
            rows.append((e, now - last if last else None, named._alive(named.tmux_name(e["name"]))))
    owner = common.owner_discord_id()
    built = named.digest(rows, f"<@{owner}>" if owner else "")
    if not built:
        return False
    text, components = built
    sent = common.discord_post(text, components=components, ping_owner=True)
    if sent:
        named.remember_digest(common.config().get("notify_channel_id"), sent)   # 之後在別處結束的要回來劃掉
    return bool(sent)


def trim_tail(path: Path, limit: int = LOG_TRIM_AT, keep: int = LOG_KEEP) -> bool:
    """太大就原地只留尾巴。不能換檔：launchd 開著 log，換了它還是寫舊的那個（wb 重寫不換 inode）。"""
    try:
        if path.stat().st_size <= limit:
            return False
        with open(path, "rb") as fh:
            fh.seek(-keep, os.SEEK_END)
            tail = fh.read()
        with open(path, "wb") as fh:
            fh.write(tail[tail.find(b"\n") + 1:])
        return True
    except OSError:
        return False


def trim_logs() -> None:
    for path in [*common.LOG_DIR.glob("*.log"), common.EVENTS_FILE]:
        if trim_tail(path):
            log(f"{path.name} 太大，只留最後 {LOG_KEEP // (1024 * 1024)}MB")


def bound_memory(state: dict, now: float | None = None) -> None:
    from hub import session_ctl
    now = time.time() if now is None else now
    trim_logs()
    rows = process_table()
    stopped = stop_idle_sessions(rows, now)
    if stopped:
        log("閒太久，先停掉（下一則訊息會接回）：" + "、".join(stopped))
    info = pane_info(common.TMUX_SESSION)
    if not info:
        return
    pid, activity = info
    tree = process_tree(rows, pid)
    rss = tree_rss_mb(tree)
    if rss < ALEX_RSS_LIMIT_MB:
        return
    since_last = now - state.get("alex_memory_restart_at", 0)
    if should_restart_alex(rss, now - activity, screen_state(pane_text(40)), session_ctl.busy(),
                           runs_bash_tool(tree), since_last):
        log(f"Alex 用了 {rss:.0f}MB 又閒著，重開（--continue 接回對話）")
        stop()
        start()
        fresh = load_state()            # ensure() 最後會存回去：只拿 start() 剛寫的兩個欄位，別的不要蓋回舊值
        state["started_at"], state["restarts"] = fresh.get("started_at"), fresh.get("restarts") or []
        state["alex_memory_restart_at"] = now


# ---------------------------------------------------------------------------
# Alex 的 Discord plugin（2026-11-18 連三次：開機時網路還沒好，plugin 登入失敗就結束、Claude Code 不會重開它，
# Alex 一天多收不到 Discord，面板卻是綠的）。bin/alex-session 會先等 discord.com 查得到；這裡是第二道：
# Alex 開好兩分鐘後 plugin 還不在，就趁它閒著重開（10 分鐘最多一次），漏掉的從 plugin 最後還在的時候補送。
# ---------------------------------------------------------------------------

DISCORD_PLUGIN_MARK = "/claude-plugins-official/discord/"
DISCORD_GRACE_S = 120               # claude 本身開了這麼久（不是 alex-session 等網路的時間）plugin 還不在才算
DISCORD_RESTART_EVERY_S = 600
DISCORD_MISSING_ROUNDS = 2          # 連兩輪（兩分鐘）都不在才動手
DISCORD_MAX_RESTARTS = 3            # 連重開三次還是起不來（token 失效、Discord 掛了…）：停手、要人看


def discord_plugin_running(rows: list[tuple[int, int, int, str]], root: int | None) -> bool:
    """純函式（有測試）：root（Alex 的 claude）底下有沒有 Discord plugin 的程式。"""
    return bool(root) and any(DISCORD_PLUGIN_MARK in row[3] for row in process_tree(rows, root))


STRAY_NOTE_EVERY_S = 24 * 3600


def _terminate(pid: int) -> bool:
    """SIGTERM（測試一律換掉這個：conftest）。"""
    try:
        os.kill(pid, 15)
        return True
    except OSError:
        return False


def stray_discord_plugins(rows: list[tuple[int, int, int, str]], root: int | None) -> list[tuple[int, int, int, str]]:
    """純函式（有測試）：不在 Alex（root）底下的 Discord plugin，連它的子孫（`bun run --cwd …/discord/…` 底下的
    `bun server.ts` 才是連 Discord 的那支，命令列沒有路徑）。

    只有 Alex 該連 Discord：worker、具名 session 都是 --strict-mcp-config，settings 也把 discord 關了。可是 mini 上的
    Cursor 會把 ~/.claude/plugins 的 plugin 照開（2026-11-22 抓到一支 0.0.5 從 11/19 連著）：同一個 bot 多一條連線，
    owner 在 #alex 的每一句它都加 👀（hubd 就看不出請求回覆有沒有 session 收到），回覆請求的過濾也沒補在它身上。
    root 不知道、或不在這份行程表裡（Alex 在換）就什麼都不算：不能誤殺 Alex 自己那支。"""
    if not root or not any(row[0] == root for row in rows):
        return []
    mine = {row[0] for row in process_tree(rows, root)}
    out: dict[int, tuple] = {}
    for row in rows:
        if DISCORD_PLUGIN_MARK in row[3] and row[0] not in mine:
            for r in process_tree(rows, row[0]):
                out.setdefault(r[0], r)
    return list(out.values())


def stop_stray_discord(state: dict, rows: list[tuple[int, int, int, str]], root: int | None, now: float) -> list[int]:
    """把 stray_discord_plugins 收掉（SIGTERM），一天在 Discord 講一次是誰開的。回傳收掉的 pid。

    連兩輪（supervisor 一分鐘一輪）都是同一支 Alex、同一個 pid 都不在 Alex 底下才收：Alex 剛好在重開時，
    這一輪拿到的 pid 跟行程表可能不是同一個時間點，新 Alex 的 plugin 會看起來不在它底下（資安審查 2026-11-22）。
    Cursor 那種一開好幾天，晚一分鐘收沒差。"""
    # 認的是命令列有 plugin 路徑的那支（`bun run --cwd …/discord/…`）；確認了就收它現在的整棵：
    # 第一輪 `bun server.ts` 可能還沒開，只比 pid 會漏掉它，外層收掉後它沒有路徑、以後就認不出來（資安審查）
    marks = [r[0] for r in stray_discord_plugins(rows, root) if DISCORD_PLUGIN_MARK in r[3]]
    seen = state.get("stray_discord_seen") or {}
    before = set(seen.get("pids") or []) if seen.get("root") == root else set()
    state["stray_discord_seen"] = {"root": root, "pids": marks}
    strays: dict[int, tuple] = {}
    for pid in marks:
        if pid in before:
            for r in process_tree(rows, pid):
                strays.setdefault(r[0], r)
    strays = list(reversed(list(strays.values())))       # 子孫先收
    if not strays:
        return []
    parents = {row[0]: row[3] for row in rows}
    who = sorted({parents.get(r[1], "?")[:60] for r in strays if DISCORD_PLUGIN_MARK in r[3]})
    killed = [r[0] for r in strays if _terminate(r[0])]
    if killed:
        log(f"收掉不是 Alex 的 Discord plugin：{killed}（開它的：{'、'.join(who)}）")
        noted = state.get("stray_discord_noted_at")
        if noted is None or now - float(noted) > STRAY_NOTE_EVERY_S:
            state["stray_discord_noted_at"] = now
            common.discord_post(f"🔌 收掉一支不是 Alex 的 Discord plugin（開它的：`{'、'.join(who)}`）："
                                "同一個 bot 多一條連線會在你每句加 👀、回覆請求的過濾也不在它身上。"
                                "mini 上的 Cursor 會照開 ~/.claude/plugins 的 plugin，沒在用就關掉它（一天只講一次）")
    return killed


def discord_action(state: dict, ok: bool, now: float, claude_age_s: float, busy: bool, bash: bool) -> str:
    """純函式（有測試）。回傳 "ok"／"wait"／"restart"／"give_up"，順便更新 state 的計數。"""
    if ok:
        state["discord_ok_at"] = now
        for key in ("discord_missing", "discord_restarts", "discord_down_notified", "discord_gave_up"):
            state.pop(key, None)
        return "ok"
    if claude_age_s < DISCORD_GRACE_S:
        state.pop("discord_missing", None)      # 新的一支 claude：上一支的計數不算
        return "wait"
    state["discord_missing"] = int(state.get("discord_missing") or 0) + 1
    if state["discord_missing"] < DISCORD_MISSING_ROUNDS or busy or bash:
        return "wait"
    if now - float(state.get("discord_restart_at") or 0) < DISCORD_RESTART_EVERY_S:
        return "wait"
    if int(state.get("discord_restarts") or 0) >= DISCORD_MAX_RESTARTS:
        return "wait" if state.get("discord_gave_up") else "give_up"
    return "restart"


def _process_age_s(pid: int) -> float:
    out = subprocess.run(["/bin/ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    total = 0.0                                     # [[dd-]hh:]mm:ss
    days, _, rest = out.partition("-") if "-" in out else ("0", "", out)
    try:
        for part in rest.split(":"):
            total = total * 60 + int(part)
        return int(days) * 86400 + total
    except ValueError:
        return 0.0


def alex_claude_pid() -> int | None:
    """Alex 的 claude 本身（不是 alex-session 那個 bash）；還在等網路、還沒開 claude 就 None。"""
    proc = tmux("list-panes", "-t", common.TMUX_SESSION, "-F", "#{pane_pid}")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    kids = subprocess.run(["pgrep", "-a", "-P", proc.stdout.split()[0], "-f", "claude"], capture_output=True, text=True)
    pids = kids.stdout.split()
    return int(pids[0]) if pids else None


def _restart_alex_quietly(state: dict) -> None:
    """重開 Alex，但不算進 restarts（那是「Alex 自己一直掛」的計數），也不蓋掉這一輪別的欄位。"""
    before = time.time()
    stop()
    start()
    fresh = load_state()
    state["started_at"] = fresh.get("started_at")
    state["restarts"] = [t for t in fresh.get("restarts") or [] if t < before]   # 只拿掉這次 start() 加的


def check_discord(state: dict, now: float) -> bool:
    """看 Alex 的 Discord plugin；不在就重開 Alex。回傳這次有沒有重開。
    順便記下 Alex 現在用的 session id（bin/alex-session 下次用它接回，不靠 --continue 猜）。"""
    from hub import session_ctl
    pid = alex_claude_pid()
    if not pid:
        return False                       # 還在等網路（或剛好在換）：不判定
    sid = claude_live.live_session_id(pid, common.SESSION_DIR)
    if sid:
        state["alex_session_id"] = sid
    rows = process_table()
    stop_stray_discord(state, rows, pid, now)
    ok = discord_plugin_running(rows, pid)
    state["discord_ok"] = ok
    started = float(state.get("started_at") or 0)
    if state.get("discord_pid") != pid:         # 換了一支 claude：上一支的計數不算
        state["discord_pid"] = pid
        state.pop("discord_missing", None)
    action = discord_action(state, ok, now, _process_age_s(pid), session_ctl.busy(),
                            runs_bash_tool(process_tree(rows, pid)))
    if action == "give_up":
        state["discord_gave_up"] = True
        log(f"Alex 的 Discord plugin 重開 {DISCORD_MAX_RESTARTS} 次還是起不來，停手")
        common.discord_post(f"{common.owner_mention()}Alex 的 Discord plugin 重開 {DISCORD_MAX_RESTARTS} 次還是起不來，"
                            "先停手（Discord 掛了、bot token 失效、plugin 被停用都有可能）。"
                            f"看 `~/Library/Caches/claude-cli-nodejs/{common.transcript_dir(common.SESSION_DIR).name}"
                            "/mcp-logs-plugin-discord-discord/`",
                            ping_owner=True)
        return False
    if action != "restart":
        return False
    last_ok = float(state.get("discord_ok_at") or 0)
    down_since = last_ok if last_ok > started else started
    log("Alex 的 Discord plugin 不在了（多半是開機時網路還沒好、登入失敗就結束），重開 Alex")
    _restart_alex_quietly(state)
    state["discord_restart_at"] = now
    state["discord_restarts"] = int(state.get("discord_restarts") or 0) + 1
    state["discord_missing"] = 0
    state["missed_from"] = min(down_since, float(state.get("missed_from") or down_since))
    if not state.get("discord_down_notified"):
        state["discord_down_notified"] = bool(common.discord_post(
            f"Alex 的 Discord plugin 斷了（{datetime.fromtimestamp(down_since, common.TZ_TAIPEI):%m-%d %H:%M} 之後收不到 Discord），"
            "已重開 Alex；這段時間你在 Alex 頻道打的，開好後會補送給它。"))
    return True


# ---------------------------------------------------------------------------
# Alex 自己要求重開（owner 2026-11-20：「技術上你也可以自己重開吧」→「ok」）。
# 例如改了 alex_events 用到的程式：hubd 重載了，Alex 自己的 MCP 還載著舊版，要重開才生效。
# Alex 跑 `supervisor.py restart-me --why … --then …` 只是留一張單；這裡等它這一輪做完、閒著才重開
# （在一輪中間砍掉，做到一半的事和回覆都會斷），#alex 貼一行，開好後把 --then 經 alex_events 交回給它。
# ---------------------------------------------------------------------------

SELF_RESTART_NAME = "alex_self_restart.json"
SELF_RESTART_SETTLE_S = 20         # 畫面靜了這麼久才動手：最後一則回覆一定送出去了
SELF_RESTART_EXPIRE_S = 2 * 3600    # 一直沒閒下來：取消，不要隔天突然重開
SELF_RESTART_MIN_GAP_S = 10 * 60    # 防止重開完又要求重開，一直轉
SELF_RESTART_MAX_PER_H = 3
THEN_READY_S = 30                   # claude 開了這麼久、閒著，才把待辦交回去
THEN_GIVE_UP_S = 30 * 60


def self_restart_file() -> Path:
    return common.STATE_DIR / SELF_RESTART_NAME     # 每次現算：測試換掉 STATE_DIR 就跟著換


def self_restart_refusal(history: list[float], now: float) -> str | None:
    """純函式：最近重開太多次就不收單，回傳理由。"""
    recent = [t for t in history if now - t < 3600]
    if recent and now - max(recent) < SELF_RESTART_MIN_GAP_S:
        return f"{int((now - max(recent)) / 60)} 分鐘前才自己重開過，{SELF_RESTART_MIN_GAP_S // 60} 分鐘內不再重開"
    if len(recent) >= SELF_RESTART_MAX_PER_H:
        return f"一小時內已經自己重開 {len(recent)} 次，先停手，請 owner 看"
    return None


def request_self_restart(why: str, then: str = "", now: float | None = None) -> str:
    """restart-me 指令：留單，回傳給 Alex 看的一句話。被拒絕就丟 ValueError。"""
    now = time.time() if now is None else now
    why = " ".join((why or "").split())[:200]
    if not why:
        raise ValueError("要給 --why（一句話：為什麼要重開）")
    refusal = self_restart_refusal(load_state().get("alex_self_restarts") or [], now)
    if refusal:
        raise ValueError(refusal)
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = self_restart_file().with_suffix(".tmp")
    tmp.write_text(json.dumps({"requested_at": now, "why": why, "then": (then or "").strip()[:1500]},
                              ensure_ascii=False), encoding="utf-8")
    tmp.replace(self_restart_file())
    return ("收到：這一輪結束、閒著之後 supervisor 會重開你（--resume 接回這段對話，一分鐘檢查一次），"
            "#alex 會貼一行" + ("；開好後 --then 那句會用 alex_events 送給你" if then.strip() else "") + "。現在就結束這一輪")


def self_restart_action(req: dict, now: float, busy: bool, bash: bool, quiet_s: float) -> str:
    """純函式：留的單現在怎麼辦。"wait"／"restart"／"expire"。"""
    age = now - float(req.get("requested_at") or 0)
    if age > SELF_RESTART_EXPIRE_S:
        return "expire"
    if busy or bash or age < SELF_RESTART_SETTLE_S or quiet_s < SELF_RESTART_SETTLE_S:
        return "wait"
    return "restart"


def self_restart(state: dict, now: float) -> bool:
    """有單就看 Alex 閒了沒，閒了就重開。回傳這次有沒有重開。"""
    from hub import session_ctl
    req = common.load_json(self_restart_file(), None)
    if not isinstance(req, dict):
        return False
    if float(state.get("started_at") or 0) > float(req.get("requested_at") or 0):
        self_restart_file().unlink(missing_ok=True)       # 留單之後已經因為別的原因（記憶體、Discord、/restart）重開過了
        if req.get("then"):
            state["self_restart_then"] = {"at": now, "why": req.get("why") or "沒寫原因", "then": req["then"]}
        log(f"Alex 要求重開，但之後已經重開過了，不再重開：{req.get('why')}")
        return False
    info = pane_info(common.TMUX_SESSION)
    if not info:
        return False
    pid, activity = info
    action = self_restart_action(req, now, session_ctl.busy(), runs_bash_tool(process_tree(process_table(), pid)),
                                 now - activity)
    if action == "wait":
        return False
    self_restart_file().unlink(missing_ok=True)
    why = req.get("why") or "沒寫原因"
    if action == "expire":
        log(f"Alex 要求的重開等了 {SELF_RESTART_EXPIRE_S // 3600} 小時都沒等到它閒下來，取消：{why}")
        common.discord_post(f"Alex 要求的重開（{why}）等了 {SELF_RESTART_EXPIRE_S // 3600} 小時都沒等到它閒下來"
                            "（一直在跑或有背景指令），取消了；它要的話會再要求一次。")
        try:
            send(f"你要求的重開（{why}）等了 {SELF_RESTART_EXPIRE_S // 3600} 小時都沒等到你閒下來，取消了。"
                 f"還需要的話結束背景指令、再跑一次 restart-me。原本重開後要做的：{req.get('then') or '（沒寫）'}",
                 source="supervisor")
        except Exception:  # noqa: BLE001
            pass
        return False
    log(f"Alex 要求重開：{why}")
    _restart_alex_quietly(state)
    state["alex_self_restarts"] = [t for t in state.get("alex_self_restarts") or [] if now - t < 3600] + [now]
    if req.get("then"):
        state["self_restart_then"] = {"at": now, "why": why, "then": req["then"]}
    common.discord_post(f"Alex 照自己的要求重開了（{why}），接回同一段對話。")
    return True


def deliver_then(state: dict, now: float) -> bool:
    """自己重開之前交代的下一步：Alex 開好、閒著就經 alex_events 交回給它。"""
    from hub import session_ctl
    todo = state.get("self_restart_then")
    if not isinstance(todo, dict):
        return False
    if now - float(todo.get("at") or 0) > THEN_GIVE_UP_S:
        state.pop("self_restart_then", None)
        log(f"重開後 {THEN_GIVE_UP_S // 60} 分鐘都沒能把待辦交回給 Alex，放棄：{todo.get('then', '')[:80]}")
        return False
    if now - float(state.get("started_at") or 0) < THEN_READY_S or session_ctl.busy():
        return False
    send(f"你剛才要求的重開完成了（原因：{todo.get('why')}），這是你重開前交代的下一步，照著做完在 #alex 回報：\n"
         f"{todo['then']}", source="supervisor")
    state.pop("self_restart_then", None)
    return True


def alex_resume_id() -> str:
    """bin/alex-session 用：上次記下的 Alex session id，順著續寫找最新那份；對話檔不在就空字串（改用 --continue）。"""
    sid = load_state().get("alex_session_id")
    if not (isinstance(sid, str) and claude_live.UUID_RE.match(sid)):
        return ""
    folder = common.transcript_dir(common.SESSION_DIR)
    if not (folder / f"{sid}.jsonl").exists():
        return ""
    return claude_live.latest_leaf(folder, sid)


def claude_pid() -> int | None:
    proc = tmux("list-panes", "-t", common.TMUX_SESSION, "-F", "#{pane_pid}")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    shell_pid = proc.stdout.split()[0]
    kids = subprocess.run(["pgrep", "-a", "-P", shell_pid, "-f", "claude"], capture_output=True, text=True)
    pids = kids.stdout.split()
    return int(pids[0]) if pids else int(shell_pid)


def status() -> dict:
    state = load_state()
    is_alive = alive()
    text = pane_text(60) if is_alive else ""
    started = state.get("started_at")
    return {
        "alive": is_alive,
        "pid": claude_pid() if is_alive else None,
        "uptime_min": round((time.time() - started) / 60) if (is_alive and started) else None,
        "screen": screen_state(text) if is_alive else "down",
        "channel": channel_health(),
        "discord": discord_plugin_running(process_table(), alex_claude_pid()) if is_alive else False,
        "restarts_30m": len([t for t in state.get("restarts", []) if time.time() - t < 1800]),
        "checked_at": state.get("checked_at"),
        "pane": text,
    }


def send(text: str, source: str = "manual") -> dict:
    req = urllib.request.Request(
        f"http://{common.EVENT_HOST}:{common.EVENT_PORT}/event",
        data=json.dumps({"source": source, "title": text[:60], "text": text,
                         "meta": {"kind": "message"}}).encode(),
        headers={"X-Alex-Token": common.event_token(), "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def _launchctl(*argv: str) -> int:
    return subprocess.run(["launchctl", *argv], capture_output=True).returncode


def _agent_plist(label: str, args: list[str], *, interval: int | None, keepalive: bool) -> dict:
    common.LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = str(common.LOG_DIR / f"{label.rsplit('.', 1)[-1]}.log")
    plist = {
        "Label": label,
        "ProgramArguments": args,
        "WorkingDirectory": str(common.HUB_DIR),
        "RunAtLoad": True,
        # supervisor 開的 tmux server 要活過這一次 launchd job
        "AbandonProcessGroup": True,
        "EnvironmentVariables": {"PATH": common.PATH, "LANG": "en_US.UTF-8", "PYTHONUTF8": "1"},
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
    if interval:
        plist["StartInterval"] = interval
    if keepalive:
        plist["KeepAlive"] = True
        plist["ThrottleInterval"] = 10
    return plist


def install() -> int:
    agents = {
        SUPERVISOR_LABEL: _agent_plist(SUPERVISOR_LABEL, [str(PYTHON), str(Path(__file__).resolve()), "ensure"],
                                       interval=60, keepalive=False),
        DASHBOARD_LABEL: _agent_plist(DASHBOARD_LABEL, [str(PYTHON), str(common.HUB_DIR / "hub" / "dashboard.py")],
                                      interval=None, keepalive=True),
        HUBD_LABEL: _agent_plist(HUBD_LABEL, [str(PYTHON), str(common.HUB_DIR / "hub" / "hubd.py")],
                                 interval=None, keepalive=True),
    }
    domain = f"gui/{os.getuid()}"
    for label, plist in agents.items():
        target = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(plistlib.dumps(plist))
        _launchctl("bootout", f"{domain}/{label}")
        if _launchctl("bootstrap", domain, str(target)) != 0:
            print(f"❌ {label} 載入失敗（plist 在 {target}）")
            return 1
        print(f"✅ {label}")
    return 0


def uninstall() -> int:
    for label in (SUPERVISOR_LABEL, DASHBOARD_LABEL, HUBD_LABEL):
        _launchctl("bootout", f"gui/{os.getuid()}/{label}")
        target = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        if target.exists():
            target.unlink()
        print(f"已移除 {label}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Alex 常駐 session 的看門狗")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("ensure", "start", "stop", "restart", "install", "uninstall", "resume-id"):
        sub.add_parser(name)
    p_status = sub.add_parser("status")
    p_status.add_argument("--json", action="store_true")
    p_send = sub.add_parser("send")
    p_send.add_argument("text")
    p_me = sub.add_parser("restart-me", help="Alex 自己用：這一輪結束、閒著之後重開（接回對話）")
    p_me.add_argument("--why", required=True)
    p_me.add_argument("--then", default="", help="重開好之後要接著做的事（經 alex_events 交回給 Alex）")
    args = ap.parse_args()

    if args.cmd == "restart-me":
        try:
            print(request_self_restart(args.why, args.then))
        except ValueError as exc:
            print(f"沒收單：{exc}")
            return 1
        return 0

    if args.cmd == "ensure":
        return ensure()
    if args.cmd == "start":
        start()
        return 0
    if args.cmd == "stop":
        stop()
        return 0
    if args.cmd == "restart":
        stop()
        time.sleep(1)
        start()
        return 0
    if args.cmd == "status":
        st = status()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=1))
        else:
            pane = st.pop("pane")
            print(json.dumps(st, ensure_ascii=False, indent=1))
            print("\n".join(pane.splitlines()[-15:]))
        return 0
    if args.cmd == "send":
        print(send(args.text))
        return 0
    if args.cmd == "resume-id":
        print(alex_resume_id())
        return 0
    if args.cmd == "install":
        return install()
    if args.cmd == "uninstall":
        return uninstall()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
