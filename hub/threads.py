#!/usr/bin/env python3
"""Alex 整理 #status 底下的討論串（owner 2026-11-05：只留值得他看的）。

「藏」＝Discord 的封存：從側欄消失、歷史都在、有新訊息會自己浮回來。不刪任何東西。
還在等 owner 的不准藏（任何還有按鈕的訊息、審稿卡、Merge、卡在確認框的 worker）：藏了他會錯過，自動 merge 還可能在他沒看到時發生。
藏了什麼記在 events（hub 的事件紀錄），不發通知——發通知就失去意義了。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common, merge, named, session_ctl, user_reply, workers  # noqa: E402

THREAD_TYPES = (11, 12)
DISCORD_EPOCH_MS = 1420070400000
PREVIEW = 120
SWEEP_EVERY_S = 3600
ENDED_SESSION_IDLE_S = 3600           # /session end、alex-pull 當下就收了；這裡是接住 session 死掉、收的時候 Discord 掛掉的
QUIET_IDLE_S = 24 * 3600               # 沒壞、merge 了、回饋處理完：留一天讓他看得到
ENDED_WORKER_IDLE_S = 3 * 24 * 3600    # owner 2026-12-03：做完或逾時的 worker 都收；🔴 還沒解決的多留到 3 天（issue 還開在 GitHub、首頁）


def waiting_items() -> list[dict]:
    """有東西在等 owner 的討論串，只看狀態檔（面板每 30 秒叫一次，不打 Discord）。
    urgent＝該他動手；Merge 按過「先不要」是他自己決定等的，不催，但也不准藏。"""
    out = []
    for entry in common.load_json(user_reply.FILE, {}).values():
        if entry.get("state") == "pending":
            out.append({"thread": str(entry.get("channel")), "reason": "審稿卡還沒按", "urgent": True})
        elif entry.get("state") == "sending":
            out.append({"thread": str(entry.get("channel")), "reason": "回覆送到一半，要確認有沒有送出去", "urgent": True})
    for entry in common.load_json(merge.PENDING_FILE, {}).values():
        state, pr = entry.get("state"), entry.get("pr")
        if state in ("pending", "running") or (state == "done" and entry.get("result") in ("retry", "interrupted")):
            out.append({"thread": str(entry.get("channel")), "reason": f"PR #{pr} 的 Merge 按鈕還在", "urgent": True})
        elif state == "held":
            out.append({"thread": str(entry.get("channel")), "reason": f"PR #{pr} 的 Merge 按鈕還在（你按了先不要）",
                        "urgent": False})
    for worker in workers.load().values():
        if worker.get("state") == workers.RUNNING and worker.get("dialog_notified") and worker.get("channel_id"):
            out.append({"thread": str(worker["channel_id"]), "reason": f"worker `{worker['name']}` 卡在確認框", "urgent": True})
    return out


def waiting_on_owner(thread_id: str) -> str | None:
    """這個討論串有沒有東西在等 owner。有就回理由。狀態檔查完再看訊息上的按鈕：
    不管是哪一種流程，訊息還掛著按鈕就是還沒結束（auto_merge_after_min=0 時 Merge 按鈕根本沒有登記）。"""
    thread_id = str(thread_id)
    for item in waiting_items():
        if item["thread"] == thread_id:
            return item["reason"]
    rows = common.discord_api("GET", f"/channels/{thread_id}/messages?limit=50") or []
    if any(isinstance(row, dict) and live_buttons(row.get("components")) for row in rows):
        return "有訊息的按鈕還沒按"
    return None


def live_buttons(components) -> bool:
    """還能按的元件：連結按鈕（style 5，「看 PR」那顆一直都在）和灰掉的不算，不然有 PR 的討論串永遠藏不掉。"""
    for row in components or []:
        for c in (row.get("components") or []) if isinstance(row, dict) else []:
            if not isinstance(c, dict) or c.get("disabled"):
                continue
            if c.get("type") == 2 and c.get("style") == 5:
                continue
            return True
    return False


def _describe(thread_id: str) -> str:
    entry = named.by_channel(thread_id)
    if entry:
        if entry.get("state") != named.ACTIVE:
            return f"session `{entry['name']}` 已結束"
        tmux = named.tmux_name(entry["name"])
        if not named._alive(tmux):
            return f"session `{entry['name']}` 沒在跑"
        return f"session `{entry['name']}` " + ("跑中" if session_ctl.busy(tmux) else "停著")
    worker = workers.by_channel(thread_id)
    if worker:
        return f"worker `{worker['name']}` {worker.get('state')}"
    return "（不是 session 也不是 worker）"


def _age(thread: dict, now: float) -> str:
    last = thread.get("last_message_id")
    if not last:
        return "沒有訊息"
    hours = _idle_s(thread, now) / 3600
    return f"{hours:.0f} 小時前" if hours >= 1 else "剛剛"


def _preview(thread_id: str) -> str:
    rows = common.discord_api("GET", f"/channels/{thread_id}/messages?limit=1") or []
    text = " ".join(str(rows[0].get("content") or "").split()) if rows else ""
    return text[:PREVIEW] + ("…" if len(text) > PREVIEW else "")


def _active_threads() -> tuple[str | None, list[dict]]:
    """#status 的 id 和它底下沒收起來的討論串。"""
    parent = common.discord_channel_named(common.HUB_CHANNEL)
    notify = common.config().get("notify_channel_id")
    here = common.discord_api("GET", f"/channels/{notify}") if notify else None
    if not parent or not here:
        return None, []
    active = common.discord_api("GET", f"/guilds/{here['guild_id']}/threads/active") or {}
    return parent, [t for t in active.get("threads") or [] if str(t.get("parent_id")) == str(parent)]


