"""session 的 discord-notify skill 呼叫這裡（Discord token 只在 mini）。

    printf 內文 | python -m hub.notify_cli send [--channel 名字]   → 印訊息 id
    python -m hub.notify_cli archive <訊息 id> [--channel 名字]    → 印 {"archived": 新 id, "deleted": bool, "review": slug 或 null}
    python -m hub.notify_cli replies <訊息 id> [--ack] [--channel 名字] → 印 [{"id", "content", "ts"}]：owner 用「回覆」回這則的訊息

回覆通道（owner 2026-11-17：「I reply the msg and said yes it did not sent back to you」）：session 發完請求後
在背景輪詢 replies，owner 在 Discord 回覆那則請求就會傳回 session。只認白名單那一個人、而且必須是
回覆（message_reference）**這一則**；--ack 會在讀到的回覆加 👀，讓他知道 session 收到了。

代轉（owner 2026-11-17：「為何沒有代轉？」）：他直接打在頻道、沒按「回覆」時，Alex 用 offer_forward 在那句下面
貼「轉給哪一則」按鈕；**他本人按了**（hubd 的 _gate），hub 才在 FORWARDS 記一筆（請求 id → 他那則的 id）。
檔案裡**不存字**：replies 交出去之前每次都回 Discord 讀那則，要是他本人打的、而且在請求之後才打的才算，字也是那時讀的。
所以檔案被改，最多只能指向「他在請求之後真的打過的某一句」；FORWARDS 和寫它的函式由 guard_secrets 的 hook 擋著，
跟審稿中的回覆同一級（擋意外，不擋同一個 macOS 使用者處心積慮的繞路：README「殘餘風險」）。
請求只認這個 hub 的 bot 發的（_bot_id）：別的 bot、webhook 混不進候選。

做完的請求移到 #archive（owner 2026-11-05）：Discord 不能搬訊息，所以是複製一份、再刪原本的。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time

from hub import common

ARCHIVE_CHANNEL = "archive"
DONE_MARK = "✅"
REVIEW_PREFIX = "審查："
_REVIEW_SLUG = re.compile(r"^審查：.*?/(\d+-\d+)/", re.MULTILINE)


def review_slug(text: str) -> str | None:
    found = _REVIEW_SLUG.search(text)
    return found.group(1) if found else None


def archived_text(text: str) -> str:
    """加上 ✅、拿掉審查連結（頁面跟著清掉了，留著只是死連結）。"""
    kept = [line for line in text.splitlines() if not line.startswith(REVIEW_PREFIX)]
    return f"{DONE_MARK} " + "\n".join(kept)


def archive(message_id: str, source: str | None = None) -> dict | None:
    """只搬 bot 自己發的訊息；複製失敗就不刪原本的。"""
    source = source or common.config().get("notify_channel_id")
    msg = common.discord_api("GET", f"/channels/{source}/messages/{message_id}")
    if not msg or not (msg.get("author") or {}).get("bot"):
        return None
    # config 優先：頻道列表 API 只有 10 次／分鐘，跟 hubd 共用，限流時查起來是空的
    dest = common.config().get("archive_channel_id") or common.discord_channel_named(ARCHIVE_CHANNEL)
    if not dest:
        return None
    text = msg.get("content") or ""
    copied = common.discord_post(archived_text(text), dest)
    if not copied:
        return None
    deleted = common.discord_api("DELETE", f"/channels/{source}/messages/{message_id}") is not None
    return {"archived": copied, "deleted": deleted, "review": review_slug(text)}


SEEN_MARK = "👀"
_SNOWFLAKE = re.compile(r"^\d{5,25}$")


REQUEST_HEAD = re.compile(r"^\*\*(?P<kind>[^*\n]{1,40})\*\*｜來自 (?P<where>[^｜\n]{1,40})｜PID (?P<pid>[^\n]{1,40})")
FORWARDS = common.STATE_DIR / "notify_forwards.json"
FORWARDS_LOCK = common.STATE_DIR / "notify_forwards.lock"
FORWARD_RE = re.compile(r"hub:fwd:(\d{5,25}|none):(\d{5,25})")
PENDING_MAX_AGE_S = 3 * 86400          # 再舊的多半是忘了跑 done.sh，不拿來當候選
FORWARD_KEEP_S = 14 * 86400
PENDING_MAX = 4


def snowflake_ts(message_id: str) -> float:
    return ((int(message_id) >> 22) + 1420070400000) / 1000


_bot: dict[str, str] = {}


def _bot_id() -> str | None:
    """這個 hub 的 bot 自己的 user id（問一次記著）。"""
    if "id" not in _bot:
        me = common.discord_api("GET", "/users/@me")
        if isinstance(me, dict) and me.get("id"):
            _bot["id"] = str(me["id"])
    return _bot.get("id")


def parse_request(msg: dict | None, bot_id: str | None) -> dict | None:
    """這個 hub 的 bot（bot_id）發的「**Merge 請求**｜來自 mbp｜PID 13965」那種請求（notify.py 的 compose）；
    其他訊息、或不知道自己的 bot id（查 /users/@me 失敗）都是 None：寧可不轉，不放行別的 bot。"""
    if not isinstance(msg, dict) or not bot_id:
        return None
    author = msg.get("author") or {}
    if not author.get("bot") or str(author.get("id")) != str(bot_id):
        return None
    text = msg.get("content") or ""
    m = REQUEST_HEAD.match(text)
    if not m or not _SNOWFLAKE.match(str(msg.get("id") or "")):
        return None
    desc = next((line[3:].strip() for line in text.splitlines() if line.startswith("說明：")), "")
    return {"id": str(msg["id"]), "kind": m["kind"].strip(), "where": m["where"].strip(),
            "pid": m["pid"].strip(), "desc": desc}


def pending_requests(source: str | None = None, now: float | None = None) -> list[dict]:
    """Alex 頻道裡還在等 owner 的請求（做完的 done.sh 會搬到 #archive，留在這裡的就是還在等），新的在前。"""
    source = source or common.config().get("notify_channel_id")
    now = time.time() if now is None else now
    msgs = common.discord_api("GET", f"/channels/{source}/messages?limit=50") if source else None
    bot = _bot_id()
    if not isinstance(msgs, list) or not bot:
        return []
    found = [r for r in (parse_request(m, bot) for m in msgs) if r and now - snowflake_ts(r["id"]) < PENDING_MAX_AGE_S]
    return sorted(found, key=lambda r: -int(r["id"]))[:PENDING_MAX]


