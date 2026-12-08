"""owner 2026-11-22：安靜時段（9:30 前 5 小時）不叫醒 Alex，但回饋、故障照常馬上開 worker；Alex 以外的 Discord plugin 收掉。
不碰真的時鐘、Discord、行程。"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, hubd, supervisor, workers  # noqa: E402
from hub.common import quiet_until as REAL_QUIET_UNTIL  # noqa: E402  conftest 會把 common.quiet_until 換掉



def at(hh: int, mm: int = 0, day: int = 23) -> datetime:
    return datetime(2026, 11, day, hh, mm)


# ---------------------------------------------------------------------------
# quiet_until
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("now,expected", [
    (at(4, 29), None),                   # 窗會在 9:29 前結束：用的是本來閒著的額度，不擋
    (at(4, 30), at(9, 30)),
    (at(7, 0), at(9, 30)),
    (at(9, 29), at(9, 30)),
    (at(9, 30), None),                   # 他的窗開了
    (at(23, 0), None),
    (at(1, 0), None),
])
def test_quiet_window_is_the_five_hours_before_the_anchor(now, expected):
    assert REAL_QUIET_UNTIL(now, "09:30") == expected


def test_anchor_before_five_am_starts_the_day_before():
    assert REAL_QUIET_UNTIL(at(23, 30, day=22), "02:00") == at(2, 0)
    assert REAL_QUIET_UNTIL(at(1, 59), "02:00") == at(2, 0)
    assert REAL_QUIET_UNTIL(at(20, 59, day=22), "02:00") is None


@pytest.fixture
def pacific(monkeypatch):
    """本地時區換成美西（mini 的時區），測完換回來。"""
    import time
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_dst_counts_real_elapsed_hours(pacific):
    """2026-03-08 02:00 時鐘跳到 03:00：前一晚 22:30 離 04:00 其實只剩 4.5 小時，要擋（資安審查 2026-11-22）。
    11-01 01:00 重複一次：前一晚 23:30 離 04:00 其實有 5.5 小時，不擋。"""
    assert REAL_QUIET_UNTIL(datetime(2026, 3, 7, 22, 30), "04:00") == datetime(2026, 3, 8, 4, 0)
    assert REAL_QUIET_UNTIL(datetime(2026, 10, 31, 23, 30), "04:00") is None
    assert REAL_QUIET_UNTIL(datetime(2026, 11, 1, 0, 30), "04:00") == datetime(2026, 11, 1, 4, 0)
    assert REAL_QUIET_UNTIL(datetime(2026, 3, 8, 4, 30), "09:30") == datetime(2026, 3, 8, 9, 30)


@pytest.mark.parametrize("anchor", ["", None, "9點半", "25:00", "09:61"])
def test_no_or_broken_anchor_means_no_quiet_hours(anchor, monkeypatch):
    monkeypatch.setattr(common, "setting", lambda key: anchor)
    assert REAL_QUIET_UNTIL(at(7, 0)) is None


def test_anchor_comes_from_settings(monkeypatch):
    monkeypatch.setattr(common, "setting", lambda key: {"plan_window_anchor": "08:00"}[key])
    assert REAL_QUIET_UNTIL(at(7, 0)) == at(8, 0)
    assert REAL_QUIET_UNTIL(at(8, 30)) is None


# ---------------------------------------------------------------------------
# handle_event 在安靜時段
# ---------------------------------------------------------------------------

@pytest.fixture
def quiet(monkeypatch):
    posts = []
    monkeypatch.setattr(common, "quiet_until", lambda *a, **k: at(9, 30))
    monkeypatch.setattr(hubd, "_post_later", posts.append)
    monkeypatch.setattr(common, "discord_post", lambda *a, **k: pytest.fail("收件口不能同步貼 Discord（watcher 5 秒逾時）"))
    monkeypatch.setattr(workers, "spawn", lambda *a, **k: pytest.fail("安靜時段不該開 worker"))
    monkeypatch.setattr(hubd, "_forward_to_alex", lambda raw: pytest.fail("安靜時段不該叫醒 Alex"))
    monkeypatch.setattr(hubd, "handle_feedback", lambda meta: pytest.fail("安靜時段不該開 reply worker"))
    return posts


ISSUE = {"title": "LINE webhook 500", "meta": {"kind": "issue", "repo": "owner/demo", "issue": 412}}
FEEDBACK = {"meta": {"kind": "feedback", "repo": "owner/demo", "feedback_id": 9, "code": "abc123"}}
ALERT = {"title": "示範 watcher 連續失敗", "text": "已連續失敗 12 次", "meta": {"kind": "watcher_error"}}


def test_feedback_is_handled_right_away_even_in_quiet_hours(quiet, monkeypatch):
    """owner 2026-11-22：回饋、故障是最重要的，安靜時段也馬上開 worker。"""
    seen = []
    monkeypatch.setattr(hubd, "handle_feedback", lambda meta: seen.append(meta) or (202, {"ok": True, "worker": "r"}))
    assert hubd.handle_event(FEEDBACK, b"") == (202, {"ok": True, "worker": "r"})
    assert seen == [FEEDBACK["meta"]] and quiet == []


def test_issue_gets_a_worker_right_away_even_in_quiet_hours(quiet, monkeypatch):
    spawned, posted = [], []
    monkeypatch.setattr(common, "setting", lambda key: {"issue_handler": "worker"}[key])
    monkeypatch.setattr(workers, "spawn", lambda *a, **k: spawned.append(a) or
                        {"name": "diag-412", "model": "opus", "effort": "high"})
    monkeypatch.setattr(common, "discord_post", lambda text, *a, **k: posted.append(text))
    code, body = hubd.handle_event(ISSUE, b"")
    assert (code, body) == (202, {"ok": True, "worker": "diag-412"})
    assert spawned == [("owner/demo", 412, "diagnose")] and len(posted) == 1 and quiet == []


def test_issue_goes_to_alex_even_in_quiet_hours_when_alex_handles_issues(quiet, monkeypatch):
    sent = []
    monkeypatch.setattr(common, "setting", lambda key: {"issue_handler": "alex"}[key])
    monkeypatch.setattr(hubd, "_forward_to_alex", lambda raw: sent.append(raw) or (202, {"ok": True}))
    assert hubd.handle_event(ISSUE, b"raw") == (202, {"ok": True}) and sent == [b"raw"] and quiet == []


def test_one_shot_alerts_are_posted_without_alex(quiet):
    code, body = hubd.handle_event(ALERT, b"")
    assert code == 202 and body["quiet"]
    assert len(quiet) == 1 and "示範 watcher 連續失敗" in quiet[0] and "已連續失敗 12 次" in quiet[0]
    assert "沒叫醒 Alex" in quiet[0]


def test_outside_quiet_hours_nothing_changes(monkeypatch):
    sent = []
    monkeypatch.setattr(hubd, "_forward_to_alex", lambda raw: sent.append(raw) or (202, {"ok": True}))
    assert hubd.handle_event(ALERT, b"raw") == (202, {"ok": True}) and sent == [b"raw"]


# ---------------------------------------------------------------------------
# Alex 以外的 Discord plugin
# ---------------------------------------------------------------------------

ALEX = 100
ROWS = [
    (100, 50, 0, "claude --channels plugin:discord@claude-plugins-official"),
    (101, 100, 0, "bun run --cwd /Users/me/.claude/plugins/cache/claude-plugins-official/discord/0.0.6 --shell=bun start"),
    (102, 101, 0, "/Users/me/.bun/bin/bun server.ts"),
    (1684, 417, 0, "Cursor Helper: mcp-process"),
    (70061, 1684, 0, "bun run --cwd /Users/me/.claude/plugins/cache/claude-plugins-official/discord/0.0.5 --shell=bun start"),
    (70063, 70061, 0, "/Users/me/.bun/bin/bun server.ts"),
    (2976, 1684, 0, "node /Users/me/.claude/plugins/cache/connect-local/connect/0.8.0/mcp/connect-mcp.mjs"),
]


def test_strays_are_discord_plugins_outside_alex_with_their_children():
    assert sorted(r[0] for r in supervisor.stray_discord_plugins(ROWS, ALEX)) == [70061, 70063]
    assert supervisor.stray_discord_plugins(ROWS, None) == []                 # Alex 在換：不能誤殺它那支
    assert supervisor.stray_discord_plugins(ROWS[:3], ALEX) == []
    assert supervisor.stray_discord_plugins(ROWS[1:], ALEX) == []             # 那支 Alex 不在行程表裡：pid 跟表不同步


@pytest.fixture
def kills(monkeypatch):
    killed, posts = [], []
    monkeypatch.setattr(supervisor, "_terminate", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(common, "discord_post", lambda text, *a, **k: posts.append(text))
    return killed, posts


def test_stop_strays_waits_a_round_then_kills_and_tells_once_a_day(kills):
    killed, posts = kills
    state = {}
    assert supervisor.stop_stray_discord(state, ROWS, ALEX, 1000.0) == [] and killed == []   # 第一次看到：先記著
    assert sorted(supervisor.stop_stray_discord(state, ROWS, ALEX, 1060.0)) == [70061, 70063]
    assert len(posts) == 1 and "Cursor Helper: mcp-process" in posts[0]
    supervisor.stop_stray_discord(state, ROWS, ALEX, 2000.0)
    assert len(posts) == 1 and len(killed) == 4                               # 還在就照樣收，不再講
    supervisor.stop_stray_discord(state, ROWS, ALEX, 1060.0 + supervisor.STRAY_NOTE_EVERY_S + 1)
    assert len(posts) == 2
    assert 101 not in killed and 102 not in killed                            # Alex 自己那支不動


def test_a_child_that_started_after_the_first_look_is_killed_too(kills):
    """第一輪 `bun server.ts` 還沒開：第二輪收外層時連它一起收，不然它變成沒有路徑的孤兒、再也認不出來（資安審查）。"""
    killed, _ = kills
    state = {}
    supervisor.stop_stray_discord(state, [r for r in ROWS if r[0] != 70063], ALEX, 1000.0)
    assert sorted(supervisor.stop_stray_discord(state, ROWS, ALEX, 1060.0)) == [70061, 70063]
    assert killed.index(70063) < killed.index(70061)                         # 子孫先收


def test_alex_restarting_between_reads_does_not_kill_its_new_plugin(kills):
    """這一輪拿到的是舊 Alex 的 pid、行程表裡卻已經是新 Alex（資安審查 2026-11-22）。"""
    killed, _ = kills
    new_alex = [(200, 50, 0, "claude --channels plugin:discord@claude-plugins-official"),
                (201, 200, 0, "bun run --cwd /Users/me/.claude/plugins/cache/claude-plugins-official/discord/0.0.6 start"),
                (202, 201, 0, "/Users/me/.bun/bin/bun server.ts"),
                (100, 50, 0, "claude（舊的還沒退乾淨）")]
    state = {}
    supervisor.stop_stray_discord(state, new_alex, ALEX, 1000.0)              # 舊 pid 還在：新那支看起來是外人
    assert killed == []
    supervisor.stop_stray_discord(state, new_alex, 200, 1060.0)               # 下一輪：換成新 Alex，不算
    supervisor.stop_stray_discord(state, new_alex, 200, 1120.0)
    assert killed == []
