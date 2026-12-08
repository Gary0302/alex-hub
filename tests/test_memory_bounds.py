"""記憶體上限＋做完的請求移到 #archive。不碰 tmux、不碰 Discord。"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, named, notify_cli, session_ctl, supervisor

HOUR = 3600


def _row(pid, ppid, mb=10, cmd="x"):
    return (pid, ppid, mb * 1024, cmd)


# ---------------------------------------------------------------------------
# 算一個 session 用了多少
# ---------------------------------------------------------------------------

def test_process_tree_only_counts_descendants():
    rows = [_row(1, 0, 999), _row(10, 1, 100, "claude"), _row(11, 10, 50, "bun server.ts"),
            _row(12, 11, 5, "node"), _row(20, 1, 777, "other")]
    tree = supervisor.process_tree(rows, 10)
    assert {r[0] for r in tree} == {10, 11, 12}
    assert supervisor.tree_rss_mb(tree) == 155


def test_process_tree_of_a_missing_pid_is_empty():
    assert supervisor.process_tree([_row(1, 0)], 42) == []


def test_running_bash_tool_is_recognised():
    idle = [_row(10, 1, cmd="claude"), _row(11, 10, cmd="bun server.ts")]
    running = idle + [_row(12, 10, cmd="/bin/zsh -c source ~/.claude/shell-snapshots/snapshot-zsh-1.sh && sleep 900")]
    assert not supervisor.runs_bash_tool(idle)
    assert supervisor.runs_bash_tool(running)


# ---------------------------------------------------------------------------
# 什麼時候動手
# ---------------------------------------------------------------------------

QUIET = 7 * HOUR


@pytest.mark.parametrize("idle,transcript,screen,busy,bash,expected", [
    (QUIET, QUIET, "ok", False, False, True),
    (HOUR, QUIET, "ok", False, False, False),               # 畫面剛動過
    (QUIET, HOUR, "ok", False, False, False),               # 對話剛寫過
    (QUIET, QUIET, "trust_dialog", False, False, False),    # 卡在確認框：留給 owner 看
    (QUIET, QUIET, "ok", True, False, False),               # 正在跑
    (QUIET, QUIET, "ok", False, True, False),               # 背景指令還在跑
])
def test_session_stops_only_when_everything_is_quiet(idle, transcript, screen, busy, bash, expected):
    assert supervisor.should_stop_session(idle, transcript, screen, busy, bash) is expected


@pytest.mark.parametrize("rss,idle,screen,busy,bash,since,expected", [
    (3000, HOUR, "ok", False, False, 7 * HOUR, True),
    (1000, HOUR, "ok", False, False, 7 * HOUR, False),      # 還沒長太大
    (3000, 60, "ok", False, False, 7 * HOUR, False),        # 剛剛才在講話
    (3000, HOUR, "dev_warning", False, False, 7 * HOUR, False),
    (3000, HOUR, "ok", True, False, 7 * HOUR, False),
    (3000, HOUR, "ok", False, True, 7 * HOUR, False),
    (3000, HOUR, "ok", False, False, HOUR, False),          # 重開完還是超過：不要一直重開
])
def test_alex_restart_conditions(rss, idle, screen, busy, bash, since, expected):
    assert supervisor.should_restart_alex(rss, idle, screen, busy, bash, since) is expected


# ---------------------------------------------------------------------------
# 動手的時候做了什麼
# ---------------------------------------------------------------------------

def test_idle_session_is_stopped_but_stays_registered(monkeypatch, tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}")
    now = transcript.stat().st_mtime + 7 * HOUR
    killed = []
    entry = {"name": "gamma", "state": named.ACTIVE}
    monkeypatch.setattr(named, "load", lambda: {"gamma": entry, "old": {"name": "old", "state": named.ENDED}})
    monkeypatch.setattr(named, "transcript", lambda e: transcript)
    monkeypatch.setattr(supervisor, "pane_info", lambda name: (10, int(now - 7 * HOUR)) if name == "s-gamma" else None)
    monkeypatch.setattr(supervisor, "pane_text", lambda *a, **k: "")
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: False)
    monkeypatch.setattr(supervisor, "tmux", lambda *a, **k: killed.append(a))
    monkeypatch.setattr(common, "append_event", lambda record: None)
    assert supervisor.stop_idle_sessions([_row(10, 1, cmd="claude")], now) == ["gamma"]
    assert killed == [("kill-session", "-t", "=s-gamma")]
    assert entry["state"] == named.ACTIVE       # 還是開著：下一則訊息 deliver() 會 --resume 接回


def test_last_activity_ignores_metadata_written_while_idle(tmp_path):
    """真實情況：閒了 24 小時，mtime 卻很新，因為 Claude Code 一直補沒有 timestamp 的行。"""
    path = tmp_path / "t.jsonl"
    rows = [{"type": "assistant", "timestamp": "2026-11-05T01:58:50.089Z"}, {"type": "custom-title"}, {"type": "mode"}]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert supervisor.last_activity(path) == 1793843930.089
    assert path.stat().st_mtime - supervisor.last_activity(path) > 3600


def test_last_activity_falls_back_to_mtime_when_it_cannot_tell(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text('{"type": "mode"}\nnot json\n[1, 2]\n')
    assert supervisor.last_activity(path) == path.stat().st_mtime
    assert supervisor.last_activity(None) == 0
    assert supervisor.last_activity(tmp_path / "missing.jsonl") == 0


def test_last_activity_counts_a_running_subagent(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps({"timestamp": "2026-11-05T01:58:50Z"}) + "\n")
    agent = tmp_path / "t" / "subagents" / "agent-1.jsonl"
    agent.parent.mkdir(parents=True)
    agent.write_text("{}\n")
    assert supervisor.last_activity(path) == agent.stat().st_mtime


def test_session_with_a_recent_turn_survives_a_quiet_screen(monkeypatch, tmp_path):
    """畫面閒著、但對話最後一筆剛寫：背景 agent 還在回報，不能收。"""
    now = time.time()
    transcript = tmp_path / "t.jsonl"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    transcript.write_text(json.dumps({"timestamp": stamp}) + "\n")
    monkeypatch.setattr(named, "load", lambda: {"gamma": {"name": "gamma", "state": named.ACTIVE}})
    monkeypatch.setattr(named, "transcript", lambda e: transcript)
    monkeypatch.setattr(supervisor, "pane_info", lambda name: (10, int(now - 24 * HOUR)))
    monkeypatch.setattr(supervisor, "pane_text", lambda *a, **k: pytest.fail("對話還有動靜，不用看畫面"))
    assert supervisor.stop_idle_sessions([], now) == []


def test_recent_session_is_left_alone_without_reading_anything(monkeypatch, tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}")
    now = transcript.stat().st_mtime + 60
    monkeypatch.setattr(supervisor, "last_activity", lambda path: pytest.fail("每分鐘都讀對話太浪費"))
    monkeypatch.setattr(named, "load", lambda: {"gamma": {"name": "gamma", "state": named.ACTIVE}})
    monkeypatch.setattr(named, "transcript", lambda e: transcript)
    monkeypatch.setattr(supervisor, "pane_info", lambda name: (10, int(now - 60)))
    monkeypatch.setattr(supervisor, "pane_text", lambda *a, **k: pytest.fail("每分鐘都抓畫面太浪費"))
    assert supervisor.stop_idle_sessions([], now) == []


def _alex(monkeypatch, *, rss):
    calls = []
    monkeypatch.setattr(supervisor, "trim_logs", lambda: None)
    monkeypatch.setattr(supervisor, "stop_idle_sessions", lambda rows, now: [])
    monkeypatch.setattr(supervisor, "process_table", lambda: [_row(10, 1, rss, "claude")])
    monkeypatch.setattr(supervisor, "pane_info", lambda name: (10, 0))
    monkeypatch.setattr(supervisor, "pane_text", lambda *a, **k: "")
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: False)
    monkeypatch.setattr(supervisor, "stop", lambda: calls.append("stop"))
    monkeypatch.setattr(supervisor, "start", lambda: calls.append("start"))
    monkeypatch.setattr(supervisor, "load_state", lambda: {"started_at": 123.0, "restarts": [123.0]})
    return calls


def test_oversized_idle_alex_restarts_and_state_keeps_the_new_start_time(monkeypatch):
    calls = _alex(monkeypatch, rss=3000)
    state = {"started_at": 1.0}
    supervisor.bound_memory(state, now=100 * HOUR)
    assert calls == ["stop", "start"]
    # ensure() 最後會把 state 存回去：沒拿到新的 started_at，channel 檢查會以為開很久了、馬上發告警
    assert state["started_at"] == 123.0 and state["restarts"] == [123.0]
    assert state["alex_memory_restart_at"] == 100 * HOUR


def test_normal_alex_is_not_touched(monkeypatch):
    calls = _alex(monkeypatch, rss=600)
    supervisor.bound_memory({}, now=100 * HOUR)
    assert calls == []


def test_oversized_alex_waits_for_the_cooldown(monkeypatch):
    calls = _alex(monkeypatch, rss=3000)
    supervisor.bound_memory({"alex_memory_restart_at": 99 * HOUR}, now=100 * HOUR)
    assert calls == []


# ---------------------------------------------------------------------------
# log 和對話檔
# ---------------------------------------------------------------------------

def test_trim_tail_keeps_whole_lines_and_the_writers_file(tmp_path):
    path = tmp_path / "hubd.log"
    path.write_bytes(b"".join(b"line %06d\n" % i for i in range(1000)))
    writer = os.open(path, os.O_WRONLY | os.O_APPEND)     # launchd 就是這樣開著 log 的
    inode = path.stat().st_ino
    assert supervisor.trim_tail(path, limit=1000, keep=100)
    os.write(writer, b"after trim\n")
    os.close(writer)
    data = path.read_bytes()
    assert path.stat().st_ino == inode
    assert data.startswith(b"line ") and data.endswith(b"line 000999\nafter trim\n")
    assert len(data) <= 100 + len(b"after trim\n")


def test_trim_tail_leaves_small_and_missing_files_alone(tmp_path):
    path = tmp_path / "small.log"
    path.write_text("short\n")
    assert not supervisor.trim_tail(path, limit=1000, keep=100)
    assert path.read_text() == "short\n"
    assert not supervisor.trim_tail(tmp_path / "missing.log")


def test_alex_transcript_oversized(monkeypatch, tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_bytes(b"x" * 11)
    monkeypatch.setattr(common, "alex_transcript", lambda: path)
    monkeypatch.setattr(common, "ALEX_TRANSCRIPT_LIMIT", 10)
    assert common.alex_transcript_oversized()
    monkeypatch.setattr(common, "ALEX_TRANSCRIPT_LIMIT", 11)
    assert not common.alex_transcript_oversized()
    monkeypatch.setattr(common, "alex_transcript", lambda: None)
    assert not common.alex_transcript_oversized()


# ---------------------------------------------------------------------------
# 做完的請求移到 #archive
# ---------------------------------------------------------------------------

TEXT = ("**Merge 請求**｜來自 mbp｜PID 71368\n審查：<http://localhost:8799/1793928780-4242/>\n"
        "說明：畫面與文案完成\n原因：排程因衝突停下")


def _discord(monkeypatch, *, author_bot=True, posted="new-id", channel="arch"):
    api, posts = [], []

    def fake_api(method, path, body=None):
        api.append((method, path))
        return {"content": TEXT, "author": {"bot": author_bot}} if method == "GET" else {}

    def fake_post(text, channel_id=None, components=None, **kw):
        posts.append((text, channel_id))
        return posted

    monkeypatch.setattr(common, "discord_api", fake_api)
    monkeypatch.setattr(common, "discord_post", fake_post)
    monkeypatch.setattr(common, "discord_channel_named", lambda name: channel)
    monkeypatch.setattr(common, "config", dict)
    return api, posts


def test_archived_text_marks_done_and_removes_the_dead_link():
    assert notify_cli.archived_text(TEXT) == "✅ **Merge 請求**｜來自 mbp｜PID 71368\n說明：畫面與文案完成\n原因：排程因衝突停下"


def test_archive_copies_then_deletes(monkeypatch):
    api, posts = _discord(monkeypatch)
    assert notify_cli.archive("m1", "alex") == {"archived": "new-id", "deleted": True, "review": "1793928780-4242"}
    assert posts[0][1] == "arch"
    assert api[-1] == ("DELETE", "/channels/alex/messages/m1")


def test_archive_uses_the_configured_channel_without_looking_it_up(monkeypatch):
    _, posts = _discord(monkeypatch, channel=None)      # 限流時查頻道會是空的
    monkeypatch.setattr(common, "config", lambda: {"archive_channel_id": "from-config"})
    assert notify_cli.archive("m1", "alex")["archived"] == "new-id"
    assert posts[0][1] == "from-config"


def test_archive_refuses_a_humans_message(monkeypatch):
    api, posts = _discord(monkeypatch, author_bot=False)
    assert notify_cli.archive("m1", "alex") is None
    assert not posts and all(method != "DELETE" for method, _ in api)


@pytest.mark.parametrize("kwargs", [{"posted": None}, {"channel": None}])
def test_archive_keeps_the_original_when_the_copy_cannot_be_made(monkeypatch, kwargs):
    api, _ = _discord(monkeypatch, **kwargs)
    assert notify_cli.archive("m1", "alex") is None
    assert all(method != "DELETE" for method, _ in api)


# ── replies：owner 在 Discord 回覆通知，要傳得回 session（2026-11-17）──

def _replies_api(monkeypatch, messages):
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path))
        return messages if method == "GET" else {}

    monkeypatch.setattr(common, "discord_api", fake_api)
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": "alex"})
    monkeypatch.setattr(common, "owner_discord_id", lambda: "42")
    return calls


def _msg(mid, author="42", ref="1000000001", content="merge", bot=False):
    m = {"id": mid, "author": {"id": author, "bot": bot}, "content": content, "timestamp": "2026-11-17T07:00:00"}
    if ref:
        m["message_reference"] = {"message_id": ref}
    return m


def test_replies_only_count_owners_replies_to_this_request(monkeypatch):
    calls = _replies_api(monkeypatch, [
        _msg("1000000005", content="later"),
        _msg("1000000003", content="yes"),
        _msg("1000000004", author="7"),                  # 別人
        _msg("1000000006", ref="1000000002"),            # 回別則
        _msg("1000000007", ref=None),                    # 沒用「回覆」
        _msg("1000000008", author="99", bot=True),       # bot 自己
    ])
    got = notify_cli.replies("1000000001", ack=True)
    assert [r["content"] for r in got] == ["yes", "later"]       # 舊的在前
    assert calls[0] == ("GET", "/channels/alex/messages?after=1000000001&limit=100")
    acked = [path for method, path in calls if method == "PUT"]
    assert acked == ["/channels/alex/messages/1000000003/reactions/%F0%9F%91%80/@me",
                     "/channels/alex/messages/1000000005/reactions/%F0%9F%91%80/@me"]


def test_replies_without_ack_never_touches_discord_state(monkeypatch):
    calls = _replies_api(monkeypatch, [_msg("1000000003")])
    assert len(notify_cli.replies("1000000001")) == 1
    assert all(method == "GET" for method, _ in calls)


@pytest.mark.parametrize("bad", ["", "abc", "1/../2", "123"])
def test_replies_rejects_ids_that_are_not_snowflakes(monkeypatch, bad):
    calls = _replies_api(monkeypatch, [_msg("1000000003")])
    assert notify_cli.replies(bad) == [] and calls == []


def test_replies_needs_the_whitelisted_account(monkeypatch):
    calls = _replies_api(monkeypatch, [_msg("1000000003")])
    monkeypatch.setattr(common, "owner_discord_id", lambda: "")
    assert notify_cli.replies("1000000001") == [] and calls == []