def request_label(req: dict) -> str:
    return f"**{req['kind']}**｜{req['where']}｜PID {req['pid']}"


def forward_prompt(reqs: list[dict]) -> str:
    """純函式（有測試）：offer_forward 貼的那則。按鈕（forward_buttons）上只放編號和種類（label 最多 80 字）。"""
    lines = ["這句要轉給哪一則請求？按了才轉，session 讀到會在你那句加眼睛反應"]
    for i, req in enumerate(reqs, 1):
        desc = req["desc"] if len(req["desc"]) <= 70 else req["desc"][:69] + "…"
        lines.append(f"{i}. {request_label(req)}" + (f" — {desc}" if desc else ""))
    return "\n".join(lines)


def forward_buttons(reqs: list[dict], message_id: str) -> list:
    row = [{"type": 2, "style": 1, "custom_id": f"hub:fwd:{r['id']}:{message_id}",
            "label": f"轉給 {i}. {r['kind']}（{r['where']}）"[:80]} for i, r in enumerate(reqs, 1)]
    row.append({"type": 2, "style": 2, "custom_id": f"hub:fwd:none:{message_id}", "label": "都不是"})
    return [{"type": 1, "components": row[:5]}]


def parse_forward_button(custom_id: str) -> tuple[str, str] | None:
    m = FORWARD_RE.fullmatch(custom_id or "")
    return (m.group(1), m.group(2)) if m else None