def list_text(include_hidden: bool = False, now: float | None = None) -> str:
    now = time.time() if now is None else now
    parent, active = _active_threads()
    if not parent:
        return "找不到 #status 頻道"
    threads = [(t, False) for t in active]
    if include_hidden:
        old = common.discord_api("GET", f"/channels/{parent}/threads/archived/public?limit=25") or {}
        threads += [(t, True) for t in old.get("threads") or []]
    lines = []
    for thread, hidden in threads:
        tid = str(thread["id"])
        waiting = waiting_on_owner(tid)
        # 等他按的那則可能是審稿卡（有用戶的回覆全文），不預覽
        tail = f"🔒 {waiting}（不能藏）" if waiting else f"最後一則：{_preview(tid) or '（空）'}"
        mark = "已藏 · " if hidden else ""
        lines.append(f"- {mark}`{thread.get('name')}` id={tid}｜{_describe(tid)}｜{_age(thread, now)}｜{tail}")
    return "\n".join(lines) or "#status 底下沒有討論串"


def _idle_s(thread: dict, now: float) -> float:
    last = thread.get("last_message_id") or thread.get("id")
    return now - ((int(last) >> 22) + DISCORD_EPOCH_MS) / 1000


def finished_reason(thread_id: str, idle_s: float) -> str | None:
    """這個討論串是不是已經沒事了。純看 hub 的狀態，不花 token；session 開著不算；🔴 還沒解決的 worker 結束 3 天才算。"""
    session = named.by_channel(thread_id)
    if session:
        if session.get("state") != named.ACTIVE:
            return "session 結束了" if idle_s >= ENDED_SESSION_IDLE_S else None
        stopped = idle_s >= QUIET_IDLE_S and not named._alive(named.tmux_name(session["name"]))
        return "session 已經停了，一天沒動靜" if stopped else None   # mini 重開機之類：登記還是開著，其實沒在跑
    worker = workers.by_channel(thread_id)
    if not worker or worker.get("state") == workers.RUNNING or idle_s < QUIET_IDLE_S:
        return None
    if worker.get("outcome") == "no_action":
        return "worker 回報沒壞，不用修"
    if worker.get("outcome") in ("auto_reply", "proposed", "feedback_no_reply"):   # 卡還沒按的，waiting 那關會擋
        return "回饋處理完了"
    merged = any(str(e.get("channel")) == thread_id and e.get("state") == "done" and e.get("result") == "merged"
                 for e in common.load_json(merge.PENDING_FILE, {}).values())
    if merged:
        return "PR 已經 merge 了"
    return "worker 結束 3 天沒動靜（issue 還開在 GitHub）" if idle_s >= ENDED_WORKER_IDLE_S else None


def sweep(now: float | None = None) -> list[str]:
    """把確定沒事的討論串收起來（supervisor 每小時一次）。回傳收了哪些。"""
    now = time.time() if now is None else now
    parent, active = _active_threads()
    hidden = []
    for thread in active:
        tid = str(thread["id"])
        reason = finished_reason(tid, _idle_s(thread, now))
        if reason and set_hidden(tid, reason).startswith("藏好了"):
            hidden.append(str(thread.get("name")))
    return hidden


def hide_ended(name: str, channel_id=None) -> None:
    """session 剛結束（/session end、alex-pull）：討論串當下收起來。有新訊息或同名再開都會回來。
    不能用 named.find：它只找開著的，這裡要找的正是剛結束的。"""
    name = name.strip().lower().removeprefix("s-")
    entry = named.load().get(name) if name else named.by_channel(channel_id)
    if entry and entry.get("state") != named.ACTIVE and entry.get("channel_id"):
        set_hidden(entry["channel_id"], "session 結束了")


def set_hidden(thread_id: str, why: str, hidden: bool = True) -> str:
    thread_id = str(thread_id).strip()
    if not thread_id.isdigit():
        return "沒動：thread_id 要是 list_threads 給的數字 id"
    parent = common.discord_channel_named(common.HUB_CHANNEL)
    here = common.discord_api("GET", f"/channels/{thread_id}")
    if not parent or not here or here.get("type") not in THREAD_TYPES or str(here.get("parent_id")) != parent:
        return "沒動：只能藏 #status 底下的討論串"
    name = here.get("name")
    if hidden:
        waiting = waiting_on_owner(thread_id)
        if waiting:
            return f"沒藏 `{name}`：{waiting}。等 owner 決定之後再說"
    if common.discord_api("PATCH", f"/channels/{thread_id}", {"archived": hidden}) is None:
        return f"沒動 `{name}`：Discord 拒絕了（不是 bot 開的討論串要 owner 給 bot「管理討論串」權限）"
    common.append_event({"ts": common.now_taipei(), "source": "threads",
                         "kind": "thread_hidden" if hidden else "thread_shown", "title": str(name),
                         "meta": {"thread": thread_id, "why": str(why)[:200]}})
    if not hidden:
        return f"`{name}` 放回側欄了"
    return f"藏好了 `{name}`。它有新訊息會自己浮回來；要找回來用 hide_thread(id, why, unhide=true)"
