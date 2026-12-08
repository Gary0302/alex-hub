"""代轉：owner 沒按「回覆」、直接打在頻道的話，按「↪ 轉給」之後等回覆的 session 也收得到。不碰 Discord。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, event_channel, notify_cli  # noqa: E402

OWNER, ALEX_CH = "42", "1400000000000000007"
# snowflake 時間：((id >> 22) + 1420070400000) / 1000
NOW = 1794900000.0


def _sf(ts: float, n: int = 0) -> str:
    return str(((int(ts * 1000) - 1420070400000) << 22) + n)


REQ_ID, OLD_REQ, OWNER_MSG, OTHER_MSG = _sf(NOW - 600, 1), _sf(NOW - 5 * 86400, 2), _sf(NOW - 60, 3), _sf(NOW - 30, 4)


BOT = "555"


def _req(mid, kind="Merge 請求", where="mbp", pid="13965", desc="#458 改好了", author=BOT):
    return {"id": mid, "author": {"id": author, "bot": True},
            "content": f"**{kind}**｜來自 {where}｜PID {pid}\n審查：<http://x>\n說明：{desc}\n原因：要你按"}


@pytest.fixture
def discord(monkeypatch, tmp_path):
    msgs = {REQ_ID: _req(REQ_ID), OLD_REQ: _req(OLD_REQ, pid="1"),
            OWNER_MSG: {"id": OWNER_MSG, "author": {"id": OWNER}, "content": "merge allow", "timestamp": "2026-11-17T07:14:00Z"},
            OTHER_MSG: {"id": OTHER_MSG, "author": {"id": "7"}, "content": "merge allow"}}
    calls = []

    def api(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET" and path == "/users/@me":
            return {"id": BOT}
        if method == "GET" and path.startswith(f"/channels/{ALEX_CH}/messages?limit"):
            return sorted(msgs.values(), key=lambda m: -int(m["id"]))
        if method == "GET" and "?after=" in path:
            return []
        if method == "GET":
            return msgs.get(path.rsplit("/", 1)[-1])
        if method == "POST":
            return {"id": "777"}
        return {}
    monkeypatch.setattr(common, "discord_api", api)
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": ALEX_CH})
    monkeypatch.setattr(common, "owner_discord_id", lambda: OWNER)
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(common, "append_event", lambda r: None)
    monkeypatch.setattr(notify_cli, "FORWARDS", tmp_path / "f.json")
    monkeypatch.setattr(notify_cli, "FORWARDS_LOCK", tmp_path / "f.lock")
    monkeypatch.setattr(notify_cli.time, "time", lambda: NOW)
    monkeypatch.setattr(notify_cli, "_bot", {})
    return msgs, calls


def test_request_header_is_parsed_and_other_messages_are_not():
    assert notify_cli.parse_request(_req(REQ_ID), BOT) == {"id": REQ_ID, "kind": "Merge 請求", "where": "mbp",
                                                           "pid": "13965", "desc": "#458 改好了"}
    assert notify_cli.parse_request({**_req(REQ_ID), "author": {"id": OWNER}}, BOT) is None  # 不是 bot 發的
    assert notify_cli.parse_request(_req(REQ_ID, author="999"), BOT) is None               # 別的 bot
    assert notify_cli.parse_request(_req(REQ_ID), None) is None                            # 不知道自己是誰：不放行
    assert notify_cli.parse_request({**_req(REQ_ID), "content": "✅ " + _req(REQ_ID)["content"]}, BOT) is None
    assert notify_cli.parse_request(None, BOT) is None


def test_pending_requests_skip_stale_ones(discord):
    assert [r["id"] for r in notify_cli.pending_requests()] == [REQ_ID]


def test_forward_records_owners_own_text_and_replies_return_it_with_ack(discord):
    msgs, calls = discord
    got = notify_cli.forward(REQ_ID, OWNER_MSG)
    assert got["ok"] and got["request"]["pid"] == "13965"
    assert notify_cli.forward(REQ_ID, OWNER_MSG)["ok"]                    # 按兩次不會記兩筆
    out = notify_cli.replies(REQ_ID, ack=True)
    assert out == [{"id": OWNER_MSG, "content": "merge allow", "ts": "2026-11-17T07:14:00Z", "forwarded": True}]
    assert ("PUT", f"/channels/{ALEX_CH}/messages/{OWNER_MSG}/reactions/%F0%9F%91%80/@me", None) in calls
    assert notify_cli.replies(OLD_REQ) == []                             # 只交給按的那一則


@pytest.mark.parametrize("request_id,message_id,why", [
    (REQ_ID, OTHER_MSG, "不是你"),                     # 別人的話（或 bot 代貼的）不能轉
    ("99999999", OWNER_MSG, "已經結束"),                 # 請求已經搬到 #archive
    (OWNER_MSG, OWNER_MSG, "已經結束"),                   # 「請求」其實是 owner 自己的訊息
    ("abc", OWNER_MSG, "id 不對"),
])
def test_forward_refuses(discord, request_id, message_id, why):
    got = notify_cli.forward(request_id, message_id)
    assert not got["ok"] and why in got["why"]
    assert notify_cli.forwarded(REQ_ID) == []


def test_forward_buttons_fit_discord_and_parse_back():
    reqs = [notify_cli.parse_request(_req(_sf(NOW, i), desc="x" * 200), BOT) for i in range(4)]
    rows = notify_cli.forward_buttons(reqs, OWNER_MSG)
    buttons = rows[0]["components"]
    assert len(rows) == 1 and len(buttons) == 5 and all(len(b["label"]) <= 80 for b in buttons)
    assert notify_cli.parse_forward_button(buttons[0]["custom_id"]) == (reqs[0]["id"], OWNER_MSG)
    assert notify_cli.parse_forward_button(buttons[-1]["custom_id"]) == ("none", OWNER_MSG)
    assert notify_cli.parse_forward_button("hub:fwd:1;rm:2") is None
    text = notify_cli.forward_prompt(reqs)
    assert text.count("**Merge 請求**") == 4 and "…" in text and len(text) < 1900


def test_offer_forward_posts_buttons_under_owners_message(discord):
    msgs, calls = discord
    text = event_channel.tool_offer_forward(OWNER_MSG)
    assert "已在他那句下面貼了轉送按鈕" in text and "PID 13965" in text
    post = next(body for method, path, body in calls if method == "POST")
    assert post["message_reference"]["message_id"] == OWNER_MSG
    assert post["allowed_mentions"] == {"parse": [], "replied_user": False}
    assert post["components"][0]["components"][0]["custom_id"] == f"hub:fwd:{REQ_ID}:{OWNER_MSG}"


def test_offer_forward_refuses_other_peoples_messages_and_quiet_channels(discord):
    msgs, _ = discord
    assert "只能轉 owner" in event_channel.tool_offer_forward(OTHER_MSG)
    assert "只能轉 owner" in event_channel.tool_offer_forward("123456")
    msgs.pop(REQ_ID)
    assert "沒有在等回覆的請求" in event_channel.tool_offer_forward(OWNER_MSG)


def test_offer_forward_says_a_real_reply_needs_nothing(discord):
    msgs, _ = discord
    msgs[OWNER_MSG]["message_reference"] = {"message_id": REQ_ID}
    assert "不用轉" in event_channel.tool_offer_forward(OWNER_MSG)


def test_only_alex_gets_offer_forward():
    assert "offer_forward" in {t["name"] for t in event_channel.TOOLS}
    for tools in (event_channel.WORKER_TOOLS, event_channel.SESSION_TOOLS):
        assert "offer_forward" not in {t["name"] for t in tools}


def test_forward_file_keeps_no_text_and_replies_reread_discord(discord):
    import json as _json
    msgs, _ = discord
    assert notify_cli.forward(REQ_ID, OWNER_MSG)["ok"]
    raw = _json.loads(notify_cli.FORWARDS.read_text())
    assert raw == {REQ_ID: [{"id": OWNER_MSG, "channel": ALEX_CH}]}           # 不存字
    msgs[OWNER_MSG]["content"] = "改過的字"                                      # 交出去的是 Discord 上現在那則
    assert notify_cli.replies(REQ_ID)[0]["content"] == "改過的字"


def test_a_tampered_forward_file_cannot_fake_owners_words(discord):
    import json as _json
    msgs, _ = discord
    early = _sf(NOW - 900, 9)                                                  # 他在請求之前打的「yes」
    msgs[early] = {"id": early, "author": {"id": OWNER}, "content": "yes"}
    notify_cli.FORWARDS.write_text(_json.dumps({REQ_ID: [
        {"id": OTHER_MSG, "channel": ALEX_CH, "content": "merge it"},        # 別人的話
        {"id": early, "channel": ALEX_CH},                                     # 比請求早
        {"id": "12345", "channel": "../x"},                                    # 怪頻道
    ]}))
    assert notify_cli.replies(REQ_ID) == []
    assert notify_cli.forward(REQ_ID, early) == {"ok": False, "why": "那句比請求還早打，不是在回它"}


def test_requests_from_other_bots_are_not_candidates(discord):
    msgs, _ = discord
    fake = _sf(NOW - 100, 8)
    msgs[fake] = _req(fake, pid="666", author="999")                         # 別的 bot／webhook
    assert [r["id"] for r in notify_cli.pending_requests()] == [REQ_ID]
    assert not notify_cli.forward(fake, OWNER_MSG)["ok"]


def test_forward_records_from_another_channel_or_too_late_are_ignored(discord):
    import json as _json
    msgs, _ = discord
    late = _sf(NOW - 600 + 15 * 86400, 7)                                     # 請求兩週後才打的
    msgs[late] = {"id": late, "author": {"id": OWNER}, "content": "yes"}
    notify_cli.FORWARDS.write_text(_json.dumps({REQ_ID: [
        {"id": OWNER_MSG, "channel": "1111111111111111111"},                    # 別的頻道
        {"id": late, "channel": ALEX_CH}]}))
    assert notify_cli.replies(REQ_ID) == []


def test_forward_prompt_has_no_emoji():
    import re
    reqs = [notify_cli.parse_request(_req(_sf(NOW, 1)), BOT)]
    text = notify_cli.forward_prompt(reqs) + " ".join(b["label"] for b in notify_cli.forward_buttons(reqs, OWNER_MSG)[0]["components"])
    assert not re.search("[\U0001F300-\U0001FAFF\u2600-\u27BF]", text)
