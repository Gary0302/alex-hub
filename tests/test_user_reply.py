"""回覆用戶：session 只能設計，owner 按了才發（hub/user_reply.py、hubd.reply_button）。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, event_channel, guard_secrets, hubd, named, user_reply, verdict  # noqa: E402

IDENTITY = "user:U" + "a" * 26 + "abc123"
TARGET = {"ok": True, "identity": IDENTITY, "oa": "主帳號", "lang": "zh"}
BODY = "您好，訂閱已取消，之後不會再扣款。"


@pytest.fixture
def hub(monkeypatch, tmp_path):
    """假的 Discord 與 push：記下每一次發文、改文、push。"""
    world = SimpleNamespace(posts=[], edits=[], calls=[], target=dict(TARGET), push={"ok": True, "message": "已透過主帳號送出"})

    def fake_call(payload):
        world.calls.append(payload)
        return world.target if payload["op"] == "resolve" else world.push

    def fake_post(text, channel=None, components=None, **kw):
        world.posts.append(SimpleNamespace(text=text, channel=channel, components=components))
        return f"m{len(world.posts)}"

    def fake_edit(channel, message_id, *, text=None, components=None):
        world.edits.append(SimpleNamespace(channel=channel, message_id=message_id, text=text, components=components))
        return True

    monkeypatch.setattr(user_reply, "FILE", tmp_path / "user_replies.json")
    monkeypatch.setattr(user_reply, "LOCK", tmp_path / "user_replies.lock")
    monkeypatch.setattr(user_reply, "_call", fake_call)
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(common, "EVENTS_FILE", tmp_path / "events.jsonl")
    monkeypatch.setattr(common, "discord_post", fake_post)
    monkeypatch.setattr(common, "discord_edit", fake_edit)
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": "alex-channel"})
    monkeypatch.setattr(common, "owner_discord_id", lambda: "owner")
    return world


def ops(world) -> list[str]:
    return [c["op"] for c in world.calls]


def propose(text=BODY, code="abc123", why="金流後台還沒看"):
    return user_reply.propose(code, text, why, None, 1000.0)


def state():
    return json.loads(user_reply.FILE.read_text(encoding="utf-8"))


def button(world, index=-1) -> tuple[str, str, str]:
    row = world.posts[index].components[0]["components"]
    return user_reply.parse_button(row[0]["custom_id"])


def fake_inter(world, custom_id: str, user: str = "owner"):
    return SimpleNamespace(type=discord.InteractionType.component, data={"custom_id": custom_id},
                           user=SimpleNamespace(id=user), channel_id="alex-channel",
                           message=SimpleNamespace(id="m1", content=world.posts[0].text),
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))


# ---------------------------------------------------------------------------
# 設計 ≠ 發送
# ---------------------------------------------------------------------------

def test_proposing_only_posts_a_card_and_never_pushes(hub):
    propose()
    assert ops(hub) == ["resolve"]
    card = hub.posts[0].text
    assert f"```\n{BODY}\n```" in card
    assert card.startswith("<@owner> " + user_reply.HEAD_PENDING)        # 等他按的卡要通知到他
    assert "…abc123" in card and "主帳號" in card and "金流後台還沒看" in card
    assert IDENTITY not in card
    labels = [c["label"] for c in hub.posts[0].components[0]["components"]]
    assert labels == ["送出", "不要送"]


@pytest.mark.parametrize("text, why", [
    ("字" * (user_reply.MAX_TEXT + 1), "太長"),
    ("含 ``` 的內文", "```"),
    ("您的 id 是 U" + "0" * 32, "LINE id"),
    ("   ", "空"),
])
def test_text_the_card_cannot_show_verbatim_is_refused_not_truncated(hub, text, why):
    with pytest.raises(user_reply.ReplyError, match=why):
        propose(text)
    assert not hub.posts and not hub.calls


def test_longest_allowed_text_fits_a_discord_message_whole(hub):
    propose("字" * user_reply.MAX_TEXT, why="原" * 500)
    card = hub.posts[0].text
    assert len(card) <= 1990 and "字" * user_reply.MAX_TEXT in card


@pytest.mark.parametrize("code", ["", "abc", "ABC12", "abc1234", "abc12g", "abc%23"])
def test_bad_code_is_refused_before_touching_the_db(hub, code):
    with pytest.raises(user_reply.ReplyError, match="回覆代碼"):
        propose(code=code)
    assert not hub.calls


def test_uppercase_code_from_a_phone_keyboard_is_accepted(hub):
    propose(code="ABC123")
    assert hub.calls[0]["code"] == "abc123"


def test_unknown_user_means_no_card(hub):
    hub.target = {"ok": False, "message": "找不到代碼"}
    with pytest.raises(user_reply.ReplyError, match="找不到代碼"):
        propose()
    assert not hub.posts and not user_reply.FILE.exists()


def test_discord_down_leaves_no_draft_behind(hub, monkeypatch):
    monkeypatch.setattr(common, "discord_post", lambda *a, **k: None)
    with pytest.raises(user_reply.ReplyError, match="Discord"):
        propose()
    assert state() == {}


def test_state_file_is_private(hub):
    propose()
    assert user_reply.FILE.stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------------
# 按鈕
# ---------------------------------------------------------------------------

def test_button_ids_fit_discord_and_do_not_collide_with_other_buttons(hub):
    propose()
    for item in hub.posts[0].components[0]["components"]:
        assert len(item["custom_id"]) <= 100
        assert verdict.parse_button(item["custom_id"]) is None
    assert user_reply.parse_button(verdict.merge_custom_id("demo", 1, "a" * 40)) is None
    assert user_reply.parse_button("perm:allow:abc") is None
    assert user_reply.parse_button("hub:reply:send:zzzzzzzz:0123456789abcdef") is None


def test_a_draft_can_only_be_claimed_once(hub):
    propose()
    _, rid, dig = button(hub)
    got, entry = user_reply.claim(rid, dig, 1001.0)
    assert got == "ok" and entry["text"] == BODY and entry["identity"] == IDENTITY
    assert user_reply.claim(rid, dig, 1002.0) == ("sending", None)


def test_tampered_state_file_is_not_sent(hub):
    propose()
    _, rid, dig = button(hub)
    data = state()
    data[rid]["text"] = "別的內容"
    user_reply.FILE.write_text(json.dumps(data), encoding="utf-8")
    assert user_reply.claim(rid, dig, 1001.0) == ("changed", None)
    assert state()[rid]["state"] == "pending"


def test_newer_draft_for_the_same_user_retires_the_old_card(hub):
    propose("第一版")
    _, old_id, old_dig = button(hub)
    got = propose("第二版")
    assert got["replaced"] == 1
    assert user_reply.claim(old_id, old_dig, 1001.0) == ("superseded", None)
    assert hub.edits[-1].message_id == "m1" and hub.edits[-1].components == []
    assert hub.edits[-1].text.startswith(user_reply.HEAD_SUPERSEDED) and "第一版" in hub.edits[-1].text
    _, new_id, new_dig = button(hub)
    assert user_reply.claim(new_id, new_dig, 1001.0)[0] == "ok"


def test_finishing_wipes_the_identity_and_the_text(hub):
    propose()
    _, rid, dig = button(hub)
    user_reply.claim(rid, dig, 1001.0)
    user_reply.finish(rid, {"ok": True, "message": "已送"}, 1002.0)
    entry = state()[rid]
    assert entry["state"] == "sent" and "identity" not in entry and "text" not in entry
    assert user_reply.claim(rid, dig, 1003.0) == ("sent", None)


def test_old_drafts_are_pruned(hub):
    propose()
    _, rid, dig = button(hub)
    user_reply.propose("abc123", "另一份", "", None, 1000.0 + user_reply.KEEP_S + 1)
    assert user_reply.claim(rid, dig, 1000.0 + user_reply.KEEP_S + 2) == ("gone", None)


# ---------------------------------------------------------------------------
# hubd：只有 owner 按了才推播
# ---------------------------------------------------------------------------

def run_press(hub, monkeypatch, *, user="owner", index=0):
    monkeypatch.setattr(common, "owner_discord_id", lambda: "owner")
    item = hub.posts[0].components[0]["components"][index]
    inter = fake_inter(hub, item["custom_id"], user)
    asyncio.run(hubd.Hub.on_interaction(None, inter))
    return inter


def test_owner_pressing_send_pushes_exactly_what_the_card_showed(hub, monkeypatch):
    propose()
    run_press(hub, monkeypatch)
    assert ops(hub) == ["resolve", "send"]
    assert hub.calls[-1] == {"op": "send", "identity": IDENTITY, "text": BODY}
    assert hub.edits[-1].text.startswith("🟢") and hub.edits[-1].components == []
    assert f"```\n{BODY}\n```" in hub.edits[-1].text


def test_somebody_else_pressing_send_does_nothing(hub, monkeypatch):
    propose()
    inter = run_press(hub, monkeypatch, user="someone-else")
    assert ops(hub) == ["resolve"]
    assert inter.response.send_message.await_count == 1
    assert state()[button(hub)[1]]["state"] == "pending"


def test_pressing_twice_sends_once(hub, monkeypatch):
    propose()
    run_press(hub, monkeypatch)
    second = run_press(hub, monkeypatch)
    assert ops(hub).count("send") == 1
    assert second.response.send_message.await_args.args[0] == user_reply.REFUSE["sent"]


def test_cancel_never_pushes_and_send_is_refused_afterwards(hub, monkeypatch):
    propose()
    run_press(hub, monkeypatch, index=1)
    assert ops(hub) == ["resolve"]
    assert hub.edits[-1].text.startswith(user_reply.HEAD_CANCELLED) and hub.edits[-1].components == []
    second = run_press(hub, monkeypatch)
    assert ops(hub) == ["resolve"]
    assert second.response.send_message.await_args.args[0] == user_reply.REFUSE["cancelled"]


@pytest.mark.parametrize("push, head", [
    ({"ok": False, "unknown": False, "message": "推播失敗：HTTP 400"}, "沒送出"),
    ({"ok": False, "unknown": True, "message": "推播失敗：ReadTimeout"}, "狀態不明"),
])
def test_failed_push_is_reported_and_not_retried(hub, monkeypatch, push, head):
    hub.push = push
    propose()
    run_press(hub, monkeypatch)
    assert head in hub.edits[-1].text.split("\n")[0] and hub.edits[-1].components == []
    run_press(hub, monkeypatch)
    assert ops(hub).count("send") == 1


def test_push_blowing_up_does_not_leave_the_card_stuck(hub, monkeypatch):
    propose()
    monkeypatch.setattr(user_reply, "send", lambda entry: (_ for _ in ()).throw(RuntimeError("boom")))
    run_press(hub, monkeypatch)
    assert "狀態不明" in hub.edits[-1].text.split("\n")[0]
    assert state()[button(hub)[1]]["state"] == "failed"


# ---------------------------------------------------------------------------
# 發送程式的邊界
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_push(monkeypatch, tmp_path):
    def install(source: str):
        script = tmp_path / "push.py"
        script.write_text(source, encoding="utf-8")
        monkeypatch.setattr(user_reply, "PUSH_PY", sys.executable)
        monkeypatch.setattr(user_reply, "PUSH_SCRIPT", script)
    return install


def test_call_ignores_prints_before_the_json_line(fake_push):
    fake_push('print("[alert] noise"); print(\'{"ok": true, "message": "好"}\')')
    assert user_reply._call({"op": "resolve"}) == {"ok": True, "message": "好"}


def test_crash_is_an_unknown_state_and_stderr_never_reaches_the_message(fake_push, capsys):
    fake_push('import sys; print("postgres://user:hunter2@host/db", file=sys.stderr); sys.exit(3)')
    got = user_reply._call({"op": "send"})
    assert got["ok"] is False and got["unknown"] is True and "hunter2" not in got["message"]
    assert "hunter2" not in capsys.readouterr().err


def test_missing_interpreter_is_a_definite_failure(monkeypatch):
    monkeypatch.setattr(user_reply, "PUSH_PY", "/nonexistent/python")
    got = user_reply._call({"op": "send"})
    assert got["ok"] is False and got["unknown"] is False


@pytest.mark.parametrize("tool_input", [
    {"command": "/Users/me/code/demo-autofix/.venv/bin/python $ALEX_HUB/hub/user_reply_push.py"},
    {"command": "cat ~/.config/alex-hub/user_replies.json"},
    {"file_path": "/Users/me/.config/alex-hub/user_replies.json"},
])
def test_sessions_cannot_run_the_sender_or_read_the_drafts_by_accident(tool_input):
    assert guard_secrets.hits({"tool_input": tool_input})


def test_the_propose_tool_itself_is_not_blocked_by_the_hook():
    assert not guard_secrets.hits({"tool_input": {"code": "abc123", "text": BODY, "why": "x"}})


# ---------------------------------------------------------------------------
# 誰拿得到這個工具
# ---------------------------------------------------------------------------

def tool_names(monkeypatch, role: str) -> set[str]:
    monkeypatch.setattr(event_channel, "ROLE", role)
    return {t["name"] for t in event_channel.role_tools()}


def test_alex_and_sessions_can_propose_but_workers_cannot(monkeypatch):
    assert "propose_user_reply" in tool_names(monkeypatch, "alex")
    assert tool_names(monkeypatch, "session") == {"propose_user_reply"}
    assert "propose_user_reply" not in tool_names(monkeypatch, "worker")


def test_no_role_gets_a_tool_that_sends():
    names = {t["name"] for t in event_channel.TOOLS}
    assert not [n for n in names if "send" in n or "push" in n]


@pytest.mark.parametrize("role, name", [("worker", "propose_user_reply"), ("session", "start_worker"),
                                        ("session", "claim_issue"), ("session", "session_command")])
def test_tools_outside_the_role_are_refused_even_by_name(monkeypatch, role, name):
    monkeypatch.setattr(event_channel, "ROLE", role)
    got = event_channel.call_tool(name, {"code": "abc123", "text": BODY, "why": "x"})
    assert got.get("isError") is True and "沒有這個工具" in got["content"][0]["text"]


def test_session_card_goes_to_its_own_thread(hub, monkeypatch):
    monkeypatch.setattr(event_channel, "ROLE", "session")
    monkeypatch.setattr(event_channel, "SESSION_NAME", "gamma")
    monkeypatch.setattr(named, "load", lambda: {"gamma": {"channel_id": "thread-1"}})
    got = event_channel.call_tool("propose_user_reply", {"code": "abc123", "text": BODY, "why": "x"})
    assert "還沒送" in got["content"][0]["text"]
    assert IDENTITY not in got["content"][0]["text"] and BODY not in got["content"][0]["text"]
    assert hub.posts[0].channel == "thread-1"
    assert ops(hub) == ["resolve"]


def test_alex_card_goes_to_the_alex_channel(hub, monkeypatch):
    monkeypatch.setattr(event_channel, "ROLE", "alex")
    event_channel.call_tool("propose_user_reply", {"code": "abc123", "text": BODY, "why": "x"})
    assert hub.posts[0].channel is None


def test_refused_draft_is_a_plain_answer_not_a_tool_error(hub, monkeypatch):
    monkeypatch.setattr(event_channel, "ROLE", "alex")
    got = event_channel.call_tool("propose_user_reply", {"code": "nope", "text": BODY, "why": "x"})
    assert "草稿沒有成立" in got["content"][0]["text"] and not hub.posts


def test_named_session_mcp_config_has_only_the_session_role():
    cfg = named.mcp_config("gamma")["mcpServers"]["alex_tools"]
    assert cfg["env"]["ALEX_HUB_ROLE"] == "session" and cfg["env"]["ALEX_SESSION"] == "gamma"
