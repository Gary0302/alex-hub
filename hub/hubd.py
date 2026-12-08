#!/usr/bin/env python3
"""hubd — alex-hub 的常駐行程（launchd KeepAlive，app.alexhub.hubd）。

1. 收件口 127.0.0.1:8790（watcher 只認這個；Alex 重開時工作照樣進得來）
   kind=issue → 開一個全新的 diagnose worker（config issue_handler=worker，預設）
   kind=feedback → 開一個 reply worker 處理那則用戶回饋（hub/workers.py；同一則只開一次）
   其他       → 轉給 Alex session 裡的 alex_events channel（8791）
2. Discord slash command，只認 owner（access.json 白名單那一個人）。**不經過 Alex**：
   Alex 正在跑的時候，傳給它的訊息要等它做完才看得到；這些指令 hub 自己處理、馬上回。
     /ctx /peek /stop /compact /usage /rc /model /effort /check /fix /diag /workers /kill /restart
     /session new|list|end
2b. 報告訊息上的「Merge 並部署」「先不要」按鈕（hub/verdict.py 組、hub/merge.py 做）：只認 owner。
   owner 按 Merge，或倒數 auto_merge_after_min 分鐘到了、他沒按「先不要」→ hub 跑 merge.run——worker／Alex
   本身還是沒有 merge 權限。custom_id 前綴 hub:merge／hub:hold，Discord plugin 只認 perm:…
2c. 回覆用戶審稿卡上的「送出」「不要送」按鈕（hub/user_reply.py）：只認 owner，按了才推播。前綴 hub:reply
   例外：reply worker 提的、hub 判斷可以自動送的那種卡有倒數（「現在送」「先不要」），到了由 _auto_reply 送
3. 具名 session（hub/named.py）：在綁定的頻道講話 → 貼進那個 session；它講的話 → 貼回頻道。
   在綁定的頻道裡用 /ctx /peek /stop /compact /rc /model /effort，對象預設就是那個 session。

為什麼另開一條 Discord gateway：官方 Discord plugin 只處理按鈕
（server.ts：`if (!interaction.isButton()) return`），slash command 它直接丟掉。
兩條連線都會收到事件、各取所需。hubd 只看「綁了具名 session 的頻道」裡 owner 的訊息；
Alex 頻道（和底下的討論串）不准綁，所以兩邊不會搶同一則訊息。
舊版 Alex bot 在全域註冊過 38 個指令（ctx、check、model…），它不在跑了，按下去就是
「The application did not respond」——第一次啟動時清掉，改註冊在 owner 的伺服器（即時生效）。
"""
from __future__ import annotations

import asyncio
import json
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discord  # noqa: E402
from discord import app_commands  # noqa: E402

from hub import claude_state, common, hub_text, issues, merge, named, notify_cli, plan_kick, projects, session_ctl, status, system, threads, untrusted, usage, user_reply, verdict, workers  # noqa: E402

REPLY_WINDOW_S = 14 * 60        # interaction 的 followup 15 分鐘內有效，超過改用 bot 直接發
_typing: dict[str, threading.Lock] = {}     # 每個 session 一次只往輸入框打一個指令
_delivering: dict[str, threading.Lock] = {}  # owner 的訊息：每個 session／worker 一次貼一則
RELAY_POLL_S = 2.5
STATUS_EVERY_S = 30
RELAY_AFTER_END_S = 300          # worker 收掉後 5 分鐘內還把最後幾句貼完
TYPING_EVERY_S = 8
# Alex 的「輸入中」：Discord plugin 只在收到訊息時送一次（10 秒就消失），Alex 做好幾分鐘時 owner 看不出它在做。
# hubd 看到 owner 在 Alex 頻道講話就記下來，Alex 在忙就每 TYPING_EVERY_S 補一次，做完（或一直沒開始）就停。
ALEX_TYPING_START_S = 45      # 收到後這麼久都沒看到 Alex 在忙：當成它不處理（例如回給別的 session 的話）
ALEX_TYPING_MAX_S = 30 * 60
_alex_typing: dict[str, dict] = {}
_alex_typing_lock = threading.Lock()
_started = common.now_taipei()
_state = {"discord": False}
FEEDBACK_MAX_TRIES = 3            # 同一則回饋：worker 開不起來／沒交差就收掉，最多重開幾次
AUTO_MERGE_POLL_S = 30            # 多久看一次有沒有倒數到了的自動 merge（自動回覆用同一個間隔）
AUTO_COMPACT_POLL_S = 60          # 多久看一次 Alex 的 context（讀對話紀錄有快取，沒變不重讀）
AUTO_COMPACT_RETRY_S = 10 * 60    # 試過一次沒壓成（Alex 在忙、輸入框有字）：隔這麼久才再試
AUTO_COMPACT_COLD_LEAD_S = 5 * 60  # cache 剩這麼久就冷：先壓（壓縮要 1～2 分鐘，每分鐘才看一次）
AUTO_COMPACT_MIN_LEFT_S = 2 * 60   # cache 剩不到這麼久：來不及在冷之前打進去，不壓
AUTO_COMPACT_WAIT_S = 60           # 等 Alex 閒下來最多這麼久（/compact 手動的是 20 分鐘）：等太久 cache 就冷了（資安審查）
_auto_compact = {"tried_at": 0.0, "done": None}   # done＝(對話紀錄, 壓完時的呼叫次數)：之後沒有新的一輪就不再壓
REQUEST_HEARD_S = 180             # owner 回覆請求後這麼久沒有 👀（wait_reply 讀到會加）＝沒有 session 在等


def log(msg: str) -> None:
    print(f"[hubd {common.now_taipei()}] {msg}", flush=True)