def _forwards_update(fn):
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(FORWARDS_LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = common.load_json(FORWARDS, {})
        out = fn(data)
        tmp = FORWARDS.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # 裡面是 owner 打的字
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        tmp.replace(FORWARDS)
        return out


def forward(request_id: str, message_id: str, source: str | None = None, now: float | None = None) -> dict:
    """owner 按了「轉給」：把他那則（要是他本人打的）記成那則請求的回覆。回傳 {"ok", "why", "request"}。"""
    source = source or common.config().get("notify_channel_id")
    now = time.time() if now is None else now
    owner = common.owner_discord_id()
    if not (source and owner and _SNOWFLAKE.match(str(request_id)) and _SNOWFLAKE.match(str(message_id))):
        return {"ok": False, "why": "缺設定或 id 不對"}
    msg = common.discord_api("GET", f"/channels/{source}/messages/{message_id}")
    if not msg or str((msg.get("author") or {}).get("id")) != owner:
        return {"ok": False, "why": "那句不是你在這個頻道打的（或已經刪掉了）"}
    req = parse_request(common.discord_api("GET", f"/channels/{source}/messages/{request_id}"), _bot_id())
    if not req:
        return {"ok": False, "why": "那則請求已經結束了（移到 #archive）或不是請求"}
    if int(message_id) <= int(request_id):
        return {"ok": False, "why": "那句比請求還早打，不是在回它"}
    record = {"id": str(msg["id"]), "channel": str(source)}          # 不存字：replies 每次回 Discord 讀

    def add(data: dict) -> None:
        for rid in [k for k in data if not _SNOWFLAKE.match(k) or now - snowflake_ts(k) > FORWARD_KEEP_S]:
            data.pop(rid)
        got = data.setdefault(str(request_id), [])
        if record["id"] not in {r.get("id") for r in got}:
            got.append(record)
    _forwards_update(add)
    return {"ok": True, "why": "", "request": req}


def forwarded(message_id: str) -> list[dict]:
    return list(common.load_json(FORWARDS, {}).get(str(message_id)) or [])


def replies(message_id: str, source: str | None = None, *, ack: bool = False) -> list[dict]:
    """owner 用 Discord「回覆」回 message_id 的訊息，舊的在前。別人的、沒有回覆這一則的都不算。"""
    if not _SNOWFLAKE.match(str(message_id)):
        return []
    source = source or common.config().get("notify_channel_id")
    owner = common.owner_discord_id()
    if not source or not owner:
        return []
    msgs = common.discord_api("GET", f"/channels/{source}/messages?after={message_id}&limit=100")
    if not isinstance(msgs, list):
        return []
    out = []
    for m in sorted(msgs, key=lambda m: int(m.get("id") or 0)):
        ref = str((m.get("message_reference") or {}).get("message_id") or "")
        if str((m.get("author") or {}).get("id")) != owner or ref != str(message_id):
            continue
        out.append({"id": str(m["id"]), "content": m.get("content") or "", "ts": m.get("timestamp")})
        if ack:
            common.discord_api("PUT", f"/channels/{source}/messages/{m['id']}/reactions/%F0%9F%91%80/@me")
    seen = {r["id"] for r in out}
    for r in forwarded(message_id):           # 他沒按回覆、直接打在頻道，再按「轉給」的
        rid, channel = str(r.get("id") or ""), str(r.get("channel") or "")
        if (rid in seen or not _SNOWFLAKE.match(rid) or channel != str(source) or int(rid) <= int(message_id)
                or snowflake_ts(rid) - snowflake_ts(message_id) > FORWARD_KEEP_S):
            continue
        m = common.discord_api("GET", f"/channels/{channel}/messages/{rid}")    # 每次重讀：要是他本人打的
        if not isinstance(m, dict) or str((m.get("author") or {}).get("id")) != owner:
            continue
        seen.add(rid)
        out.append({"id": rid, "content": m.get("content") or "", "ts": m.get("timestamp"), "forwarded": True})
        if ack:
            common.discord_api("PUT", f"/channels/{channel}/messages/{rid}/reactions/%F0%9F%91%80/@me")
    return sorted(out, key=lambda r: int(r["id"]))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    send = sub.add_parser("send")
    send.add_argument("--channel")
    arch = sub.add_parser("archive")
    arch.add_argument("message_id")
    arch.add_argument("--channel")
    rep = sub.add_parser("replies")
    rep.add_argument("message_id")
    rep.add_argument("--ack", action="store_true")
    rep.add_argument("--channel")
    args = ap.parse_args()

    channel = None
    if args.channel:
        channel = common.discord_channel_named(args.channel)
        if not channel:
            print(f"沒有 #{args.channel} 這個頻道", file=sys.stderr)
            return 1
    if args.cmd == "replies":
        print(json.dumps(replies(args.message_id, channel, ack=args.ack), ensure_ascii=False))
        return 0
    if args.cmd == "send":
        sent = common.discord_post(sys.stdin.read(), channel)
        print(sent or "FAILED")
        return 0 if sent else 1
    result = archive(args.message_id, channel)
    if not result:
        print("搬不了：訊息不存在、不是 bot 發的、或 #archive 發不進去", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
