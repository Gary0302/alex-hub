"""用戶回饋的自動回覆（owner 2026-11-11）：hub 判斷能不能自動送，倒數到了才送，每則回饋最多一則。"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, event_channel, guard_secrets, hubd, user_reply, workers  # noqa: E402
from tests.test_user_reply import IDENTITY, hub, state  # noqa: E402,F401 — 同一套假 Discord／push


@pytest.fixture(autouse=True)
def _test_repo_uses_the_example_feedback_plugin(monkeypatch):
    """第二批（2026-12-03）：回饋功能改由 projects.json 宣告。測試的假 repo o/r 當成開了範例專案（projects/example）的回饋 plugin。"""
    from hub import projects
    from projects.example import feedback as plugin
    monkeypatch.setattr(projects, "feedback_plugin", lambda repo: plugin if repo == "o/r" else None)
    monkeypatch.setattr(projects, "feedback_repos", lambda: {"o/r"})

OK_TEXT = "您好！在設定頁點「修改」就可以調整提醒時間，改完會立刻生效。"
AUTO = {"feedback_id": 333, "code": "abc123", "identity": IDENTITY, "read": True,   # read＝hub 讀過原文（2026-11-20）
        "worker": "fb-333-x"}                                                         # 送之前要再查這個 worker（S3）
LATER = 10 ** 10          # 倒數早就到了


def clean_risk(name: str) -> tuple[str, str]:
    return "", ""


def take(now):
    """hubd 的呼叫方式：帶 workers.reply_risk（這裡是「worker 一切正常」的替身）。"""
    return user_reply.take_one(now, clean_risk)


@pytest.fixture
def cfg(monkeypatch, hub):
    conf = {"notify_channel_id": "alex-channel", "auto_user_reply": True, "auto_user_reply_after_min": 10}
    monkeypatch.setattr(common, "config", lambda: conf)
    return conf


def propose_auto(text=OK_TEXT, category="how_to", code="abc123", auto=AUTO, now=1000.0):
    return user_reply.propose(code, text, "用戶問怎麼改提醒時間", "fb-thread", now, auto=dict(auto), category=category)


def block(text=OK_TEXT, category="how_to", code="abc123", expected="abc123", history=None, now=1000.0,
          oa="主帳號", enabled=True, no_auto_senders=()):
    return user_reply.auto_block(text, category, code, expected, history or {}, now,
                                 feedback_id=333, oa=oa, enabled=enabled, no_auto_senders=no_auto_senders)


# ---------------------------------------------------------------------------
# 能不能自動送（純函式）
# ---------------------------------------------------------------------------

def test_clear_how_to_answer_is_allowed():
    assert block() == ""


@pytest.mark.parametrize("category", ["bug", "feature_request", "payment", "account", "complaint", "unclear", "", "x"])
def test_only_three_categories_may_go_out_automatically(category):
    assert "分類" in block(category=category)


@pytest.mark.parametrize("text, hit", [
    ("您好，已經幫您退款了", "退款"),
    ("我們下週會修好這個問題", "下週"),
    ("之後會幫你加上這個功能", "之後會"),
    ("訂閱的部分不用擔心", "訂閱"),
    ("請看 https://example.com", "連結"),
    ("加入客服 lin.ee/abc", "連結"),
    ("詳見 demo.com 說明", "連結"),
    ("這個三天內會完成", "三天"),
    ("可以提供七折", "七折"),
    ("現在打 8 折", "8 折"),
    ("享 20% 回饋", "20%"),
    ("我們會在下次更新處理", "我們會"),
])
def test_money_account_promises_and_links_need_owner(text, hit):
    assert hit in block(text=text)


def test_reply_to_someone_else_is_not_automatic():
    assert "對象" in block(code="ffffff")
    assert "對象" in block(expected="")


def test_switch_off_blocked_sender_and_long_text_are_not_automatic():
    assert "關著" in block(enabled=False)
    assert "不自動送" in block(oa="第二帳號", no_auto_senders=("第二帳號",))   # plugin 的 NO_AUTO_SENDERS
    assert block(oa="主帳號", no_auto_senders=("第二帳號",)) == ""
    assert "上限" in block(text="字" * (user_reply.AUTO_MAX_TEXT + 1))


def test_one_automatic_reply_per_feedback_and_per_user_per_day():
    asked = {"x": {"feedback_id": 333, "auto_requested": True, "state": "cancelled", "created_at": 900}}
    assert "最多一則" in block(history=asked)
    sent = {"y": {"code": "abc123", "state": "sent", "created_at": 0, "closed_at": 1000.0 - 3600}}
    assert "24 小時" in block(history=sent)
    old = {"y": {"code": "abc123", "state": "sent", "created_at": 0, "closed_at": 1000.0 - 25 * 3600}}
    assert block(history=old, now=1000.0) == ""
    cancelled = {"y": {"code": "abc123", "state": "cancelled", "created_at": 900}}
    assert block(history=cancelled) == ""


# ---------------------------------------------------------------------------
# 卡片、倒數、送出
# ---------------------------------------------------------------------------

def test_allowed_reply_posts_a_countdown_card_and_does_not_send_yet(hub, cfg):
    before = time.time()
    got = propose_auto()
    assert got["auto_at"] >= before + 600 and not got["manual_reason"]     # 從卡片貼出去之後才開始算
    assert [c["op"] for c in hub.calls] == ["resolve"]
    card = hub.posts[0].text
    assert card.startswith("⏱️") and "自動送出" in card and OK_TEXT in card and "<@" not in card.splitlines()[0]
    labels = [c["label"] for c in hub.posts[0].components[0]["components"]]
    assert labels == ["現在送", "先不要"]
    assert take(before + 590) is None


def test_due_reply_is_taken_once(hub, cfg):
    propose_auto()
    what, e = take(LATER)
    assert what == "send" and e["identity"] == IDENTITY and e["text"] == OK_TEXT
    assert take(LATER) is None
    assert next(iter(state().values()))["state"] == "sending"


def test_code_collision_is_refused_outright(hub, cfg):
    with pytest.raises(user_reply.ReplyError, match="撞號"):
        propose_auto(auto={**AUTO, "identity": "user:U" + "f" * 26 + "abc123"})
    assert not hub.posts                                  # 連審稿卡都不貼：按了會送錯人


def test_missing_identity_is_never_automatic(hub, cfg):
    got = propose_auto(auto={**AUTO, "identity": ""})
    assert got["auto_at"] is None and "對象" in got["manual_reason"]


def test_turning_off_cancels_running_countdowns(hub, cfg):
    propose_auto()
    out = user_reply.disable_pending(time.time())
    assert len(out) == 1 and "關掉" in out[0]["manual_reason"]
    assert take(LATER) is None


def test_switch_off_is_rechecked_at_send_time(hub, cfg):
    propose_auto()
    cfg["auto_user_reply"] = False
    what, e = take(LATER)
    assert what == "manual" and "關掉" in e["manual_reason"]
    assert take(LATER) is None


def test_autoreply_off_redraws_cards_and_pings(hub, cfg, monkeypatch):
    monkeypatch.setattr(common, "set_config", lambda k, v: cfg.__setitem__(k, v))
    propose_auto()
    out = hubd.autoreply_text("off")
    assert "關著" in out and hub.edits and hub.edits[-1].components[0]["components"][0]["label"] == "送出"
    assert hub.posts[-1].text.startswith("<@owner> ")


def test_second_user_countdown_is_blocked_while_first_is_pending(hub, cfg):
    propose_auto()
    got = propose_auto(auto={**AUTO, "feedback_id": 334})       # 同一個人的另一則回饋
    assert got["auto_at"] is None and "24 小時" in got["manual_reason"]


def test_one_at_a_time_so_later_cards_stay_cancellable(hub, cfg):
    propose_auto()
    hub.target = {**hub.target, "identity": "user:U" + "0" * 26 + "def456"}
    propose_auto(code="def456", auto={"feedback_id": 334, "code": "def456", "identity": hub.target["identity"],
                                    "read": True, "worker": "fb-334-y"})
    assert take(LATER)[0] == "send"
    left = [e for e in state().values() if e["state"] == "pending"]
    assert len(left) == 1 and left[0].get("auto_at")


def test_card_must_match_what_owner_saw():
    e = {"id": "aa11bb22", "identity": IDENTITY, "text": OK_TEXT}
    dig = user_reply.digest(IDENTITY, OK_TEXT)
    msg = {"content": f"x\n```\n{OK_TEXT}\n```", "components": [{"components": [
        {"custom_id": f"hub:reply:send:aa11bb22:{dig}"}]}]}
    assert user_reply.card_matches(e, msg)
    assert not user_reply.card_matches({**e, "text": OK_TEXT + "!"}, msg)
    assert not user_reply.card_matches({**e, "identity": "user:Uzz"}, msg)
    assert not user_reply.card_matches(e, None)


def test_changed_card_is_not_sent(hub, cfg, monkeypatch):
    propose_auto()
    monkeypatch.setattr(common, "discord_api", lambda *a, **k: {"content": "被改過", "components": []})
    sent = []
    monkeypatch.setattr(user_reply, "send", lambda e: sent.append(e) or {"ok": True})
    what, e = take(LATER)
    assert not user_reply.card_matches(e, common.discord_api("GET", "x"))
    user_reply.reject_changed(e["id"], time.time())
    assert next(iter(state().values()))["state"] == "failed" and not sent


def test_blocked_reply_becomes_a_normal_card_that_pings_owner(hub, cfg):
    got = propose_auto(text="您好，已經幫您退款了", category="how_to")
    assert got["auto_at"] is None and "退款" in got["manual_reason"]
    card = hub.posts[0].text
    assert card.startswith("<@owner> " + user_reply.HEAD_PENDING) and "沒有自動送" in card
    assert take(LATER) is None


def test_owner_holding_the_countdown_stops_it(hub, cfg):
    propose_auto()
    _, rid, dig = user_reply.parse_button(hub.posts[0].components[0]["components"][1]["custom_id"])
    assert user_reply.cancel(rid, dig, 1100.0) == "held"                 # 先不要＝先別自動送，不是丟掉
    assert take(LATER) is None
    entry = next(iter(state().values()))
    assert entry["state"] == "pending" and not entry.get("auto_at") and "先不要" in entry["manual_reason"]
    assert user_reply.claim(rid, dig, 1200.0)[0] == "ok"                 # owner 之後還能自己按送出


def test_second_proposal_for_the_same_feedback_is_never_automatic(hub, cfg):
    propose_auto()
    got = propose_auto(text=OK_TEXT + "（補充）", now=1010.0)
    assert got["auto_at"] is None and got["manual_reason"]
    assert take(LATER) is None          # 第一份被取代了，第二份要 owner 按


def test_card_without_a_discord_message_is_never_sent(hub, cfg, monkeypatch):
    monkeypatch.setattr(common, "discord_post", lambda *a, **k: None)
    with pytest.raises(user_reply.ReplyError):
        propose_auto()
    assert take(LATER) is None


def test_auto_loop_sends_and_marks_the_card(hub, cfg):
    propose_auto()
    entry = take(LATER)[1]
    asyncio.run(hubd.send_reply(entry, entry["channel"], entry["message_id"], user_reply.card(entry), "auto"))
    assert [c["op"] for c in hub.calls] == ["resolve", "send"]
    assert hub.calls[1] == {"op": "send", "identity": IDENTITY, "text": OK_TEXT}
    assert hub.edits[-1].text.startswith("🟢") and hub.edits[-1].components == []
    st = user_reply.stats(1001.0)
    assert st["auto_sent"] == 1


def test_failed_auto_send_pings_owner(hub, cfg):
    hub.push = {"ok": False, "message": "LINE 拒收"}
    propose_auto()
    entry = take(LATER)[1]
    asyncio.run(hubd.send_reply(entry, entry["channel"], entry["message_id"], user_reply.card(entry), "auto"))
    assert hub.posts[-1].text.startswith("<@owner> 🔴")


# ---------------------------------------------------------------------------
# hubd 收件、worker、工具
# ---------------------------------------------------------------------------

@pytest.fixture
def reg(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    monkeypatch.setattr(common, "allowed_repos", lambda: {"o/r"})
    spawned = []

    def fake_spawn(repo, issue, mode, **kw):
        spawned.append((repo, issue, mode, kw))
        return {"name": f"fb-{issue}-x", "channel_id": "t1"}
    monkeypatch.setattr(workers, "spawn", fake_spawn)
    return spawned


def test_feedback_event_opens_one_reply_worker(reg):
    ev = {"meta": {"kind": "feedback", "repo": "o/r", "feedback_id": 333, "code": "ABC123", "identity": IDENTITY}}
    code, body = hubd.handle_event(ev, b"")
    assert (code, body) == (202, {"ok": True, "worker": "fb-333-x"}) and IDENTITY not in json.dumps(body)
    assert reg == [("o/r", 333, "reply", {"source": "watcher", "code": "abc123", "identity": IDENTITY, "flags": []})]


EV = {"meta": {"kind": "feedback", "repo": "o/r", "feedback_id": 333, "code": "abc123", "identity": IDENTITY}}


def test_resent_feedback_does_not_open_a_second_worker(reg):
    common.WORKERS_FILE.write_text(json.dumps({"fb-333-a": {"name": "fb-333-a", "mode": "reply", "repo": "o/r",
                                                            "issue": 333, "state": "done", "reported_at": 5}}))
    code, body = hubd.handle_event(EV, b"")
    assert code == 202 and body["duplicate"] and not reg


def test_worker_that_never_started_is_retried_then_given_up(reg, hub):
    rows = {f"fb-333-{i}": {"name": f"fb-333-{i}", "mode": "reply", "repo": "o/r", "issue": 333, "state": "exited"}
            for i in range(1)}
    common.WORKERS_FILE.write_text(json.dumps(rows))
    assert hubd.handle_event(EV, b"")[0] == 202 and len(reg) == 1      # 開不起來的那次不算處理過
    rows.update({f"fb-333-{i}": {**rows["fb-333-0"], "name": f"fb-333-{i}"} for i in (1, 2)})
    common.WORKERS_FILE.write_text(json.dumps(rows))
    code, body = hubd.handle_event(EV, b"")
    assert body.get("gave_up") and len(reg) == 1 and hub.posts[-1].text.startswith("🔴 <@owner>")


@pytest.mark.parametrize("meta", [
    {"repo": "x/y", "feedback_id": 1, "code": "abc123", "identity": IDENTITY},
    {"repo": "o/r", "feedback_id": 0, "code": "abc123", "identity": IDENTITY},
    {"repo": "o/r", "feedback_id": 1, "code": "U123", "identity": IDENTITY},
    {"repo": "o/r", "feedback_id": 1, "code": "abc123"},                                   # 沒有 identity
    {"repo": "o/r", "feedback_id": 1, "code": "abc123", "identity": "user:U" + "0" * 32},  # 對不上
])
def test_bad_feedback_events_are_refused(reg, meta):
    assert hubd.handle_event({"meta": {"kind": "feedback", **meta}}, b"")[0] == 400 and not reg


def test_feedback_ids_do_not_collide_with_issue_numbers():
    now = 1000.0
    running = {"diag-333": {"name": "diag-333", "repo": "o/r", "issue": 333, "mode": "diagnose", "state": "running",
                            "started_at": now}}
    workers.check_limits(running, "o/r", 333, "reply", now)          # 同號的 issue 不擋回饋
    assert workers.issue_thread({"d": {**running["diag-333"], "channel_id": "c"}}, "o/r", 333, "feedback") is None


def test_feedback_has_its_own_daily_cap(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(common, "config", lambda: {"max_workers_per_day": 1, "max_feedback_per_day": 2})
    reg_ = {"d": {"name": "d", "repo": "o/r", "issue": 1, "mode": "diagnose", "state": "done", "started_at": now}}
    workers.check_limits(reg_, "o/r", 5, "reply", now)                # issue 用完了，回饋照開
    reg_.update({f"f{i}": {"name": f"f{i}", "repo": "o/r", "issue": 10 + i, "mode": "reply", "state": "done",
                           "started_at": now} for i in range(2)})
    with pytest.raises(workers.WorkerError, match="max_feedback_per_day"):
        workers.check_limits(reg_, "o/r", 5, "reply", now)


def test_reply_worker_gets_only_its_two_tools_and_the_code_comes_from_hub(monkeypatch, hub, cfg, tmp_path):
    monkeypatch.setattr(event_channel, "ROLE", "reply")
    monkeypatch.setattr(event_channel, "WORKER_NAME", "fb-333-x")
    assert {t["name"] for t in event_channel.role_tools()} == {"read_feedback", "user_context", "propose_user_reply",
                                                             "post_feedback_report"}
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    w = {"name": "fb-333-x", "mode": "reply", "repo": "o/r", "issue": 333, "code": "abc123", "identity": IDENTITY,
         "channel_id": "t1", "state": "running", "started_at": 0}
    common.WORKERS_FILE.write_text(json.dumps({"fb-333-x": w}))
    out = event_channel.tool_propose_user_reply("ffffff", OK_TEXT, "x", "how_to")   # 想回給別人
    assert "沒有自動送" in out and "對象" in out
    assert json.loads(common.WORKERS_FILE.read_text())["fb-333-x"]["outcome"] == "proposed"
    assert hub.posts[-1].channel == "t1"
    out = event_channel.tool_propose_user_reply("abc123", OK_TEXT, "x", "how_to")   # 第二次：再對也不自動
    assert "沒有自動送" in out and "提過一次" in out


def test_follow_up_after_owner_resumes_is_never_automatic(monkeypatch, hub, cfg, tmp_path):
    monkeypatch.setattr(event_channel, "ROLE", "reply")
    monkeypatch.setattr(event_channel, "WORKER_NAME", "fb-333-x")
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    common.WORKERS_FILE.write_text(json.dumps({"fb-333-x": {
        "name": "fb-333-x", "mode": "reply", "repo": "o/r", "issue": 333, "code": "abc123", "identity": IDENTITY,
        "channel_id": "t1", "state": "running", "started_at": 0, "resumed_at": 9}}))
    out = event_channel.tool_propose_user_reply("abc123", OK_TEXT, "x", "how_to")
    assert "追問" in out


@pytest.mark.parametrize("command, blocked", [
    ("python -c 'from hub import user_reply; user_reply.send({})'", True),
    ("python -c 'import hub.user_reply as u'", True),
    ("cd hub && python -c 'import user_reply'", True),
    ("python -c 'x.user_reply.take_one(0)'", True),
    ("uv run --with pytest pytest tests/test_user_reply.py -q", False),
    ("grep -n auto_block hub/user_reply.py", False),
])
def test_shell_cannot_drive_the_reply_module(command, blocked):
    assert bool(guard_secrets.hits({"tool_name": "Bash", "tool_input": {"command": command}})) is blocked


def test_editing_the_reply_module_is_still_allowed():
    assert not guard_secrets.hits({"tool_name": "Edit", "tool_input": {"file_path": "hub/user_reply.py",
                                                                         "new_string": "user_reply.send(x)"}})


def test_feedback_pings_only_owner_and_only_from_the_headline(monkeypatch):
    sent = {}
    monkeypatch.setattr(common, "owner_discord_id", lambda: "42")
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": "c"})
    monkeypatch.setattr(common, "discord_api", lambda m, path, body: sent.update(body) or {"id": 1})
    common.discord_post("<@42> @everyone <@7> 看一下", ping_owner=True)
    assert sent["allowed_mentions"] == {"parse": [], "users": ["42"]}
    assert common.headline_pings_owner("🔴 <@42> 回饋沒處理完\n內文")
    assert not common.headline_pings_owner("⏸️ worker 停了\n```<@42>```")


def test_finished_feedback_thread_can_be_tidied_but_bugs_stay(monkeypatch):
    from hub import named, threads
    monkeypatch.setattr(named, "by_channel", lambda t: None)
    for outcome, hidden in (("auto_reply", True), ("feedback_no_reply", True), ("feedback_bug", False),
                            ("feedback_failed", False)):
        monkeypatch.setattr(workers, "by_channel", lambda t, o=outcome: {"state": "done", "outcome": o, "mode": "reply"})
        assert bool(threads.finished_reason("t1", 2 * 86400)) is hidden, outcome


def test_unknown_delivery_still_uses_the_24h_quota():
    hist = {"a": {"code": "abc123", "state": "failed", "unknown": True, "created_at": 0, "closed_at": 1000.0}}
    assert user_reply.recently_replied(hist, "abc123", 1000.0 + 60)
    hist["a"]["unknown"] = False                         # 確定沒送到的才不算
    assert not user_reply.recently_replied(hist, "abc123", 1000.0 + 60)


def test_finish_remembers_unknown(hub, cfg):
    propose_auto()
    _, e = take(LATER)
    user_reply.finish(e["id"], {"ok": False, "unknown": True, "message": "逾時"}, 2000.0)
    row = next(iter(state().values()))
    assert row["state"] == "failed" and row["unknown"] and "identity" not in row


def test_auto_is_once_per_feedback_across_all_its_workers(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    base = {"mode": "reply", "repo": "o/r", "issue": 333, "state": "exited"}
    common.WORKERS_FILE.write_text(json.dumps({"fb-a": {**base, "name": "fb-a", "auto_used": True},
                                               "fb-b": {**base, "name": "fb-b", "state": "running"},
                                               "fb-c": {**base, "name": "fb-c", "issue": 334, "state": "running"}}))
    assert "提過一次" in workers.claim_auto("fb-b")       # 重開的 worker 也不能再自動
    assert workers.claim_auto("fb-c") == ""              # 別則回饋不受影響
    assert "提過一次" in workers.claim_auto("fb-c")       # 用掉了


def test_running_entry_without_tmux_is_not_a_duplicate(reg, monkeypatch):
    common.WORKERS_FILE.write_text(json.dumps({"fb-333-a": {"name": "fb-333-a", "mode": "reply", "repo": "o/r",
                                                            "issue": 333, "state": "running"}}))
    monkeypatch.setattr(workers, "_alive", lambda name: False)
    assert hubd.handle_event(EV, b"")[0] == 202 and len(reg) == 1
    monkeypatch.setattr(workers, "_alive", lambda name: True)
    code, body = hubd.handle_event(EV, b"")
    assert body.get("duplicate") and len(reg) == 1


def test_workers_file_is_private(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    (tmp_path / "workers.tmp").write_text("{}")
    (tmp_path / "workers.tmp").chmod(0o644)
    with workers._registry() as reg:
        reg["x"] = {"identity": IDENTITY}
    assert common.WORKERS_FILE.stat().st_mode & 0o777 == 0o600


def test_auto_reply_is_off_until_owner_turns_it_on():
    assert common.DEFAULTS["auto_user_reply"] is False


def test_turning_off_while_the_card_is_being_posted_does_not_revive_the_countdown(hub, cfg, monkeypatch):
    real_post = common.discord_post

    def post_then_owner_turns_off(text, channel=None, components=None, **kw):
        mid = real_post(text, channel, components)
        if text.startswith("⏱️"):
            user_reply.disable_pending(time.time())       # 卡還在路上，owner 按了 /autoreply off
        return mid
    monkeypatch.setattr(common, "discord_post", post_then_owner_turns_off)
    got = propose_auto()
    assert got["auto_at"] is None and "關掉" in got["manual_reason"]
    assert take(LATER) is None
    cfg["auto_user_reply"] = True                         # 之後再打開，這份也不會自己送
    assert take(LATER) is None
    assert hub.edits[-1].components[0]["components"][0]["label"] == "送出"      # 卡改成審稿卡
    assert hub.posts[-1].text.startswith("<@owner> ")


def test_dead_running_record_does_not_block_a_real_respawn(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    monkeypatch.setattr(workers, "_alive", lambda name: False)
    now = 10_000.0
    common.WORKERS_FILE.write_text(json.dumps({"fb-old": {"name": "fb-old", "mode": "reply", "repo": "o/r",
                                                          "issue": 333, "state": "running", "started_at": now - 600}}))
    with pytest.raises(workers.WorkerError):
        workers.check_limits(workers.load(), "o/r", 333, "reply", now)
    assert workers.clear_dead("o/r", 333, "reply", now) == 1
    workers.check_limits(workers.load(), "o/r", 333, "reply", now)          # 不再擋


def test_just_started_worker_is_left_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    monkeypatch.setattr(workers, "_alive", lambda name: False)
    common.WORKERS_FILE.write_text(json.dumps({"fb-new": {"name": "fb-new", "mode": "reply", "repo": "o/r",
                                                          "issue": 333, "state": "running", "started_at": 9_990.0}}))
    assert workers.clear_dead("o/r", 333, "reply", 10_000.0) == 0


def test_late_older_proposal_does_not_supersede_the_newer_one(hub, cfg, monkeypatch):
    real_post = common.discord_post
    inner = {"done": False}

    def post_while_a_newer_one_lands(text, channel=None, components=None, **kw):
        mid = real_post(text, channel, components)
        if not inner["done"]:
            inner["done"] = True
            user_reply.propose("abc123", OK_TEXT + "（新）", "x", "c", 2000.0)     # 較新的提案先完成
        return mid
    monkeypatch.setattr(common, "discord_post", post_while_a_newer_one_lands)
    user_reply.propose("abc123", OK_TEXT, "x", "c", 1000.0)
    live = [e for e in state().values() if e["state"] == "pending"]
    assert len(live) == 1 and live[0]["created_at"] == 2000.0
