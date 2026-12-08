"""Alex 用起來順不順：重開時漏掉的訊息補送、壓縮一律中文、session 清單算法。不碰 tmux、不碰 Discord。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, hubd, named, session_ctl, supervisor  # noqa: E402

OWNER = "42"
STARTED = 1794900000.0


def _sf(ts: float, n: int = 0) -> str:
    return str(((int(ts * 1000) - 1420070400000) << 22) + n)


def _msg(ts, author=OWNER, content="先不要 merge", n=0):
    return {"id": _sf(ts, n), "author": {"id": author}, "content": content, "timestamp": "t"}


CHAT = "9"


def _line(kind, mid, chat=CHAT):
    tag = f'<channel source="plugin:discord:discord" chat_id="{chat}" message_id="{mid}" user="owner" ts="t">hi</channel>'
    row = {"user": {"type": "user", "isMeta": True, "message": {"role": "user", "content": tag}},
           "queue": {"type": "queue-operation", "operation": "enqueue", "content": tag},
           "queued": {"type": "attachment", "attachment": {"type": "queued_command", "prompt": tag}},
           # 不算收到的：tool 結果裡、assistant 引用、說明書範例
           "tool": {"type": "user", "message": {"content": [{"type": "tool_result", "content": tag}]}},
           "quote": {"type": "assistant", "message": {"content": [{"type": "text", "text": tag}]}},
           "doc": {"type": "user", "message": {"content": "說明：" + tag}}}[kind]
    return json.dumps(row, ensure_ascii=False).encode()


@pytest.mark.parametrize("kind,counted", [("user", True), ("queue", True), ("queued", True),
                                          ("tool", False), ("quote", False), ("doc", False)])
def test_delivered_ids_only_count_real_deliveries(kind, counted):
    assert (supervisor.delivered_ids([_line(kind, "123456")], CHAT) == {"123456"}) is counted


def test_delivered_ids_ignore_other_channels_and_junk():
    assert supervisor.delivered_ids([_line("user", "123456", chat="77"), b"not json", b"[1]"], CHAT) == set()


def test_only_owners_messages_alex_never_got_are_recovered_oldest_first():
    got, lost, lost2 = _msg(STARTED - 300, n=1), _msg(STARTED - 30, n=2), _msg(STARTED + 20, n=3)
    msgs = [lost2, lost, got,
            _msg(STARTED - 20, author="bot", n=4),                 # bot 的請求不算
            _msg(STARTED + 600, n=5),                              # 開好之後打的：plugin 收得到
            _msg(STARTED - 3 * 3600, n=6)]                         # 太久以前
    out = supervisor.missed_messages(msgs, {got["id"]}, STARTED, OWNER, set())
    assert [m["id"] for m in out] == [lost["id"], lost2["id"]]
    assert supervisor.missed_messages(msgs, {got["id"]}, STARTED, OWNER, {lost["id"], lost2["id"]}) == []


def _recover_env(monkeypatch, *, busy=False, fail=False, delivered=()):
    sent, calls = [], []
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: busy)
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": CHAT})
    monkeypatch.setattr(common, "owner_discord_id", lambda: OWNER)
    monkeypatch.setattr(common, "discord_api", lambda method, path, body=None: calls.append(path) or [_msg(STARTED - 30)])
    monkeypatch.setattr(supervisor, "_alex_transcript_lines", lambda: [_line("user", d) for d in delivered])
    monkeypatch.setattr(supervisor, "log", lambda msg: None)

    def send(text, source="manual"):
        if fail:
            raise OSError("channel down")
        sent.append(text)
    monkeypatch.setattr(supervisor, "send", send)
    return sent, calls, {"started_at": STARTED}


def test_recover_checks_once_per_start_after_the_window(monkeypatch):
    sent, calls, state = _recover_env(monkeypatch)
    assert supervisor.recover_missed(state, STARTED + 60) == [] and calls == []        # 時間窗還沒過
    assert len(supervisor.recover_missed(state, STARTED + 400)) == 1
    assert supervisor.recover_missed(state, STARTED + 460) == [] and len(calls) == 1    # 核對過了：不再問 Discord
    assert len(sent) == 1 and "先不要 merge" in sent[0] and "reply_to=" in sent[0]
    assert calls[0].endswith("limit=100")
    state["started_at"] = STARTED + 5000                                               # 又重開了一次：再核對
    supervisor.recover_missed(state, STARTED + 5400)
    assert len(calls) == 2


def test_recover_skips_what_alex_already_got(monkeypatch):
    sent, _, state = _recover_env(monkeypatch, delivered=[_msg(STARTED - 30)["id"]])
    assert supervisor.recover_missed(state, STARTED + 400) == [] and sent == []
    assert state["missed_done_for"] == STARTED


def test_recover_waits_while_busy_instead_of_giving_up(monkeypatch):
    sent, calls, state = _recover_env(monkeypatch, busy=True)
    assert supervisor.recover_missed(state, STARTED + 3600) == [] and calls == []      # 忙超過 30 分鐘也還會等
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: False)
    assert len(supervisor.recover_missed(state, STARTED + 4000)) == 1
    state2 = {"started_at": STARTED}
    assert supervisor.recover_missed(state2, STARTED + 7 * 3600) == []                 # 忙了 6 小時：放棄
    assert state2["missed_done_for"] == STARTED


def test_recover_retries_when_the_channel_is_down(monkeypatch):
    sent, _, state = _recover_env(monkeypatch, fail=True)
    assert supervisor.recover_missed(state, STARTED + 400) == []
    assert state["missed_seen"] == [] and "missed_done_for" not in state


@pytest.mark.parametrize("given,expected", [
    ("", hubd.COMPACT_DEFAULT),
    ("保留 #373", "保留 #373（摘要用繁體中文（台灣））"),
    ("x" * 290, "x" * 290),                       # 放不下就照他給的
])
def test_compact_always_asks_for_chinese(given, expected):
    assert hubd.compact_instructions(given) == expected
    assert session_ctl.parse(f"/compact {expected}")[0] == "command"


def test_session_list_separates_registered_from_running(monkeypatch):
    reg = {n: {"name": n, "state": named.ACTIVE, "channel_id": "1", "model": "opus", "effort": "high"}
           for n in ("a", "b", "c")}
    monkeypatch.setattr(named, "load", lambda: reg)
    monkeypatch.setattr(named, "_alive", lambda tmux: tmux == "s-a")
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: False)
    monkeypatch.setattr(named, "transcript", lambda e: Path("/nonexistent"))
    monkeypatch.setattr(common, "transcript_usage", lambda path: None)
    assert named.list_text().splitlines()[0].startswith("🗂️ session：登記 3 個，tmux 在跑 1 個（同時上限 10）")


def test_respawn_is_serialised_and_rechecks_after_the_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    alive, spawned = set(), []
    monkeypatch.setattr(named, "_alive", lambda tmux: tmux in alive)

    def spawn(entry):
        spawned.append(entry["name"])
        alive.add(named.tmux_name(entry["name"]))
    monkeypatch.setattr(named, "_spawn", spawn)
    entry = {"name": "one", "state": named.ACTIVE}
    monkeypatch.setattr(named, "load", lambda: {"one": entry})   # 拿到鎖之後會重讀登記
    assert named.ensure_running(entry) is True
    assert named.ensure_running(entry) is False                  # 別人剛開好：不再 kill＋開一次
    assert spawned == ["one"]


def test_deliver_waits_for_the_input_box_even_if_someone_else_spawned_it(monkeypatch):
    calls = []
    state = {"alive": False}
    monkeypatch.setattr(named, "_alive", lambda tmux: state["alive"])

    def ensure(entry):                 # supervisor 搶先開好了：這裡沒開，但它還在開機
        state["alive"] = True
        return False
    monkeypatch.setattr(named, "ensure_running", ensure)
    monkeypatch.setattr(named, "wait_ready", lambda tmux, **kw: calls.append("wait") or True)
    monkeypatch.setattr(named, "paste", lambda tmux, text: calls.append("paste"))
    assert named.deliver({"name": "one"}, "hi") is True
    assert calls == ["wait", "paste"]


def test_recover_pages_back_to_the_window_start(monkeypatch):
    """被 bot 通知洗過、owner 那句不在最近 100 則：要往回翻（Codex 11-17 第二輪）。"""
    lost = _msg(STARTED - 3000, n=1)
    newer = [{"id": _sf(STARTED + 200 - i, 100 + i), "author": {"id": "bot"}, "content": "x"} for i in range(100)]
    pages = []

    def api(method, path, body=None):
        pages.append(path)
        return newer if "before=" not in path else [lost]
    monkeypatch.setattr(common, "discord_api", api)
    out, how = supervisor._messages_since(CHAT, STARTED - 2 * 3600)
    assert how == "covered" and lost in out and len(pages) == 2 and "before=" in pages[1]


def test_a_failed_later_page_is_retried_not_closed(monkeypatch):
    """第二頁限流／斷線：不能當成翻完了就結案（Codex 11-17 第三輪）。"""
    sent, _, state = _recover_env(monkeypatch)
    newer = [{"id": _sf(STARTED + 200 - i, 100 + i), "author": {"id": "bot"}, "content": "x"} for i in range(100)]
    monkeypatch.setattr(common, "discord_api", lambda method, path, body=None: newer if "before=" not in path else None)
    assert supervisor.recover_missed(state, STARTED + 400) == []
    assert "missed_done_for" not in state                                     # 下一分鐘再試
    monkeypatch.setattr(common, "discord_api", lambda method, path, body=None: newer if "before=" not in path else [_msg(STARTED - 3000)])
    assert len(supervisor.recover_missed(state, STARTED + 460)) == 1 and state["missed_done_for"] == STARTED


def test_unready_is_marked_before_tmux_exists(monkeypatch, tmp_path):
    """tmux 開好到標記之間不能有空檔：標記要在 new-session 之前就寫好（Codex 11-17 第三輪）。"""
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(named, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(common, "append_event", lambda r: None)
    seen = []

    def run(argv, **kw):
        if "new-session" in argv:
            seen.append(named.unready("s-one"))
        return type("P", (), {"returncode": 0, "stderr": "", "stdout": ""})()
    monkeypatch.setattr(named.subprocess, "run", run)
    named._spawn({"name": "one", "model": "opus", "effort": "high"})
    assert seen == [True]