def _api(path: str) -> dict:
    req = urllib.request.Request(f"https://discord.com/api/v10{path}", headers={
        "Authorization": f"Bot {common._discord_token()}", "User-Agent": "DiscordBot (alex-hub, 0.2)"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def default_repo() -> str:
    """/fix、/diag 沒在 issue 討論串裡打時用：第一個有 issue 流程的專案。"""
    repos = [p["repo"] for p in projects.having("issues").values() if p.get("repo")]
    if not repos:
        raise workers.WorkerError("projects.json 裡沒有有 issue 流程的專案")
    return repos[0]


# ---------------------------------------------------------------------------
# 收件口（watcher → 8790）
# ---------------------------------------------------------------------------

def _forward_to_alex(body: bytes) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://{common.EVENT_HOST}:{common.EVENT_PORT}/event", data=body,
        headers={"X-Alex-Token": common.event_token(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {"error": f"Alex channel 回 {exc.code}"}
    except OSError as exc:
        return 503, {"error": f"Alex channel 連不上：{type(exc).__name__}"}


def user_feedback_today(registry: dict, identity: str, now: float) -> int:
    """純函式（有測試）：這位用戶今天（台北）有幾則回饋開過 reply worker（同一則重開只算一次）。"""
    today = workers._today(now)
    return len({w.get("issue") for w in registry.values()
                if w.get("mode") == "reply" and w.get("identity") == identity
                and workers._today(w.get("started_at", 0)) == today})


def handle_feedback(meta: dict) -> tuple[int, dict]:
    """用戶回饋 → reply worker。同一則回饋開過就不再開（watcher 送達結果不明時會重送）。"""
    repo = str(meta.get("repo") or "")
    try:
        fid = int(meta.get("feedback_id") or 0)
    except (TypeError, ValueError):
        fid = 0
    code = str(meta.get("code") or "").strip().lower()
    identity = str(meta.get("identity") or "")        # 完整 id：只存在 workers.json（600），回應和 log 都不放
    flags = untrusted.known(meta.get("flags"))         # watcher 看過原文標的可疑處（只有名字）
    if (repo not in projects.feedback_repos() or fid <= 0 or not user_reply.CODE_RE.fullmatch(code)
            or not identity.lower().endswith(code)):
        return 400, {"error": "feedback 事件要有 projects.json 裡開了回饋功能的 repo、feedback_id、6 碼 code、對得上的 identity"}
    registry = workers.load()
    tries = [w for w in registry.values()
             if w.get("mode") == "reply" and w.get("repo") == repo and w.get("issue") == fid]
    # 「在跑」要真的有 tmux：登記成 running 之後、tmux 開起來之前 hub 掛掉的，不算處理過
    done = next((w for w in tries if w.get("reported_at")
                 or (w.get("state") == workers.RUNNING and workers._alive(w["name"]))), None)
    if done:
        return 202, {"ok": True, "worker": done["name"], "duplicate": True}
    workers.clear_dead(repo, fid, "reply", time.time())
    if len(tries) >= FEEDBACK_MAX_TRIES:              # 開了幾次都沒交差：不要一直重開，交給 owner
        if not any(w.get("gave_up_noted") for w in tries):
            common.discord_post(f"🔴 {common.owner_mention()}用戶回饋 #{fid} 開了 {len(tries)} 次 worker 都沒處理完，"
                                "不再自動重試，請到專案的後台看", ping_owner=True)
            workers.set_value(tries[-1]["name"], "gave_up_noted", True)
        return 202, {"ok": True, "gave_up": True}
    if not tries and user_feedback_today(registry, identity, time.time()) >= int(common.setting("max_feedback_per_user_per_day")):
        # 同一個人一天狂送回饋：每則都開 opus worker 會吃光方案額度、擠掉別人的回饋。回饋本身照樣在專案的後台，不會漏
        common.discord_post(f"💬 用戶回饋 #{fid}（…{code}）：這位用戶今天的回饋已經開了 "
                            f"{common.setting('max_feedback_per_user_per_day')} 個 worker，這則不開，請到專案的後台看")
        return 202, {"ok": True, "throttled": True}
    try:
        entry = workers.spawn(repo, fid, "reply", source="watcher", code=code, identity=identity, flags=flags)
    except (workers.WorkerError, ValueError) as exc:
        return 503, {"error": str(exc)}               # 另一則還在處理、或今天滿了：watcher 下一輪再送
    if not entry.get("channel_id"):
        common.discord_post(f"💬 新的用戶回饋 #{fid}：開了 worker `{entry['name']}` 去看、擬回覆，`/peek {entry['name']}` 看進度")
    return 202, {"ok": True, "worker": entry["name"]}


def _post_later(text: str) -> None:
    """背景貼：收件口要馬上回 watcher（它 5 秒逾時；逾時算「結果不明」，故障會卡 20 分鐘、吃掉一次重試，資安審查 2026-11-22）。"""
    threading.Thread(target=common.discord_post, args=(text,), daemon=True).start()


ALWAYS_HANDLED = ("feedback", "issue")   # 修東西的：任何時間都照常開 worker、馬上查（owner 2026-11-22：這最重要）


def post_quietly(data: dict, until) -> tuple[int, dict]:
    """安靜時段（common.quiet_until）收到的其他事件（watcher 自己壞了的告警…）：hub 直接貼到 Discord，不叫醒 Alex。
    這些 Alex 本來也只是轉告 owner（watcher 的告警寫「不需要自己修」）；watcher 只送一次，所以不能 503 擋掉。
    回饋、故障不經過這裡（ALWAYS_HANDLED）。"""
    end = until.strftime("%H:%M")
    title, text = str(data.get("title") or "通知"), str(data.get("text") or "")
    _post_later(f"🌙 **{title}**\n{text[:1600]}\n（安靜時段到 {end}：hub 直接貼，沒叫醒 Alex）")
    return 202, {"ok": True, "quiet": True}


def handle_event(data: dict, raw: bytes) -> tuple[int, dict]:
    """純邏輯（有測試）：issue → worker；feedback → reply worker；其他 → Alex。
    回饋、故障任何時間都照常（ALWAYS_HANDLED）；其他事件在安靜時段由 hub 直接貼（post_quietly）。"""
    meta = data.get("meta") or {}
    if system.is_off():                               # 整套系統關著（owner 按的）：watcher 放回佇列，開回來再送
        return 503, {"error": system.refusal("worker／Alex")}
    if meta.get("kind") not in ALWAYS_HANDLED and (until := common.quiet_until()):
        return post_quietly(data, until)
    if meta.get("kind") == "feedback":
        return handle_feedback(meta)
    if meta.get("kind") == "issue" and common.setting("issue_handler") == "worker":
        repo, number = str(meta.get("repo") or ""), int(meta.get("issue") or 0)
        title = str(data.get("title") or "")[:80]
        try:
            entry = workers.spawn(repo, number, "diagnose", source=str(data.get("source") or "watcher"), title=title)
        except (workers.WorkerError, ValueError) as exc:
            return 503, {"error": str(exc)}           # watcher 收到失敗會放回佇列，下一輪再送
        if not entry.get("channel_id"):               # 有討論串的話開頭已經貼在那裡（owner 也被拉進去了）
            common.discord_post(f"🩺 新故障 **{repo.split('/')[-1]}#{number}** {title}\n"
                                f"開了 worker `{entry['name']}`（{entry['model']}／{entry['effort']}）去查，"
                                f"`/peek {entry['name']}` 看進度")
        return 202, {"ok": True, "worker": entry["name"]}
    return _forward_to_alex(raw)


class Intake(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._reply(200, {"ok": True, "server": "hubd", "since": _started, **_state})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        token = common.event_token()
        if not token or not secrets.compare_digest(self.headers.get("X-Alex-Token", ""), token):
            self._reply(403, {"error": "bad token"})
            return
        if self.path != "/event":
            self._reply(404, {"error": "not found"})
            return
        try:
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 200_000))
            data = json.loads(raw or b"{}")
        except (ValueError, TypeError) as exc:
            self._reply(400, {"error": str(exc)})
            return
        code, payload = handle_event(data, raw)
        common.append_event({"ts": common.now_taipei(), "source": "hubd", "kind": (data.get("meta") or {}).get("kind", ""),
                             "title": str(data.get("title") or "")[:80], "meta": {"status": code, **payload}})
        self._reply(code, payload)


def serve_intake() -> None:
    while True:
        try:
            httpd = ThreadingHTTPServer((common.EVENT_HOST, common.INTAKE_PORT), Intake)
            log(f"收件口 http://{common.EVENT_HOST}:{common.INTAKE_PORT}")
            httpd.serve_forever()
        except OSError as exc:
            log(f"收件口開不起來（{exc}），30 秒後再試")
            time.sleep(30)


# ---------------------------------------------------------------------------
# 指令的實作（同步、在 thread 裡跑）
# ---------------------------------------------------------------------------

def _state_tail(path: Path | None, now: float) -> str:
    """ctx 那一行後面接的：goal、cache 熱不熱（claude_state：statusline 快照和對話紀錄，不花 token）。"""
    bits = []
    goal = claude_state.goal_text(claude_state.goal(path), limit=40)
    if goal:
        bits.append(goal.replace("`", "'"))
    cache = claude_state.cache_state(claude_state.snapshot(path.stem if path else None), now)
    if cache:
        bits.append(cache[1])
    return (" · " + " · ".join(bits)) if bits else ""


def ctx_text() -> str:
    now = time.time()
    path = common.alex_transcript()
    window = lambda p, default=None: claude_state.context_window(p.stem if p else None, default)  # noqa: E731
    lines = [hub_text.ctx_line(common.transcript_usage(path) if path else None,
                               window(path, int(common.setting("alex_context_window"))), common.setting("alex_effort"))
             + _state_tail(path, now)]
    for s in named.load().values():
        if s.get("state") == named.ACTIVE:
            path = named.transcript(s)
            lines.append(hub_text.ctx_line(common.transcript_usage(path), window(path),
                                           s["effort"], label=f"`{s['name']}`") + _state_tail(path, now))
    for w in workers.load().values():
        if w.get("state") == workers.RUNNING:
            path = workers.transcript(w)
            lines.append(hub_text.ctx_line(common.transcript_usage(path), window(path),
                                           w["effort"], label=f"`{w['name']}`") + _state_tail(path, now))
    plan = claude_state.plan_text(claude_state.plan(claude_state.snapshots(now)), now)
    if plan:
        lines.append(f"方案用量：{plan}")
    return "\n".join(lines)[:1990]          # 10 個 session＋worker 會超過 Discord 的 2000 字


def resolve_target(target: str, channel_id=None) -> tuple[str | None, str]:
    """''＝這個頻道綁的 session／worker，都沒有就是 Alex；alex → Alex；session 名字 → 那個 session；
    worker 名字或 issue 編號 → 那個在跑的 worker。回傳 (tmux session, 顯示名)。
    討論串的 session／worker 已經收掉了就丟 ValueError，不落到 Alex 身上——
    不然在做完的 issue 討論串打 /stop 會按掉 Alex 正在做的事。"""
    target = (target or "").strip()
    if target == "" and channel_id is not None:
        bound = named.by_channel(channel_id)
        if bound:
            if bound.get("state") == named.ACTIVE:
                return named.tmux_name(bound["name"]), f"`{bound['name']}`"
            raise ValueError(f"這個討論串的 session `{bound['name']}` 已經結束了（`/session new {bound['name']}` 接回）。"
                             "要對 Alex 請到 Alex 頻道打")
        w = workers.by_channel(channel_id)
        if w:
            if w.get("state") == workers.RUNNING:
                return w["name"], f"`{w['name']}`"
            raise ValueError(f"這個討論串的 worker `{w['name']}` 已經收起來了（在這裡講話會接回它）。"
                             "要對 Alex 請到 Alex 頻道打")
    if target in ("", "alex"):
        return None, "Alex"
    entry = named.find(target)
    if entry:
        return named.tmux_name(entry["name"]), f"`{entry['name']}`"
    for w in workers.load().values():
        if w.get("state") == workers.RUNNING and target in (w["name"], str(w["issue"]), f"#{w['issue']}"):
            return w["name"], f"`{w['name']}`"
    raise ValueError(f"找不到在跑的 worker「{target}」（/workers 看清單）")


def alex_command(typed: str, wait_s: float = session_ctl.WAIT_IDLE_S,
                 target: str | None = None) -> tuple[str | None, bool, str]:
    """往 Alex（target=None）或某個具名 session 的輸入框打一個 Claude Code 指令、等結果。"""
    kind, typed, cmd = session_ctl.parse(typed)
    lock = _typing.setdefault(target or "alex", threading.Lock())
    if not lock.acquire(blocking=False):
        return "上一個指令還在等它，這個先不執行", False, ""
    try:
        # 閒 6 小時被先關掉 tmux 的具名 session：先接回再打，不然對著不存在的畫面等 10～20 分鐘（2026-11-20 審查）
        entry = named.find(target) if target and target.startswith("s-") else None
        if entry and not named._alive(target):
            named.ensure_running(entry)
            if not named.wait_ready(target):
                return f"`{entry['name']}` 剛才沒在跑，接回來了但 45 秒內沒看到輸入框（`/peek` 看）", False, ""
        return session_ctl.execute(typed, cmd, target=target, wait_idle_s=wait_s)
    finally:
        lock.release()


def _transcript_for(target: str | None) -> Path | None:
    if not target:
        return common.alex_transcript()
    entry = named.find(target)
    if entry:
        return named.transcript(entry)
    w = workers.load().get(target)
    return workers.transcript(w) if w else None


COMPACT_ALWAYS = "摘要用繁體中文（台灣）"
COMPACT_DEFAULT = COMPACT_ALWAYS + "；保留還在等 owner 決定或回覆的事，和它們的 PR、issue、請求編號與目前狀態"


def compact_instructions(given: str) -> str:
    """壓縮完的摘要是英文，之後的回覆就跟著變英文（Alex 的紀錄裡 13 次）：一律要求中文。"""
    given = " ".join((given or "").split())
    if not given:
        return COMPACT_DEFAULT
    both = f"{given}（{COMPACT_ALWAYS}）"
    return both if len(both) <= session_ctl.COMMANDS["compact"].max_args else given


def compact_text(instructions: str, target: str | None = None, wait_s: float = session_ctl.WAIT_IDLE_S) -> str:
    path = _transcript_for(target)
    before = common.transcript_usage(path) if path else None
    reason, finished, body = alex_command(f"/compact {compact_instructions(instructions)}", wait_s=wait_s,
                                          target=target)
    if reason:
        return f"沒壓縮：{reason}"
    if not finished:
        return "壓縮跑超過 15 分鐘還沒結束，等一下用 /ctx 看"
    reason, _, ctx_body = alex_command("/context", wait_s=60, target=target)
    after = hub_text.context_from_panel(ctx_body) if not reason else None
    was = common.fmt_k(before["context"]) if before else "?"
    return f"✅ 壓縮完成：{was} → {after or '?（/ctx 再看）'}"


def _tokens(k) -> int:
    try:
        return max(0, int(float(k or 0) * 1000))
    except (TypeError, ValueError):
        return 0


def auto_compact_why(context: int | None, size_k, cold_k, cache_left: float | None,
                     tried_at: float, now: float, new_turn: bool = True) -> str | None:
    """純函式（有測試）：該不該替 Alex 打 /compact，該的話回傳原因（"size"／"cold"）。owner 2026-11-22：

    - "size"：一個 task 做到 context ≥ size_k（k）→ 做完就壓
    - "cold"：cache 剩不到 AUTO_COMPACT_COLD_LEAD_S 就冷、context ≥ cold_k → 先壓小。冷了以後下一則要把
      整段 context 重寫進 cache；趁還熱壓（壓縮讀的是 cache，便宜），之後只要重寫摘要
    兩條都要 cache 還熱（cache_left 不是 None）：冷了才壓等於先整段重寫一次，最貴；Alex 閒著時（例如 owner 睡覺）
    壓還會自己開一個 5 小時額度窗。context 只在 Alex 做事時長，做完 cache 就熱，那時壓就好。
    cache 剩不到 AUTO_COMPACT_MIN_LEFT_S：來不及在冷之前打進去，不壓。
    試過一次沒壓成（Alex 在忙、輸入框有字）：隔 AUTO_COMPACT_RETRY_S 再試。
    壓完之後還沒有新的一輪（new_turn=False）：不再壓——壓完還是 ≥ size_k 也不會每 10 分鐘壓一次（資安審查）。
    Alex 在不在忙另外看（要抓畫面，這裡的條件都過了才看）。"""
    if (context is None or cache_left is None or cache_left < AUTO_COMPACT_MIN_LEFT_S
            or now - tried_at < AUTO_COMPACT_RETRY_S or not new_turn):
        return None
    size, cold = _tokens(size_k), _tokens(cold_k)
    if size and context >= size:
        return "size"
    if cold and context >= cold and cache_left <= AUTO_COMPACT_COLD_LEAD_S:
        return "cold"
    return None


AUTO_COMPACT_LINE = {
    "size": "🗜️ 自動壓縮 Alex（這輪做到 context 超過 {size_k}k）：{result}",
    "cold": "🗜️ 自動壓縮 Alex（cache 快冷了，先壓小，下一則不用整段重寫）：{result}",
}


def auto_compact_once(now: float | None = None) -> str | None:
    """看一次 Alex 的 context，該壓就壓。壓成了回傳要貼到 Discord 的那一行；沒壓（不用壓、沒壓成）回 None。"""
    now = time.time() if now is None else now
    if system.is_off():                              # Alex 被收掉了，不用壓
        return None
    path = common.alex_transcript()
    if not path:
        return None
    use = status._usage(path)                        # 對話紀錄沒變就不重讀
    context = use["context"] if use else None
    calls = _calls(use)
    done = _auto_compact["done"]
    new_turn = not done or done[0] != path.stem or calls > done[1]
    size_k = common.setting("alex_auto_compact_k")
    cache_left = claude_state.cache_left_s(claude_state.snapshot(path.stem), now)
    why = auto_compact_why(context, size_k, common.setting("alex_compact_before_cold_k"),
                           cache_left, _auto_compact["tried_at"], now, new_turn)
    if not why or session_ctl.busy():
        return None
    _auto_compact["tried_at"] = now
    log(f"自動壓縮 Alex（{why}）：context {common.fmt_k(context)}，cache 再 {cache_left / 60:.0f} 分鐘冷")
    result = compact_text("", wait_s=AUTO_COMPACT_WAIT_S)
    if not result.startswith("✅"):
        log(f"自動壓縮沒做成：{result}")
        return None
    _auto_compact["done"] = (path.stem, max(calls, _calls(common.transcript_usage(path))))
    return AUTO_COMPACT_LINE[why].format(size_k=size_k, result=result)


def _calls(use: dict | None) -> int:
    return int(((use or {}).get("total") or {}).get("calls") or 0)


def request_reply_target(channel_id: str, ref_id: str | None) -> dict | None:
    """owner 這句是對 discord-notify 請求按「回覆」寫的：回傳那則請求（notify_cli.parse_request），不是就 None。

    這種話 Discord plugin 不會送進 Alex（hub/plugin_patch.py；owner 2026-11-22：不要為了它叫醒 Alex），
    是給等那則的 session 用 wait_reply 讀的。所以 hubd 不替 Alex 打「輸入中」，改看有沒有人收到。"""
    if not ref_id or not notify_cli._SNOWFLAKE.match(str(ref_id)):
        return None
    msg = common.discord_api("GET", f"/channels/{channel_id}/messages/{ref_id}")
    return notify_cli.parse_request(msg, notify_cli._bot_id())


def heard(channel_id: str, message_id: str) -> bool | None:
    """他那句有沒有 hub 的 👀（wait_reply 讀到就會加）。讀不到那則＝None：不知道就不要講。"""
    msg = common.discord_api("GET", f"/channels/{channel_id}/messages/{message_id}")
    if not isinstance(msg, dict):
        return None
    return any((r.get("emoji") or {}).get("name") == "👀" and r.get("me") for r in msg.get("reactions") or [])


UNHEARD_NOTE = ("沒有 session 在等這則請求，這句沒人收到（發請求的 session 可能關了，或那台在睡）。"
                "要接著做：回請求上那個 PID 的終端機；或直接在這裡打字（不要按回覆）交給 Alex")


def _tz_reply(name: str) -> str:
    if not name:
        return plan_kick.tz_text()
    try:
        return plan_kick.set_tz(name, "discord")[1]
    except ValueError as exc:
        return str(exc)


_ZONES: list[str] = []


def tz_choices(current: str, limit: int = 25) -> list[str]:
    """/tz 的自動完成：名字裡有打的字的（不分大小寫），常用的排前面。"""
    if not _ZONES:
        import zoneinfo
        _ZONES.extend(sorted(z for z in zoneinfo.available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/"))))
    common_first = ["Asia/Taipei", "America/Los_Angeles", "America/Vancouver", "America/New_York", "Asia/Tokyo", "Europe/London"]
    q = current.strip().lower()
    pool = common_first + [z for z in _ZONES if z not in common_first]
    return [z for z in pool if q in z.lower()][:limit]


def plan_now() -> str | None:
    """statusline 快照裡的方案用量（不花 token、不用打 /usage 進 Alex）。還沒有快照就 None。"""
    return claude_state.plan_text(claude_state.plan(claude_state.snapshots()), time.time())


def usage_text() -> str:
    line = plan_now()
    if line:
        return f"方案用量：{line}"
    # 還沒有快照（bin/statusline-tap 沒接上、或還沒有 session 呼叫過）：退回打 /usage 進 Alex
    reason, _, body = alex_command("/usage")
    if reason:
        return f"沒查：{reason}"
    return hub_text.usage_summary(body) or f"```\n{body[-1500:]}\n```"


def rc_text(target: str | None = None) -> str:
    reason, _, body = alex_command("/remote-control", target=target)
    if reason:
        return f"沒開：{reason}"
    url = hub_text.rc_url(body)
    return f"📱 Remote Control：{url}" if url else f"```\n{body[-1500:]}\n```"


def set_text(kind: str, value: str, target: str) -> str:
    if target == "worker":
        common.set_config(f"worker_{kind}", value)
        return f"✅ 之後開的 worker 用 {kind} {value}（在跑的不變）"
    session = None if target == "alex" else target
    entry = named.find(session) if session else None
    worker = session if session and not entry and session in workers.load() else None
    label = f"`{entry['name']}`" if entry else f"`{worker}`" if worker else "Alex"
    reason, _, body = alex_command(f"/{kind} {value}", wait_s=10 * 60, target=session)
    if reason:
        return f"沒改：{reason}"
    line = hub_text.set_line(body)
    if not line:
        return f"{label} 的畫面沒有出現確認訊息：\n```\n{body[-800:]}\n```"
    if entry:
        named.set_value(entry["name"], kind, value)   # 接回（--resume）時照這個值開
    elif worker:
        workers.set_value(worker, kind, value)         # 追問接回時照這個值開
    else:
        common.set_config(f"alex_{kind}", value)       # 重開（--continue）時照這個值開
    return f"✅ {label}：{line}\n（Claude Code 也把它存成 mini 上新 session 的預設；之後開的 worker 照 config，不受影響）"


def goal_text(condition: str, target: str | None, label: str) -> str:
    """/goal：設（馬上開始做，做到條件成立才停）、clear 取消、空白看現況。只等確認那一行，不等它做完。"""
    condition = " ".join(condition.split())
    reason, _, body = alex_command(f"/goal {condition}".strip(), wait_s=10 * 60, target=target)
    if reason:
        return f"沒設：{reason}"
    line = (hub_text.goal_panel(body) or hub_text.goal_lines(body)) if not condition else hub_text.goal_lines(body)
    if not line:
        return f"{label} 的畫面沒有出現 goal 的確認：\n```\n{body[-800:]}\n```"
    if line.startswith("Goal set"):
        where = "，達成時這個討論串會收到「目標達成」" if target and target.startswith("s-") else ""
        return (f"{label} 的 goal：{line}\n它會一直做到條件成立才停（每輪結束都會檢查）{where}。"
                f"要中途取消：`/goal condition:clear`")
    return f"{label} 的 goal：\n{line}"


def stop_text(session: str | None, label: str) -> str:
    if not session_ctl.busy(session):
        return f"{label} 本來就沒在跑"
    session_ctl.press("Escape", session)
    time.sleep(2.5)
    busy, tail = session_ctl.peek(session, lines=5)
    return ("⚠️ 還在跑，可能要再按一次" if busy else f"⏹️ {label} 停下來了") + f"\n```\n{tail}\n```"


def check_text(project: str) -> str:
    found = projects.checks()
    if not project and len(found) == 1:
        project = next(iter(found))
    if project not in found:
        names = "、".join(f"`{k}`" for k in found) or "（沒有）"
        return f"要指定專案：有 check 的是 {names}" if not project else f"`{project}` 沒有登記 check（有的是 {names}）"
    python, script = found[project]
    proc = subprocess.run([python, script], capture_output=True, text=True, timeout=180,
                          env={"PATH": common.PATH, "HOME": str(Path.home()), "LANG": "en_US.UTF-8"})
    return proc.stdout.strip() or f"check 失敗：{proc.stderr.strip()[-800:]}"


def restart_text() -> str:
    if system.is_off():
        return system.refusal("Alex")
    proc = subprocess.run([str(common.HUB_DIR / ".venv" / "bin" / "python"),
                           str(common.HUB_DIR / "hub" / "supervisor.py"), "restart"],
                          capture_output=True, text=True, timeout=60)
    return "🔄 Alex 重開了（接回原本的對話）" if proc.returncode == 0 else f"重開失敗：{proc.stderr[-500:]}"


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------

async def _gate(inter: discord.Interaction) -> bool:
    owner = common.owner_discord_id()
    if owner and str(inter.user.id) == owner:
        return True
    await inter.response.send_message("只有 owner 能用這個指令。", ephemeral=True)
    return False


def _quiet(inter: discord.Interaction) -> bool:
    """#status 主畫面只放面板：在那裡打的指令只回給 owner 看（ephemeral），不留在頻道裡。"""
    home = inter.client.status_channel()
    return bool(home) and inter.channel_id == home.id


async def _deferred(inter: discord.Interaction, fn, *args, pre: str | None = None) -> None:
    """先回「思考中」，在 thread 裡跑 fn，做完用 followup（超過 14 分鐘改用 bot 直接發到同一個頻道；
    在 #status 主畫面打的發到 Alex 頻道）。"""
    started = time.time()
    quiet = _quiet(inter)
    await inter.response.defer(thinking=True, ephemeral=quiet)
    if pre:
        await inter.followup.send(pre, ephemeral=quiet)
    try:
        text = await asyncio.to_thread(fn, *args)
    except Exception as exc:  # noqa: BLE001 — 什麼錯都要回 owner，不能讓 Discord 卡在「思考中」
        text = f"失敗：{type(exc).__name__}: {exc}"
    text = common.scrub(text)[:1990]
    if time.time() - started < REPLY_WINDOW_S:
        try:
            await inter.followup.send(text, ephemeral=quiet)
            return
        except discord.HTTPException:
            pass
    await asyncio.to_thread(common.discord_post, text, None if quiet else str(inter.channel_id))


def _busy_note(what: str, target: str | None = None, label: str = "Alex") -> str | None:
    if session_ctl.busy(target):
        _, tail = session_ctl.peek(target, lines=1)
        return f"⏳ {label} 正在跑（{tail.strip()[:80]}），跑完就執行 `{what}`"
    return None


async def _here(inter: discord.Interaction) -> tuple[str | None, str] | None:
    """這個頻道的 session／worker（都沒有就是 Alex）。討論串的已經收掉了：回 owner 一句、回傳 None。"""
    try:
        return resolve_target("", inter.channel_id)
    except ValueError as exc:
        await inter.response.send_message(str(exc), ephemeral=True)
        return None


def register(tree: app_commands.CommandTree, guild: discord.Object) -> None:
    model_choices = [app_commands.Choice(name=m, value=m) for m in hub_text.MODELS]
    effort_choices = [app_commands.Choice(name=e, value=e) for e in hub_text.EFFORTS]
    target_choices = [app_commands.Choice(name="Alex", value="alex"),
                      app_commands.Choice(name="之後的 worker", value="worker")]

    @tree.command(name="help", description="什麼事去哪裡：看、問、做事、決定、換地方（不花 token）", guild=guild)
    async def help_(inter: discord.Interaction):
        if await _gate(inter):
            await inter.response.send_message(usage.HELP[:1990], ephemeral=True)

    @tree.command(name="ctx", description="Alex、開著的 session、在跑的 worker 的 context 用量，一行一個", guild=guild)
    async def ctx(inter: discord.Interaction):
        if await _gate(inter):
            await inter.response.send_message(await asyncio.to_thread(ctx_text), ephemeral=_quiet(inter))

    @tree.command(name="peek", description="看 Alex、session 或某個 worker 現在在做什麼", guild=guild)
    @app_commands.describe(target="留空＝這個頻道的 session（沒有就是 Alex）；或 session／worker 名字、issue 編號")
    async def peek(inter: discord.Interaction, target: str = ""):
        if not await _gate(inter):
            return
        try:
            session, label = resolve_target(target, inter.channel_id)
        except ValueError as exc:
            await inter.response.send_message(str(exc), ephemeral=True)
            return
        if session and session.startswith("s-") and not named._alive(session):
            await inter.response.send_message(f"{label} 閒太久，tmux 先關掉了（對話還在），下一則訊息會接回",
                                              ephemeral=_quiet(inter))
            return
        busy, tail = await asyncio.to_thread(session_ctl.peek, session, 10)
        await inter.response.send_message(hub_text.peek_text(label, busy, tail)[:1990], ephemeral=_quiet(inter))

    @tree.command(name="stop", description="中斷正在跑的這一輪（按 Esc）", guild=guild)
    @app_commands.describe(target="留空＝這個頻道的 session（沒有就是 Alex）；或 session／worker 名字、issue 編號")
    async def stop(inter: discord.Interaction, target: str = ""):
        if not await _gate(inter):
            return
        try:
            session, label = resolve_target(target, inter.channel_id)
        except ValueError as exc:
            await inter.response.send_message(str(exc), ephemeral=True)
            return
        await _deferred(inter, stop_text, session, label)

    @tree.command(name="compact", description="壓縮對話（這個頻道的 session，沒有就是 Alex；等這輪做完才執行）", guild=guild)
    @app_commands.describe(instructions="可省略：壓縮時要特別保留什麼")
    async def compact(inter: discord.Interaction, instructions: str = ""):
        if await _gate(inter) and (here := await _here(inter)):
            target, label = here
            await _deferred(inter, compact_text, instructions, target,
                            pre=_busy_note("/compact", target, label))

    @tree.command(name="goal", description="設目標：做到條件成立才停（這個頻道的 session，沒有就是 Alex）；clear 取消、留空看現況",
                  guild=guild)
    @app_commands.describe(condition="做到什麼程度才算完；clear＝取消；留空＝看現在的 goal",
                           target="留空＝這個頻道的 session（沒有就是 Alex）；或 session／worker 名字、issue 編號")
    async def goal(inter: discord.Interaction, condition: str = "", target: str = ""):
        if not await _gate(inter):
            return
        try:
            session, label = resolve_target(target, inter.channel_id)
        except ValueError as exc:
            await inter.response.send_message(str(exc), ephemeral=True)
            return
        typed = f"/goal {condition}".strip()
        try:
            session_ctl.parse(typed)                 # 太長、怪字：先擋，不要讓它在背景才失敗
        except ValueError as exc:
            await inter.response.send_message(f"沒設：{exc}", ephemeral=True)
            return
        note = _busy_note(typed[:60], session, label)
        if session is None and condition.strip() and condition.strip().lower() != "clear":
            note = (note + "\n" if note else "") + ("注意：設在 Alex 身上：它做完之前不會停，你在 #alex 講的話要排到後面。"
                                                    "大的事建議開 session 再設")
        await _deferred(inter, goal_text, condition, session, label, pre=note)

    @tree.command(name="usage", description="方案用量（5 小時、本週）和重置時間，一行（不花 token）", guild=guild)
    async def usage(inter: discord.Interaction):
        if await _gate(inter):
            await _deferred(inter, usage_text, pre=None if plan_now() else _busy_note("/usage"))

    @tree.command(name="tz", description="你現在的時區（9:30 自動開額度窗、安靜時段照這個）：留空看現況（不花 token）", guild=guild)
    @app_commands.describe(name="時區名，例如 Asia/Taipei、America/Los_Angeles；留空＝看現況。mbp 換時區會自己跟上")
    async def tz(inter: discord.Interaction, name: str = ""):
        if await _gate(inter):
            await _deferred(inter, _tz_reply, name.strip())

    @tz.autocomplete("name")
    async def tz_names(inter: discord.Interaction, current: str):
        return [app_commands.Choice(name=z, value=z) for z in tz_choices(current)]

    @tree.command(name="rc", description="開 Remote Control：從手機或 claude.ai 接手（這個頻道的 session，沒有就是 Alex）", guild=guild)
    async def rc(inter: discord.Interaction):
        if await _gate(inter) and (here := await _here(inter)):
            target, label = here
            await _deferred(inter, rc_text, target, pre=_busy_note("/remote-control", target, label))

    async def _set_target(inter, target) -> tuple[str, str | None, str] | None:
        """(set_text 的 target, 要不要先說「正在跑」的 tmux, 顯示名)。沒選＝這個頻道的 session／worker／Alex。"""
        if target:
            return target.value, None, "Alex"
        here = await _here(inter)
        if not here:
            return None
        session, label = here
        return session or "alex", session, label

    @tree.command(name="model", description="換模型（這個頻道的 session，沒有就是 Alex；或之後的 worker）", guild=guild)
    @app_commands.choices(name=model_choices, target=target_choices)
    async def model(inter: discord.Interaction, name: app_commands.Choice[str],
                    target: app_commands.Choice[str] | None = None):
        if await _gate(inter) and (picked := await _set_target(inter, target)):
            tgt, session, label = picked
            await _deferred(inter, set_text, "model", name.value, tgt,
                            pre=_busy_note(f"/model {name.value}", session, label) if tgt != "worker" else None)

    @tree.command(name="effort", description="換 effort（這個頻道的 session，沒有就是 Alex；或之後的 worker）", guild=guild)
    @app_commands.choices(level=effort_choices, target=target_choices)
    async def effort(inter: discord.Interaction, level: app_commands.Choice[str],
                     target: app_commands.Choice[str] | None = None):
        if await _gate(inter) and (picked := await _set_target(inter, target)):
            tgt, session, label = picked
            await _deferred(inter, set_text, "effort", level.value, tgt,
                            pre=_busy_note(f"/effort {level.value}", session, label) if tgt != "worker" else None)

    @tree.command(name="autoreply", description="用戶回饋的自動回覆：看狀態、打開、關掉（關掉＝一律審稿卡）", guild=guild)
    @app_commands.choices(value=[app_commands.Choice(name="看狀態", value="status"),
                                 app_commands.Choice(name="打開", value="on"),
                                 app_commands.Choice(name="關掉", value="off")])
    async def autoreply(inter: discord.Interaction, value: app_commands.Choice[str] | None = None):
        if await _gate(inter):
            await _deferred(inter, autoreply_text, value.value if value else "status")

    @tree.command(name="check", description="專案現況（projects.json 登記了 check 的專案；只有一個時不用選，不花 token）", guild=guild)
    @app_commands.describe(project="哪個專案（只有一個專案有 check 時不用填）")
    async def check(inter: discord.Interaction, project: str = ""):
        if await _gate(inter):
            await _deferred(inter, check_text, project.strip())

    @check.autocomplete("project")
    async def check_project(inter: discord.Interaction, current: str):
        return [app_commands.Choice(name=p.get("name", k)[:100], value=k) for k, p in projects.having("check").items()
                if current.lower() in k.lower()][:25]

    def _issue_here(inter, issue: int | None) -> int | None:
        if issue:
            return issue
        w = workers.by_channel(inter.channel_id)
        return int(w["issue"]) if w and workers.kind(w) == "issue" else None     # 回饋串的編號不是 issue

    @tree.command(name="fix", description="開一個全新的 worker 修這張 issue（開 PR、送 Codex 審，不 merge）", guild=guild)
    @app_commands.describe(issue="issue 編號（在 issue 討論串裡可省略）", note="可省略：給 worker 的補充")
    async def fix(inter: discord.Interaction, issue: int | None = None, note: str = ""):
        if not await _gate(inter):
            return
        number = _issue_here(inter, issue)
        if not number:
            await inter.response.send_message("要給 issue 編號（或在那張 issue 的討論串裡打）", ephemeral=True)
            return
        await _deferred(inter, _spawn_text, number, "fix", note)

    @tree.command(name="diag", description="開一個全新的 worker 重新診斷這張 issue", guild=guild)
    @app_commands.describe(issue="issue 編號（在 issue 討論串裡可省略）")
    async def diag(inter: discord.Interaction, issue: int | None = None):
        if not await _gate(inter):
            return
        number = _issue_here(inter, issue)
        if not number:
            await inter.response.send_message("要給 issue 編號（或在那張 issue 的討論串裡打）", ephemeral=True)
            return
        await _deferred(inter, _spawn_text, number, "diagnose", "")

    @tree.command(name="workers", description="在跑的 worker 和今天的紀錄", guild=guild)
    async def workers_cmd(inter: discord.Interaction):
        if await _gate(inter):
            await inter.response.send_message((await asyncio.to_thread(workers.list_text))[:1990],
                                              ephemeral=_quiet(inter))

    @tree.command(name="kill", description="關掉一個 worker（名字或 issue 編號）", guild=guild)
    async def kill(inter: discord.Interaction, target: str):
        if await _gate(inter):
            names = await asyncio.to_thread(workers.kill, target.strip().lstrip("#"))
            await inter.response.send_message(f"🛑 關掉 {', '.join(f'`{n}`' for n in names)}" if names
                                              else f"沒有在跑的 worker 叫「{target}」", ephemeral=_quiet(inter))

    @tree.command(name="system", description="整套系統一鍵關／開（要拔電、搭飛機前關；開機後開）", guild=guild)
    @app_commands.describe(action="off＝收掉 Alex、具名 session、worker，supervisor 不再開；on＝打開；留空看現況",
                           shutdown="關完順便讓 mini 關機（只對 off）")
    @app_commands.choices(action=[app_commands.Choice(name="off 關閉", value="off"),
                                  app_commands.Choice(name="on 開啟", value="on"),
                                  app_commands.Choice(name="status 看現況", value="status")])
    async def system_cmd(inter: discord.Interaction, action: app_commands.Choice[str] | None = None,
                         shutdown: bool = False):
        if not await _gate(inter):
            return
        what = action.value if action else "status"
        if what == "off":
            await inter.response.defer(ephemeral=True, thinking=True)
            text = await asyncio.to_thread(system.turn_off, "Discord /system", shutdown=shutdown)
            log(f"owner 用 /system 關閉整套系統{'（順便關機）' if shutdown else ''}")
            await inter.followup.send(f"關了，回報和「開啟」按鈕貼在 Alex 頻道。\n-# {text.splitlines()[0]}", ephemeral=True)
        elif what == "on":
            await inter.response.defer(ephemeral=_quiet(inter), thinking=True)
            text = await asyncio.to_thread(system.turn_on, "Discord /system")
            log("owner 用 /system 打開整套系統")
            await inter.followup.send(text, ephemeral=_quiet(inter))
        else:
            await inter.response.send_message(await asyncio.to_thread(system.status_text), ephemeral=_quiet(inter))

    @tree.command(name="restart", description="重開 Alex 的 session（接回原本的對話）", guild=guild)
    async def restart(inter: discord.Interaction):
        if await _gate(inter):
            await _deferred(inter, restart_text)

    @tree.command(name="status", description="mini 即時狀態面板：機器、Alex、worker、session、巡檢（每 30 秒自己更新）", guild=guild)
    async def status_cmd(inter: discord.Interaction):
        if not await _gate(inter):
            return
        await inter.response.defer(ephemeral=True, thinking=True)
        home = inter.client.status_channel()
        if home:
            board = common.config().get("status_board") or {}
            if board.get("channel_id") != str(home.id):
                await inter.client.new_board(home)
            await inter.followup.send(f"面板在 {home.mention}，每 30 秒更新", ephemeral=True)
            return
        await inter.client.new_board(inter.channel)
        await inter.followup.send(f"面板在下面，每 30 秒更新。開一個叫 `{common.HUB_CHANNEL}` 的頻道，"
                                  "面板會自己搬過去", ephemeral=True)

    @tree.command(name="reload", description="安全重載 hub：先檢查程式碼、備份狀態，再重開 hubd／儀表板，最後驗收", guild=guild)
    @app_commands.describe(alex="連 Alex 也重開（接回原本的對話；它在跑就等它做完）")
    async def reload_cmd(inter: discord.Interaction, alex: bool = False):
        if await _gate(inter):
            quiet = _quiet(inter)        # 在 #status 打的：結果發到 Alex 頻道，不留在面板上面
            await inter.response.send_message(
                await asyncio.to_thread(reload_text, alex, "" if quiet else str(inter.channel_id)), ephemeral=quiet)

    group = app_commands.Group(name="session", description="具名 session：一個討論串一個常駐 Claude Code 對話")

    @group.command(name="new", description="開一個 session：在頻道打會開同名討論串；在討論串打就綁這個討論串（同名＝接回舊對話）")
    @app_commands.describe(name="小寫英數和 -", model="留空＝config 的 session_model", effort="留空＝config 的 session_effort",
                           folder="~/code 底下的資料夾，沒有就新建；留空＝一般 session")
    @app_commands.choices(model=model_choices, effort=effort_choices)
    async def s_new(inter: discord.Interaction, name: str, model: app_commands.Choice[str] | None = None,
                    effort: app_commands.Choice[str] | None = None, folder: str = ""):
        if not await _gate(inter):
            return
        name = name.strip().lower()
        # 在討論串裡打＝綁這個討論串；在哪個頻道打都一樣：討論串開在 #status 底下（沒有 #status 才開在這裡）
        in_thread = isinstance(inter.channel, discord.Thread)
        home = None if in_thread else (inter.client.status_channel() or inter.channel)
        try:
            if in_thread:
                if workers.by_channel(inter.channel_id):
                    raise named.SessionError("這是 issue 討論串，在這裡講話是跟 worker 講。"
                                             "到 #status 或 Alex 頻道打 /session new，會開一個新的討論串")
                named.check_name_and_channel(name, inter.channel_id, inter.channel.parent_id, named.alex_channels())
            else:
                named.check_name_and_channel(name, home.id, None, named.alex_channels())
            named.precheck(name)          # 已經開著／滿了：在開討論串之前就擋（也還沒建資料夾）
            cwd, created = named.resolve_dir(folder) if folder.strip() else (None, False)
            named.precheck(name, cwd, created)   # 同名但資料夾對不上：一樣在開討論串之前擋
        except named.SessionError as exc:
            await inter.response.send_message(f"沒開：{exc}", ephemeral=True)
            return
        await inter.response.defer(thinking=True, ephemeral=True)
        try:
            thread = inter.channel if in_thread else await inter.client.session_thread(home, name)
        except (discord.HTTPException, AttributeError) as exc:
            await inter.followup.send(f"開討論串失敗（{type(exc).__name__}）", ephemeral=True)
            return
        try:
            await thread.add_user(inter.user)           # 拉 owner 進去：側欄看得到、收得到通知
        except discord.HTTPException:
            pass
        text = await asyncio.to_thread(session_new_text, name, thread.id, thread.parent_id,
                                       model.value if model else None, effort.value if effort else None,
                                       cwd=cwd, created=created)
        if text.startswith("沒開"):
            await inter.followup.send(text[:1990], ephemeral=True)
            return
        await asyncio.to_thread(common.discord_post, text, str(thread.id))
        await inter.followup.send(f"{text.splitlines()[0]} → {thread.mention}", ephemeral=True)

    @group.command(name="list", description="開著的 session")
    async def s_list(inter: discord.Interaction):
        if await _gate(inter):
            await inter.response.send_message((await asyncio.to_thread(named.list_text))[:1990],
                                              ephemeral=_quiet(inter))

    @group.command(name="end", description="結束 session（對話留著，同名 /session new 可接回）")
    @app_commands.describe(name="留空＝這個頻道的 session")
    async def s_end(inter: discord.Interaction, name: str = ""):
        if await _gate(inter):
            await inter.response.send_message(await asyncio.to_thread(session_end_text, name, inter.channel_id),
                                              ephemeral=_quiet(inter))
            await asyncio.to_thread(threads.hide_ended, name, inter.channel_id)   # 先回話：藏起來之後的回覆會把它又叫回來

    @group.command(name="keep", description="一直開著：不會閒置回收、不在了 hub 會自己開回來（on:False 取消）")
    @app_commands.describe(name="留空＝這個頻道的 session", on="True＝一直開著（預設）；False＝取消，閒 6 小時又會先關 tmux")
    async def s_keep(inter: discord.Interaction, name: str = "", on: bool = True):
        if await _gate(inter):
            await inter.response.send_message(await asyncio.to_thread(session_keep_text, name, inter.channel_id, on),
                                              ephemeral=_quiet(inter))

    tree.add_command(group, guild=guild)


def session_new_text(name: str, channel_id, parent_id, model: str | None, effort: str | None,
                     cwd=None, created: bool = False) -> str:
    try:
        entry, resumed = named.create(name, channel_id, parent_id, model, effort, cwd=cwd)
    except named.SessionError as exc:
        return f"沒開：{exc}"
    # 資料夾是 owner 打的（_gate 擋過），信任框可以替他答
    ready = named.wait_ready(named.tmux_name(entry["name"]), trust=bool(entry.get("cwd")))
    verb = "接回" if resumed else "開了"
    tail = "" if ready else "\n⚠️ 45 秒內沒看到輸入框，`/peek` 看一下"
    where = f"，資料夾 `{entry['cwd']}`{'（新建）' if created else ''}" if entry.get("cwd") else ""
    return (f"{verb} session `{entry['name']}`（{entry['model']}／{entry['effort']}）{where}。"
            f"在這裡直接講話就是跟它講；/ctx /peek /stop /compact /model /effort 在這裡用就是對它。"
            f"`/session end` 結束{tail}")


def _bg(fn, *args) -> None:
    """不用等結果的小事（劃掉清單）放背景：slash 指令要在 3 秒內回 Discord。"""
    threading.Thread(target=fn, args=args, daemon=True).start()


def session_end_text(name: str, channel_id, gen: int | None = None) -> str:
    name = name.strip().lower().removeprefix("s-")
    if not name:
        bound = named.by_channel(channel_id)
        name = bound["name"] if bound else ""
    try:
        entry = named.end(name, gen) if name else None
    except named.StaleGeneration as exc:
        return f"清單過期：{exc}，沒動（`/session list` 看現況）"
    if not entry:
        return "沒有開著的 session 可以結束（`/session list` 看清單）"
    if gen is None:                          # 不是從清單按的：清單上那一列要劃掉（按鈕那條路自己會改）
        _bg(named.strike_digest, entry["name"], f"`{entry['name']}` 已結束")
    use = common.transcript_usage(named.transcript(entry))
    ctx = f"，最後 context {common.fmt_k(use['context'])}" if use else ""
    return f"🛑 session `{entry['name']}` 結束了{ctx}。同名 `/session new {entry['name']}` 可以接回這段對話"


def thread_deleted(thread_id: str) -> str | None:
    """討論串被刪了：綁在上面、還開著的 session 結束掉，清單劃掉。回傳結束的名字。"""
    entry = named.by_channel(thread_id)
    if not entry or entry.get("state") != named.ACTIVE:
        return None
    ended = named.end(entry["name"])
    if not ended:
        return None
    log(f"討論串被刪了，結束 session：{ended['name']}")
    named.strike_digest(ended["name"], f"`{ended['name']}` 的討論串被刪了，已結束")
    return ended["name"]


def recover_merges() -> list[str]:
    """上一個 hubd merge 到一半就停了（/reload、當掉）：按鈕放回來、@owner 去 GitHub 看做到哪。"""
    out = []
    for e in merge.interrupted(time.time()):
        pr, repo = e.get("pr"), e.get("repo", "")
        if e.get("channel") and e.get("message_id") and e.get("sha"):
            content = e.get("content") or ""
            text = (verdict.replace_countdown(content, verdict.INTERRUPTED_LINE) if verdict.COUNTDOWN in content
                    else f"{content}\n{verdict.INTERRUPTED_LINE}")
            common.discord_edit(e["channel"], e["message_id"], text=text,
                                components=verdict.buttons(e.get("project", ""), repo, pr, e["sha"], merge="on"))
        common.discord_post(f"{common.owner_mention()}PR #{pr} merge 到一半 hubd 重開了（/reload 或當掉），不知道做到哪："
                            f"先去 GitHub 看 PR 和 main 的狀態；還沒 merge 的話按那則的 Merge 再來一次",
                            e.get("channel") or None, ping_owner=True)
        log(f"上一個 hubd merge 到一半：{repo}#{pr}，按鈕放回來了")
        out.append(f"{repo}#{pr}")
    return out


def session_keep_text(name: str, channel_id, on: bool, gen: int | None = None) -> str:
    name = name.strip().lower().removeprefix("s-")
    if not name:
        bound = named.by_channel(channel_id)
        name = bound["name"] if bound else ""
    if not name:
        return "這個頻道沒有綁 session，打 `/session keep <名字>`（`/session list` 看清單）"
    try:
        entry = named.set_keep(name, on, gen)
    except named.StaleGeneration as exc:
        return f"清單過期：{exc}，沒動（`/session list` 看現況）"
    except named.SessionError as exc:
        return f"沒改：{exc}"
    if on and gen is None:
        _bg(named.strike_digest, entry["name"], f"`{entry['name']}` 設成一直開著")
    if not on:
        return f"`{entry['name']}` 不再一直開著：閒 6 小時會先關 tmux，下一則訊息接回"
    tail = ""
    if not named._alive(named.tmux_name(entry["name"])):
        try:
            if named.ensure_running(entry):
                tail = "，剛才不在，已經開回來了"
        except named.SessionError as exc:
            tail = f"，但現在開不回來（{exc}），supervisor 10 分鐘後會再試"
    return f"`{entry['name']}` 設成一直開著：不會閒置回收，mini 重開或掛掉 hub 也會自己開回來{tail}"


async def forward_button(inter: discord.Interaction, request_id: str, message_id: str) -> None:
    """「轉給」：owner 本人按的才轉（_gate 擋過），轉的是他那則的原文（notify_cli.forward 自己去讀）。"""
    await inter.response.defer()
    if request_id == "none":
        line = "→ 沒轉"
    else:
        got = await asyncio.to_thread(notify_cli.forward, request_id, message_id, str(inter.channel_id))
        line = (f"→ 已轉給 {notify_cli.request_label(got['request'])}：session 讀到會在你那句加眼睛反應"
                if got["ok"] else f"→ 沒轉：{got['why']}")
        log(f"owner 按了轉送：{request_id} ← {message_id}（{'ok' if got['ok'] else got['why']}）")
    await asyncio.to_thread(common.discord_edit, str(inter.channel_id), str(inter.message.id),
                            text=f"{inter.message.content or ''}\n{line}", components=[])


async def digest_button(inter: discord.Interaction, action: str, name: str, gen: int) -> None:
    """每天 session 清單上的「一直開著」／「結束」：做完把那個名字的按鈕拿掉，結果寫在那則訊息最後。
    按鈕綁的是發清單時那一回的 session（gen）：之後同名重開過就不動它。"""
    await inter.response.defer()
    if action == "keep":                     # 世代在 named 的鎖裡核對（不在這裡先看：看完到做之間可能重開）
        result = await asyncio.to_thread(session_keep_text, name, None, True, gen)
    else:
        result = await asyncio.to_thread(session_end_text, name, None, gen)
    ids = [getattr(child, "custom_id", "") or "" for row in (inter.message.components or [])
           for child in getattr(row, "children", [])]
    text = f"{inter.message.content or ''}\n→ {result.splitlines()[0]}"
    await asyncio.to_thread(common.discord_edit, str(inter.channel_id), str(inter.message.id),
                            text=text, components=named.digest_after(ids, name))
    log(f"owner 在 session 清單按了 {action}：{name}")
    if action == "end":
        await asyncio.to_thread(threads.hide_ended, name, None)


async def issue_button(inter: discord.Interaction, action: str, project: str, number: int, rnd: str) -> None:
    """每天舊 issue 清單上的按鈕（issues.py）：做完把那張的按鈕拿掉，結果寫在那則訊息最後。"""
    await inter.response.defer()
    made = getattr(inter.message, "created_at", None)
    if made and time.time() - made.timestamp() > issues.BUTTON_TTL_S:     # 舊清單：看最新的那份再決定
        await inter.followup.send(f"這份清單超過 {issues.BUTTON_TTL_S // 86400} 天了，看最新的清單再按", ephemeral=True)
        return
    try:
        result = await asyncio.to_thread(issues.act, project, number, action, rnd)
    except Exception as exc:  # noqa: BLE001 — gh 一下 502：按鈕留著，可以再按
        await inter.followup.send(f"#{number} 沒做成：{type(exc).__name__}: {str(exc)[:200]}", ephemeral=True)
        return
    ids = [getattr(child, "custom_id", "") or "" for row in (inter.message.components or [])
           for child in getattr(row, "children", [])]
    await asyncio.to_thread(common.discord_edit, str(inter.channel_id), str(inter.message.id),
                            text=f"{inter.message.content or ''}\n→ {result}",
                            components=issues.buttons_after(ids, project, number))
    log(f"owner 在舊 issue 清單按了 {action}：{project}#{number}（{result}）")


# ---------------------------------------------------------------------------
# 具名 session 的訊息：Discord → session、transcript → Discord
# ---------------------------------------------------------------------------

def _download(attachments) -> list[str]:
    paths = []
    named.ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    for att in attachments:
        if att.size > 25_000_000:
            continue
        path = named.ATTACH_DIR / f"{att.id}-{Path(att.filename).name}"
        req = urllib.request.Request(att.url, headers={"User-Agent": "DiscordBot (alex-hub, 0.2)"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            path.write_bytes(resp.read())
        paths.append(str(path))
    return paths


def deliver_text(entry: dict, text: str, attachments) -> str | None:
    """回傳要回給 owner 的話（None＝送進去了，不用多說）。"""
    files = _download(attachments) if attachments else []
    if files:
        text = (text + "\n\n" if text else "") + "（owner 在 Discord 附的檔案：" + "、".join(files) + "）"
    if not text.strip():
        return None
    with _one_at_a_time(named.tmux_name(entry["name"])):
        restarted = named.deliver(entry, text)
    return f"♻️ `{entry['name']}` 剛剛沒在跑，已經接回原本的對話再送進去" if restarted else None


def _one_at_a_time(tmux: str) -> threading.Lock:
    """同一個 session／worker 一次送一則：接回最多要等 45 秒，第二則不能先貼進還沒開好的畫面。"""
    return _delivering.setdefault(tmux, threading.Lock())


def _relay_workers(last_typing: dict) -> None:
    now = time.time()
    for w in list(workers.load().values()):
        if not w.get("channel_id"):
            continue
        running = w.get("state") == workers.RUNNING
        if not running and now - (w.get("ended_at") or 0) > RELAY_AFTER_END_S:
            continue
        for post in named.format_items(workers.take_new(w["name"])):
            common.discord_post(post, w["channel_id"])
        if (running and workers._alive(w["name"]) and session_ctl.busy(w["name"])
                and now - last_typing.get(w["name"], 0) > TYPING_EVERY_S):
            last_typing[w["name"]] = now
            common.discord_typing(w["channel_id"])


def deliver_worker(w: dict, text: str, attachments) -> str | None:
    """owner 在 issue 討論串講話：worker 在跑就貼進去；收掉了就接回同一段對話再貼。"""
    files = _download(attachments) if attachments else []
    if files:
        text = (text + "\n\n" if text else "") + "（owner 在 Discord 附的檔案：" + "、".join(files) + "）"
    if not text.strip():
        return None
    note = None
    with _one_at_a_time(w["name"]):
        w = workers.load().get(w["name"], w)       # 前一則可能剛把它接回來
        if w.get("mode") == "reply":
            # 追問之後的回覆一律要 owner 按：**先**記永久旗標、把還在倒數的改成審稿卡，再把話貼進去
            # （worker 還在跑時以前只貼不記，追問後的提案還能自動送；資安審查第二輪 S9）
            workers.mark_followup(w["name"], time.time())
            for e in user_reply.hold_for_followup(w["name"], int(w.get("issue") or 0), time.time()):
                redraw_manual(e)
        if w.get("state") != workers.RUNNING:
            w = workers.resume(w["name"])
            note = f"♻️ 接回 `{w['name']}` 原本的對話（閒 {common.setting('followup_idle_min')} 分鐘會再收起來）"
        named.paste(w["name"], text)
    return note


def alex_typing_step(pending: dict[str, dict], busy: bool, now: float) -> tuple[list[str], dict[str, dict]]:
    """純函式（有測試）。pending＝{頻道: {"at": owner 講話的時間, "busy_seen", "sent"}}。
    回傳 (這輪要送「輸入中」的頻道, 留下來的 pending)。"""
    out: list[str] = []
    keep: dict[str, dict] = {}
    for ch, st in pending.items():
        age = now - st["at"]
        if age > ALEX_TYPING_MAX_S:
            continue
        if busy:
            st = {**st, "busy_seen": True}
            if now - st.get("sent", 0) >= TYPING_EVERY_S:
                out.append(ch)
                st["sent"] = now
            keep[ch] = st
        elif not st.get("busy_seen") and age <= ALEX_TYPING_START_S:
            keep[ch] = st                 # 還沒開始：再等一下
    return out, keep


def note_alex_message(channel_id: str, now: float | None = None) -> None:
    with _alex_typing_lock:
        _alex_typing[str(channel_id)] = {"at": time.time() if now is None else now}


def _alex_typing_tick() -> None:
    with _alex_typing_lock:
        if not _alex_typing:
            return
        pending = dict(_alex_typing)
    busy = session_ctl.busy()
    out, keep = alex_typing_step(pending, busy, time.time())
    with _alex_typing_lock:
        for ch in list(_alex_typing):
            if _alex_typing[ch]["at"] != pending.get(ch, {}).get("at"):
                continue                  # 這段時間 owner 又講了一句：留新的
            if ch in keep:
                _alex_typing[ch] = keep[ch]
            else:
                del _alex_typing[ch]
    for ch in out:
        common.discord_typing(ch)


def relay_once(last_typing: dict) -> None:
    """transcript 的新文字貼回各自的頻道；session 在跑就顯示「輸入中…」。"""
    _relay_workers(last_typing)
    try:
        _alex_typing_tick()
    except Exception:  # noqa: BLE001 — 「輸入中」失敗不能擋住轉貼
        pass
    for entry in list(named.load().values()):
        if entry.get("state") != named.ACTIVE:
            continue
        items = named.take_new(entry["name"])
        posts = named.format_items(items)
        if posts and items[-1][0] == "final":
            foot = named.footer(entry)
            if foot and len(posts[-1]) + len(foot) + 1 <= 1990:
                posts[-1] += "\n" + foot
            elif foot:
                posts.append(foot)
        for post in posts:                     # 429 在 discord_api 裡等過一次了；其他失敗不重試（逾時重送可能貼兩次）
            if not common.discord_post(post, entry["channel_id"]):
                log(f"session {entry['name']} 的回覆有一段沒貼上 Discord（{len(post)} 字），去 /peek 或 tmux 看")
        tmux = named.tmux_name(entry["name"])
        if (workers._alive(tmux) and session_ctl.busy(tmux)
                and time.time() - last_typing.get(tmux, 0) > TYPING_EVERY_S):
            last_typing[tmux] = time.time()
            common.discord_typing(entry["channel_id"])


def _spawn_text(issue: int, mode: str, note: str) -> str:
    try:
        entry = workers.spawn(default_repo(), issue, mode, note=note, source="owner")
    except workers.WorkerError as exc:
        return f"沒開：{exc}"
    verb = "修" if mode == "fix" else "診斷"
    if entry.get("channel_id"):
        return f"🛠️ 開了 worker `{entry['name']}`（{entry['model']}／{entry['effort']}）{verb} #{issue} → <#{entry['channel_id']}>"
    return (f"🛠️ 開了 worker `{entry['name']}`（{entry['model']}／{entry['effort']}）{verb} #{issue}。"
            f"做完會在這裡回報；`/peek {issue}` 看進度、`/kill {issue}` 停掉")


def reload_text(alex: bool, channel_id: str) -> str:
    """bin/reload 開在獨立的 tmux 裡跑：它會重開 hubd（也就是這個行程），不能是 hubd 的子行程。"""
    from hub import reload as hub_reload
    return hub_reload.start_detached(alex, channel_id)


def redraw_manual(entry: dict) -> None:
    """倒數卡改成等 owner 按的審稿卡（換按鈕、寫原因）；改舊訊息不會通知，另外 @他一則。"""
    if not entry.get("channel") or not entry.get("message_id"):
        return
    common.discord_edit(entry["channel"], entry["message_id"], text=user_reply.card(entry),
                        components=user_reply.buttons(entry["id"], user_reply.digest(entry["identity"], entry["text"])))
    common.discord_post(f"{common.owner_mention()}回覆用戶 …{entry['code']} 沒有自動送（{entry.get('manual_reason', '')}），"
                        "在上面那張卡按「送出」或「不要送」", entry["channel"], ping_owner=True)


SYSTEM_HELD_LINE = f"{verdict.COUNTDOWN}自動 merge 取消了（整套系統關了），要 merge 就按按鈕"


def hold_auto_actions(now: float) -> list[str]:
    """整套系統關著：倒數中的自動 merge、自動回覆都改成等 owner 按，卡片跟著改。回傳 log 行。
    hubd 的兩個倒數迴圈每輪先叫這個再決定要不要送：開機那一刻 hubd 一起來，也不會把過了期限的補送出去。"""
    lines = []
    for e in merge.hold_all(now):
        lines.append(f"系統關著，自動 merge 改成等 owner 按：{e['repo']}#{e['pr']}")
        if e.get("channel") and e.get("message_id"):
            common.discord_edit(e["channel"], e["message_id"],
                                text=verdict.replace_countdown(e.get("content") or "", SYSTEM_HELD_LINE),
                                components=verdict.buttons(e.get("project") or "", e["repo"], e["pr"], e["sha"],
                                                           merge="on"))
    for e in user_reply.disable_pending(now, "整套系統關了，改成等你按"):
        lines.append(f"系統關著，自動回覆改成審稿卡：草稿 {e['id']}")
        redraw_manual(e)
    return lines


def autoreply_text(value: str) -> str:
    if value in ("on", "off"):
        common.set_config("auto_user_reply", value == "on")
    if value == "off":
        for e in user_reply.disable_pending(time.time()):
            redraw_manual(e)
    on = bool(common.setting("auto_user_reply"))
    st = user_reply.stats(time.time())
    return ((f"🟢 自動回覆開著：意圖明確的回饋，卡片貼出 {common.setting('auto_user_reply_after_min')} 分鐘後你沒按「先不要」就送"
             if on else "⚪ 自動回覆關著：回饋一律是審稿卡，你按了才送")
            + f"\n-# 最近 7 天：自動送出 {st['auto_sent']} · 你按「先不要」{st['held']} · 改審稿卡 {st['manual']}"
            + (f" · 送失敗 {st['failed']}" if st["failed"] else ""))


async def send_reply(entry: dict, channel: str, msg_id: str, content: str, how: str) -> None:
    """真的推播（owner 按的和倒數到了的走同一條）：entry 已經是 sending。卡片不能卡在「送出中」。"""
    try:
        res = await asyncio.to_thread(user_reply.send, entry)
    except Exception as exc:  # noqa: BLE001 — 什麼錯都要回 owner
        res = {"ok": False, "unknown": True, "message": type(exc).__name__}
    await asyncio.to_thread(user_reply.finish, entry["id"], res, time.time())
    line = user_reply.result_line(res)
    if how == "auto" and not res.get("ok"):
        line = common.owner_mention() + line
    await asyncio.to_thread(common.discord_edit, channel, msg_id, components=[],
                            text=verdict.replace_headline(content, line))
    if how == "auto" and not res.get("ok"):          # 改舊訊息不會通知，失敗要另外 @他
        await asyncio.to_thread(common.discord_post, line, channel, ping_owner=True)
    common.append_event({"ts": common.now_taipei(), "source": "hubd", "kind": "user_reply",
                         "title": f"{'sent' if res.get('ok') else 'failed'} …{entry['code']}",
                         "meta": {"id": entry["id"], "unknown": bool(res.get("unknown")), "how": how}})


async def reply_button(inter: discord.Interaction, action: str, rid: str, dig: str) -> None:
    """回覆用戶審稿卡的按鈕（呼叫前已經過 _gate）。真正推播只有這裡一條路。"""
    channel, msg_id, content = str(inter.channel_id), str(inter.message.id), inter.message.content or ""
    now = time.time()
    if action == "cancel":
        got = await asyncio.to_thread(user_reply.cancel, rid, dig, now)
        if got == "held":                    # 倒數卡按了先不要：換成一般審稿卡（送出／不要送）
            await inter.response.defer()
            entry = (common.load_json(user_reply.FILE, {}) or {}).get(rid) or {}
            if entry:
                await asyncio.to_thread(common.discord_edit, channel, msg_id, text=user_reply.card(entry),
                                        components=user_reply.buttons(rid, dig))
            log(f"owner 按了先不要：回覆草稿 {rid} 改成等他按")
            return
        if got != "ok":
            await inter.response.send_message(user_reply.REFUSE.get(got, got), ephemeral=True)
            return
        await inter.response.defer()
        await asyncio.to_thread(common.discord_edit, channel, msg_id, components=[],
                                text=verdict.replace_headline(content, user_reply.HEAD_CANCELLED))
        log(f"owner 按了不要送：回覆草稿 {rid}")
        return
    got, entry = await asyncio.to_thread(user_reply.claim, rid, dig, now)
    if got != "ok":
        await inter.response.send_message(user_reply.REFUSE.get(got, got), ephemeral=True)
        return
    await inter.response.defer()
    await asyncio.to_thread(common.discord_edit, channel, msg_id, components=[],
                            text=verdict.replace_headline(content, user_reply.HEAD_SENDING))
    log(f"owner 按了送出：回覆草稿 {rid}（…{entry['code']}）")
    await send_reply(entry, channel, msg_id, content, "manual")


class Hub(discord.Client):
    def __init__(self, guild_id: int):
        # 收訊息只為了具名 session 綁的頻道；message_content 是特權 intent，Discord plugin 本來就要它，
        # 所以這個 bot 在開發者後台已經開著
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.guild = discord.Object(id=guild_id)
        self._off_noticed: dict[str, float] = {}     # 系統關著時每個頻道多久提醒一次（system_off_reply）

    async def setup_hook(self) -> None:
        register(self.tree, self.guild)
        synced = await self.tree.sync(guild=self.guild)
        log(f"伺服器指令已註冊：{', '.join(c.name for c in synced)}")
        # 這個 bot 以前註冊過全域指令（例如別的 bot 程式留下的）想清掉：config 設 "clear_global_commands_once": true，
        # 下次啟動清一次。預設不清——拿一個已經在用的 bot 來接 hub，不能無聲刪掉它的全域指令
        if common.config().get("clear_global_commands_once") and not common.config().get("old_global_commands_cleared"):
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            common.set_config("old_global_commands_cleared", True)
            log("已清掉這個 bot 的全域指令（clear_global_commands_once）")
        self._relay_task = asyncio.create_task(self._relay())
        self._board_task = asyncio.create_task(self._board())
        self._compact_task = asyncio.create_task(self._auto_compact())
        self._kick_task = asyncio.create_task(self._plan_kick())
        self._heard_jobs: set[asyncio.Task] = set()
        self._merge_jobs: set[asyncio.Task] = set()
        try:
            await asyncio.to_thread(recover_merges)
        except Exception as exc:  # noqa: BLE001
            log(f"收拾上一個 hubd 沒跑完的 merge 失敗：{type(exc).__name__}: {exc}")
        self._merge_task = asyncio.create_task(self._auto_merge())
        self._reply_task = asyncio.create_task(self._auto_reply())

    def status_channel(self) -> discord.TextChannel | None:
        guild = self.get_guild(self.guild.id)
        return discord.utils.get(guild.text_channels, name=common.HUB_CHANNEL) if guild else None

    async def session_thread(self, home, name: str) -> discord.Thread:
        """具名 session 的討論串：同名接回、原本的討論串還在 #status 底下就用它，不然開新的。
        （開著又活著的，precheck 已經擋掉了；這裡的 active＝tmux 死了，例如 mini 重開過）"""
        old = named.load().get(name)
        if old:
            try:
                ch = await self.fetch_channel(int(old["channel_id"]))
                if isinstance(ch, discord.Thread) and ch.parent_id == home.id:
                    if ch.archived:
                        await ch.edit(archived=False)
                    return ch
            except (discord.HTTPException, ValueError):
                pass
        return await home.create_thread(name=name, type=discord.ChannelType.public_thread,
                                        auto_archive_duration=10080)

    async def new_board(self, channel) -> None:
        """在 channel 開一則新面板、記下來；舊的那則刪掉（一次只留一個）。"""
        embeds = await asyncio.to_thread(status.embeds)
        msg = await channel.send(embeds=[discord.Embed.from_dict(e) for e in embeds],
                                 allowed_mentions=discord.AllowedMentions.none())
        old = common.config().get("status_board") or {}
        common.set_config("status_board", {"channel_id": str(msg.channel.id), "message_id": str(msg.id)})
        if old:
            try:
                await self.get_partial_messageable(int(old["channel_id"])).get_partial_message(
                    int(old["message_id"])).delete()
            except (discord.HTTPException, KeyError, ValueError):
                pass
        log(f"狀態面板開在 #{getattr(channel, 'name', channel.id)}")

    async def _board(self) -> None:
        """狀態面板：每 30 秒改一次。有 #status 就住那裡，而且永遠在最下面：不在那裡、被刪掉、
        或下面多了別的訊息（開新討論串、有人在主畫面打字）就重貼一則。
        沒有 #status 時只更新 /status 開的那則，被刪掉就停。"""
        last_error = ""
        while True:
            await asyncio.sleep(STATUS_EVERY_S)
            try:
                board = common.config().get("status_board") or {}
                home = self.status_channel()
                buried = home and home.last_message_id and str(home.last_message_id) != board.get("message_id")
                if home and (board.get("channel_id") != str(home.id) or buried):
                    await self.new_board(home)
                    continue
                if not board:
                    continue
                embeds = await asyncio.to_thread(status.embeds)
                await self.get_partial_messageable(int(board["channel_id"])).get_partial_message(
                    int(board["message_id"])).edit(content=None, embeds=[discord.Embed.from_dict(e) for e in embeds])
                last_error = ""
            except discord.NotFound:
                if (common.config().get("status_board") or {}) == board:   # 沒被新的 /status 換掉
                    common.set_config("status_board", None)
                log("狀態面板被刪了" + ("，下一輪在 #status 重開" if self.status_channel() else "，停止更新"))
            except Exception as exc:  # noqa: BLE001 — 面板不能停
                err = f"{type(exc).__name__}: {exc}"
                if err != last_error:
                    log(f"狀態面板更新失敗：{err}")
                last_error = err

    async def _relay(self) -> None:
        last_typing: dict = {}
        last_error = ""
        while True:
            try:
                await asyncio.to_thread(relay_once, last_typing)
                last_error = ""
            except Exception as exc:  # noqa: BLE001 — relay 不能停
                err = f"{type(exc).__name__}: {exc}"
                if err != last_error:          # 同一個錯誤只記一次，不要每 2.5 秒洗一行
                    log(f"relay 失敗：{err}")
                last_error = err
            await asyncio.sleep(RELAY_POLL_S)

    async def _auto_compact(self) -> None:
        """Alex 的 context 到 alex_auto_compact_k 就替它打 /compact（auto_compact_once）。一次只壓一個，壓的時候這裡等著。"""
        last_error = ""
        while True:
            await asyncio.sleep(AUTO_COMPACT_POLL_S)
            try:
                line = await asyncio.to_thread(auto_compact_once)
                if line:
                    log(line)
                    home = self.status_channel()          # 貼 #status：#alex 只留還在等 owner 的事
                    await asyncio.to_thread(common.discord_post, line, str(home.id) if home else None)
                last_error = ""
            except Exception as exc:  # noqa: BLE001 — 這個迴圈不能停
                err = f"{type(exc).__name__}: {exc}"
                if err != last_error:
                    log(f"自動壓縮失敗：{err}")
                last_error = err

    async def _plan_kick(self) -> None:
        """每天 plan_window_anchor（owner 的時區）替他開 5 小時額度窗（plan_kick.once）。"""
        last_error = ""
        while True:
            await asyncio.sleep(plan_kick.POLL_S)
            try:
                out = await asyncio.to_thread(plan_kick.once)
                if out:
                    line, post = out
                    log(line)
                    if post:
                        home = self.status_channel()          # 貼 #status：#alex 只留還在等 owner 的事
                        await asyncio.to_thread(common.discord_post, post, str(home.id) if home else None)
                last_error = ""
            except Exception as exc:  # noqa: BLE001 — 這個迴圈不能停
                err = f"{type(exc).__name__}: {exc}"
                if err != last_error:
                    log(f"開額度窗失敗：{err}")
                last_error = err

    def watch_heard(self, channel_id: str, message_id: str) -> None:
        """owner 回覆了請求：REQUEST_HEARD_S 後還沒有 👀 就在他那句底下說沒人收到（Alex 不會替它接手）。"""
        async def check() -> None:
            await asyncio.sleep(REQUEST_HEARD_S)
            try:
                if await asyncio.to_thread(heard, channel_id, message_id) is False:
                    await asyncio.to_thread(common.discord_post, UNHEARD_NOTE, channel_id, reply_to=message_id)
            except Exception as exc:  # noqa: BLE001
                log(f"看請求回覆有沒有人收到失敗：{type(exc).__name__}: {exc}")
        job = asyncio.create_task(check())
        self._heard_jobs.add(job)
        job.add_done_callback(self._heard_jobs.discard)

    async def on_message(self, msg: discord.Message) -> None:
        if msg.author.bot or str(msg.author.id) != common.owner_discord_id():
            return
        entry = named.by_channel(msg.channel.id)
        if not entry:
            w = await asyncio.to_thread(workers.by_channel, msg.channel.id)
            if not w:
                alex = await asyncio.to_thread(named.alex_channels)
                if str(msg.channel.id) in alex or str(getattr(msg.channel, "parent_id", "") or "") in alex:
                    ref = str(getattr(msg.reference, "message_id", "") or "") if msg.reference else ""
                    if ref and await asyncio.to_thread(request_reply_target, str(msg.channel.id), ref):
                        self.watch_heard(str(msg.channel.id), str(msg.id))    # 給等那則的 session，plugin 不送 Alex
                    elif await asyncio.to_thread(system.is_off):
                        await self.system_off_reply(msg, alex=True)       # Alex 關著，沒有 plugin 收這句
                    else:
                        note_alex_message(str(msg.channel.id))    # Discord plugin 收；hubd 只管「輸入中」
                return
            if w.get("state") != workers.RUNNING and await asyncio.to_thread(system.is_off):
                await self.system_off_reply(msg)
                return
            try:
                note = await asyncio.to_thread(deliver_worker, w, msg.content, msg.attachments)
            except Exception as exc:  # noqa: BLE001
                await msg.reply(f"送不進去：{type(exc).__name__}: {exc}", mention_author=False)
                return
            if note:
                await msg.reply(note, mention_author=False)
            return
        if entry.get("state") != named.ACTIVE:
            await msg.reply(f"session `{entry['name']}` 已經結束了，`/session new {entry['name']}` 接回來",
                            mention_author=False)
            return
        if await asyncio.to_thread(system.is_off):
            await self.system_off_reply(msg)
            return
        try:
            note = await asyncio.to_thread(deliver_text, entry, msg.content, msg.attachments)
        except Exception as exc:  # noqa: BLE001
            await msg.reply(f"送不進去：{type(exc).__name__}: {exc}", mention_author=False)
            return
        if note:
            await msg.reply(note, mention_author=False)

    async def system_off_reply(self, msg: discord.Message, alex: bool = False) -> None:
        """系統關著時 owner 在 Alex 頻道／session、worker 討論串講話：回一句附「開啟」按鈕（同一個頻道 5 分鐘一次）。"""
        key, now = str(msg.channel.id), time.time()
        if now - self._off_noticed.get(key, 0) < 300:
            return
        self._off_noticed[key] = now
        tail = "打開前 2 小時內在這裡打的，打開後會補給 Alex；更早的不會" if alex else "打開後再講一次"
        await asyncio.to_thread(common.discord_post, f"{system.OFF_NOTE}，這句沒有人收（{tail}）。按下面打開",
                                key, system.on_button(), reply_to=str(msg.id))

    async def on_interaction(self, inter: discord.Interaction) -> None:
        """按鈕。slash command 由 CommandTree 處理，這裡只接 hub:reply／hub:merge／hub:hold／hub:sess／hub:fwd／hub:iss／hub:system（其他按鈕是 Discord plugin 的，不碰）。"""
        if inter.type != discord.InteractionType.component:
            return
        custom_id = (inter.data or {}).get("custom_id", "")
        if custom_id == system.ON_BUTTON:
            if await _gate(inter):
                await inter.response.defer()
                text = await asyncio.to_thread(system.turn_on, "Discord 按鈕")
                log("owner 按了「開啟整套系統」")
                await asyncio.to_thread(common.discord_edit, str(inter.channel_id), str(inter.message.id),
                                        text=f"{inter.message.content or ''}\n→ {text.splitlines()[0][:300]}",
                                        components=[])
            return
        fwd = notify_cli.parse_forward_button(custom_id)
        if fwd:
            if await _gate(inter):
                await forward_button(inter, *fwd)
            return
        pick = named.parse_digest_button(custom_id)
        if pick:
            if await _gate(inter):
                await digest_button(inter, *pick)
            return
        iss = issues.parse_button(custom_id)
        if iss:
            if await _gate(inter):
                await issue_button(inter, *iss)
            return
        reply = user_reply.parse_button(custom_id)
        if reply:
            if await _gate(inter):
                await reply_button(inter, *reply)
            return
        parsed = verdict.parse_button(custom_id)
        if not parsed or not await _gate(inter):
            return
        action, project, pr, sha = parsed
        repo = (projects.having("issues").get(project) or {}).get("repo")
        if not repo:
            await inter.response.send_message(f"不認得專案 `{project}`", ephemeral=True)
            return
        channel, msg_id, content = str(inter.channel_id), str(inter.message.id), inter.message.content or ""
        if action == "hold":
            got = await asyncio.to_thread(merge.hold, repo, pr, sha, time.time())
            if got != "held":
                await inter.response.send_message({
                    "running": f"PR #{pr} 已經開始 merge 了，來不及停",
                    "stale": "這是舊的報告，按最新那則",
                    "held": "已經取消過了"}.get(got, f"PR #{pr} 沒有在倒數"), ephemeral=True)
                return
            await inter.response.defer()
            await asyncio.to_thread(common.discord_edit, channel, msg_id,
                                    text=verdict.replace_countdown(content, verdict.HELD_LINE),
                                    components=verdict.buttons(project, repo, pr, sha, merge="on"))
            log(f"owner 按了先不要：{repo}#{pr}")
            return
        got = await asyncio.to_thread(merge.start_manual, repo, pr, sha, time.time(), project=project,
                                      channel=channel, message_id=msg_id, content=content)
        if got != "ok":
            await inter.response.send_message(f"PR #{pr} 已經在 merge 了" if got == "running"
                                              else "這是舊的報告，按最新那則", ephemeral=True)
            return
        await inter.response.defer()          # 按鈕：先回「收到」（不另外顯示訊息），下面自己改那則
        log(f"owner 按了 merge：{repo}#{pr} @ {sha[:7]}")
        await self.run_merge(project, repo, pr, sha, channel, msg_id, content, auto=False)

    async def run_merge(self, project: str, repo: str, pr: int, sha: str, channel: str, msg_id: str,
                        content: str, *, auto: bool) -> None:
        """owner 按的（auto=False）和倒數到了的（auto=True）走同一條：merges.json 已經是 running。"""
        await asyncio.to_thread(common.discord_edit, channel, msg_id,
                                components=verdict.buttons(project, repo, pr, sha, merge="busy"))
        start = (f"⏱️ 倒數到了沒等到你，開始自動 merge PR #{pr}（檢查跟你按的一樣：先看 CI 和 main）" if auto
                 else f"🔄 收到，開始 merge PR #{pr}：先看 CI 和 main")
        await asyncio.to_thread(common.discord_post, start, channel)
        try:
            res = await asyncio.to_thread(merge.run, repo, pr, sha, lambda t: common.discord_post(t, channel))
        except Exception as exc:  # noqa: BLE001 — 什麼錯都要回 owner，按鈕不能卡在「merge 中」
            log(f"merge {repo}#{pr} 失敗：{type(exc).__name__}: {exc}")
            res = merge.Result("retry", f"途中出錯（{type(exc).__name__}: {str(exc)[:200]}）", head=sha)
        await asyncio.to_thread(merge.finish, repo, pr, res.state, time.time())
        head = res.headline(pr)
        auto_line = (verdict.AUTO_LINE if res.state == "merged" else verdict.AUTO_FAILED_LINE) if auto else ""
        text = verdict.replace_countdown(verdict.replace_headline(content, head), auto_line)   # 沒 merge 成就不要寫成「hub 自己 merge 的」
        await asyncio.to_thread(
            common.discord_edit, channel, msg_id, text=text,
            components=verdict.buttons(project, repo, pr, res.head, merge="on" if res.state == "retry" else "off"))
        tail = "\n-# 同一個告警之後再出現，watcher 會重開這張 issue" if res.state == "merged" else ""
        await asyncio.to_thread(common.discord_post, head + tail, channel)
        common.append_event({"ts": common.now_taipei(), "source": "hubd", "kind": "merge",
                             "title": f"{repo}#{pr} {res.state}",
                             "meta": {"how": "auto" if auto else "manual", "sha": res.merge_sha[:7],
                                      "deploy": res.deploy, "why": res.why[:200]}})

    async def _auto_merge(self) -> None:
        """倒數到了的自動 merge（merges.json，owner 11/2：「我 10 分鐘沒回就讓它自己 merge」）。"""
        last_error = ""
        while True:
            await asyncio.sleep(AUTO_MERGE_POLL_S)
            try:
                if await asyncio.to_thread(system.is_off):
                    for line in await asyncio.to_thread(hold_auto_actions, time.time()):
                        log(line)
                    continue
                for e in await asyncio.to_thread(merge.take_due, time.time()):
                    log(f"倒數到了，自動 merge：{e['repo']}#{e['pr']} @ {e['sha'][:7]}")
                    job = asyncio.create_task(self.run_merge(e.get("project", ""), e["repo"], e["pr"], e["sha"],
                                                             e["channel"], e["message_id"], e.get("content", ""),
                                                             auto=True))
                    self._merge_jobs.add(job)              # 留著參照，不然 task 可能被回收
                    job.add_done_callback(self._merge_jobs.discard)
                last_error = ""
            except Exception as exc:  # noqa: BLE001 — 迴圈不能停
                err = f"{type(exc).__name__}: {exc}"
                if err != last_error:
                    log(f"自動 merge 迴圈失敗：{err}")
                last_error = err

    async def _auto_reply(self) -> None:
        """倒數到了的自動回覆（owner 11/11：意圖明確就回一則）。卡片內容從 entry 重組，不靠記住的訊息。"""
        last_error = ""
        while True:
            await asyncio.sleep(AUTO_MERGE_POLL_S)
            try:
                if await asyncio.to_thread(system.is_off):
                    for line in await asyncio.to_thread(hold_auto_actions, time.time()):
                        log(line)
                    continue
                while got := await asyncio.to_thread(user_reply.take_one, time.time(), workers.reply_risk):
                    what, e = got
                    if what == "manual":
                        log(f"自動回覆改成審稿卡：草稿 {e['id']}（{e.get('manual_reason', '')}）")
                        await asyncio.to_thread(redraw_manual, e)
                        continue
                    # 送的必須是 owner 在 Discord 上看到的那張：按鈕雜湊和全文都對得上才送
                    message = await asyncio.to_thread(
                        common.discord_api, "GET", f"/channels/{e['channel']}/messages/{e['message_id']}")
                    if not user_reply.card_matches(e, message):
                        log(f"自動回覆草稿 {e['id']} 跟 Discord 上的卡對不上（或讀不到卡），不送")
                        await asyncio.to_thread(user_reply.reject_changed, e["id"], time.time())
                        await asyncio.to_thread(common.discord_post, f"🔴 {common.owner_mention()}回覆用戶 …{e['code']}"
                                                "：要送的內容跟卡片對不上（或讀不到卡片），**沒送**。要回請再提一次",
                                                e["channel"], ping_owner=True)
                        continue
                    log(f"倒數到了，自動回覆：草稿 {e['id']}（…{e['code']}，回饋 #{e.get('feedback_id')}）")
                    content = user_reply.card(e)
                    await asyncio.to_thread(common.discord_edit, e["channel"], e["message_id"], components=[],
                                            text=verdict.replace_headline(content, user_reply.HEAD_AUTO_SENDING))
                    await send_reply(e, e["channel"], e["message_id"], content, "auto")
                last_error = ""
            except Exception as exc:  # noqa: BLE001 — 迴圈不能停
                err = f"{type(exc).__name__}: {exc}"
                if err != last_error:
                    log(f"自動回覆迴圈失敗：{err}")
                last_error = err

    async def on_raw_thread_delete(self, payload) -> None:
        """session 的討論串被刪了：沒地方跟 owner 講話了，結束它（對話留著，同名 /session new 接回、開新的討論串）。
        不然登記一直開著、每天清單列成 unknown（2026-11-20 實際發生過）。"""
        try:
            await asyncio.to_thread(thread_deleted, str(payload.thread_id))
        except Exception as exc:  # noqa: BLE001
            log(f"討論串刪除的善後失敗：{type(exc).__name__}: {exc}")

    async def on_ready(self) -> None:
        _state["discord"] = True
        log(f"Discord 連上了（{self.user}）")

    async def on_disconnect(self) -> None:
        _state["discord"] = False

    async def on_resumed(self) -> None:
        # 斷線後多半是 RESUME 回來，不會再觸發 on_ready（10/26 斷網後 /health 一直說 false）
        _state["discord"] = True


def main() -> int:
    threading.Thread(target=serve_intake, daemon=True).start()
    token = common._discord_token()
    channel = common.config().get("notify_channel_id")
    if not (token and channel and common.owner_discord_id()):
        log("缺 Discord token／notify_channel_id／owner 的 ID，只開收件口")
        threading.Event().wait()
    guild_id = wait_for_guild(channel)
    Hub(guild_id).run(token)          # discord.py 的 log 進 launchd 的 hubd.log
    return 0


def wait_for_guild(channel: str, sleep=time.sleep, now=time.time) -> int:
    """開機時 DNS 要 1～4 分鐘才好：以前查不到就當掉，launchd 每 10 秒重開，一次開機當 20 次、
    log 灌 67 行 traceback，收件口也跟著斷（2026-11-20 審查）。網路不通就等，一分鐘記一行；
    其他錯（token 錯、頻道不見）照舊讓它當掉，log 看得到。"""
    started, last_note = now(), 0.0
    while True:
        try:
            return int(_api(f"/channels/{channel}")["guild_id"])
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, OSError) as exc:
            if now() - last_note >= 60:
                log(f"Discord 還連不上（{getattr(exc, 'reason', exc)}），等網路，已等 {int(now() - started)} 秒")
                last_note = now()
            sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
