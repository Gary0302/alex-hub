"""Alex 自己要求重開（supervisor.py restart-me）：留單 → 等它閒下來才重開 → 開好把待辦交回去。不碰 tmux、不碰 Discord。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, session_ctl, supervisor  # noqa: E402

NOW = 1_800_000_000.0


@pytest.fixture
def sv(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(supervisor, "STATE_FILE", tmp_path / "supervisor.json")
    calls = {"restart": 0, "posts": [], "sent": []}

    def restart(state):
        calls["restart"] += 1
        state["started_at"] = NOW + 1

    monkeypatch.setattr(supervisor, "_restart_alex_quietly", restart)
    monkeypatch.setattr(common, "discord_post", lambda text, *a, **k: calls["posts"].append(text) or "1")
    monkeypatch.setattr(supervisor, "send", lambda text, source="manual": calls["sent"].append(text) or {})
    monkeypatch.setattr(supervisor, "log", lambda msg: None)
    monkeypatch.setattr(supervisor, "pane_info", lambda name: (111, int(NOW - 600)))
    monkeypatch.setattr(supervisor, "process_table", lambda: [])
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: False)
    return calls


def test_refuses_when_it_just_restarted_itself():
    assert supervisor.self_restart_refusal([], NOW) is None
    assert supervisor.self_restart_refusal([NOW - 3 * 3600], NOW) is None            # 一小時前的不算
    assert "分鐘內不再重開" in supervisor.self_restart_refusal([NOW - 60], NOW)
    assert supervisor.self_restart_refusal([NOW - 50 * 60], NOW) is None
    assert "先停手" in supervisor.self_restart_refusal([NOW - 50 * 60, NOW - 35 * 60, NOW - 20 * 60], NOW)


def test_action_waits_for_the_turn_to_end():
    req = {"requested_at": NOW - 60}
    assert supervisor.self_restart_action(req, NOW, busy=False, bash=False, quiet_s=60) == "restart"
    assert supervisor.self_restart_action(req, NOW, busy=True, bash=False, quiet_s=60) == "wait"
    assert supervisor.self_restart_action(req, NOW, busy=False, bash=True, quiet_s=60) == "wait"     # 背景 Bash
    assert supervisor.self_restart_action(req, NOW, busy=False, bash=False, quiet_s=5) == "wait"     # 畫面剛動過
    assert supervisor.self_restart_action({"requested_at": NOW - 5}, NOW, False, False, 60) == "wait"  # 剛留單
    assert supervisor.self_restart_action({"requested_at": NOW - 3 * 3600}, NOW, False, False, 60) == "expire"


def test_request_needs_a_reason_and_respects_the_limit(sv):
    with pytest.raises(ValueError, match="--why"):
        supervisor.request_self_restart("  ", now=NOW)
    supervisor.save_state({"alex_self_restarts": [NOW - 60]})
    with pytest.raises(ValueError, match="不再重開"):
        supervisor.request_self_restart("載入新的 named.py", now=NOW)
    assert not supervisor.self_restart_file().exists()


def test_full_flow_restart_then_hand_back_the_todo(sv):
    msg = supervisor.request_self_restart("載入新的 named.py", "開 session demo，回 owner 連結", now=NOW - 60)
    assert "結束這一輪" in msg and "alex_events" in msg
    state = {"started_at": NOW - 3600}
    assert supervisor.self_restart(state, NOW) is True
    assert sv["restart"] == 1 and not supervisor.self_restart_file().exists()
    assert state["alex_self_restarts"] == [NOW]
    assert "載入新的 named.py" in sv["posts"][0] and "<@" not in sv["posts"][0]       # 只是告知，不 @
    assert supervisor.self_restart(state, NOW + 60) is False                          # 單已經收掉：不會再重開
    assert supervisor.deliver_then(state, NOW + 10) is False                          # 剛開：還沒好
    assert supervisor.deliver_then(state, NOW + 60) is True
    assert "開 session demo" in sv["sent"][0] and "self_restart_then" not in state
    assert supervisor.deliver_then(state, NOW + 120) is False                         # 只交一次


def test_waits_while_alex_is_busy(sv, monkeypatch):
    supervisor.request_self_restart("x", now=NOW - 60)
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: True)
    assert supervisor.self_restart({"started_at": NOW - 3600}, NOW) is False
    assert sv["restart"] == 0 and supervisor.self_restart_file().exists()


def test_already_restarted_for_another_reason_does_not_restart_again(sv):
    supervisor.request_self_restart("x", "接著做 y", now=NOW - 60)
    state = {"started_at": NOW - 30}                    # 留單之後 /restart 或記憶體上限已經重開過
    assert supervisor.self_restart(state, NOW) is False
    assert sv["restart"] == 0 and not supervisor.self_restart_file().exists()
    assert state["self_restart_then"]["then"] == "接著做 y"


def test_expired_request_is_dropped_without_restarting(sv):
    supervisor.request_self_restart("x", "接著做 y", now=NOW - 3 * 3600)
    assert supervisor.self_restart({"started_at": NOW - 4 * 3600}, NOW) is False
    assert sv["restart"] == 0 and not supervisor.self_restart_file().exists()
    assert "取消了" in sv["posts"][0]                                               # 要講，不能只寫 log
    assert "接著做 y" in sv["sent"][0]


def test_todo_is_dropped_if_alex_never_gets_ready(sv):
    state = {"started_at": NOW, "self_restart_then": {"at": NOW - 31 * 60, "why": "x", "then": "y"}}
    assert supervisor.deliver_then(state, NOW + 60) is False
    assert "self_restart_then" not in state and not sv["sent"]


def test_cli_prints_refusal_and_exits_1(sv, monkeypatch, capsys):
    supervisor.save_state({"alex_self_restarts": [supervisor.time.time() - 30]})
    monkeypatch.setattr(sys, "argv", ["supervisor.py", "restart-me", "--why", "x"])
    assert supervisor.main() == 1
    assert "沒收單" in capsys.readouterr().out


def test_reload_backups_survive_new_year(tmp_path, monkeypatch):
    """備份名字有年份、照時間留最新的 10 份（以前 %m%d 照字排，1 月的備份一做完就被刪）。"""
    import os
    from datetime import datetime
    from hub import reload as rl
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(rl, "BACKUPS", tmp_path / "backups")
    (tmp_path / "sessions.json").write_text("{}")
    for i in range(12):
        d = tmp_path / "backups" / f"reload-12{i:02d}-000000"
        d.mkdir(parents=True)
        os.utime(d, (1_790_000_000 + i, 1_790_000_000 + i))
    now = datetime(2027, 1, 2, 9, 0, tzinfo=common.TZ_TAIPEI).timestamp()
    dest = rl.backup(now)
    left = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert dest.name == "reload-20270102-090000" and dest.exists() and (dest / "sessions.json").exists()
    assert len(left) == rl.KEEP_BACKUPS and "reload-1200-000000" not in left and "reload-1211-000000" in left


def test_housekeeping_still_runs_while_alex_cannot_stay_up(sv, monkeypatch):
    ran = []
    monkeypatch.setattr(supervisor, "alive", lambda: False)
    monkeypatch.setattr(supervisor, "housekeeping", lambda state: ran.append("hk"))
    monkeypatch.setattr(supervisor, "log", lambda msg: None)
    monkeypatch.setattr(supervisor, "start", lambda: ran.append("start"))
    assert supervisor.ensure() == 0 and ran == ["start", "hk"]                   # 先開 Alex，巡檢可能跑兩分鐘
    ran.clear()
    supervisor.save_state({"restarts": [supervisor.time.time()] * supervisor.MAX_RESTARTS_30M})
    monkeypatch.setattr(common, "discord_post", lambda text, *a, **k: None)          # 斷網：沒發出去
    assert supervisor.ensure() == 1 and ran == ["hk"]
    assert not supervisor.load_state().get("gave_up_notified")                      # 下一分鐘再試


def test_watcher_alarm_waits_after_downtime_and_retries_failed_posts(sv, monkeypatch, tmp_path):
    ws = tmp_path / "watcher.json"
    ws.write_text('{"last_ok_tick": "2026-01-01T00:00:00+08:00"}')
    monkeypatch.setattr(common, "projects", lambda: {"s": {"watcher_state": str(ws)}})
    import hub.workers as w
    monkeypatch.setattr(w, "reap", lambda: [])
    for name in ("patrol", "session_digest", "bound_memory"):
        monkeypatch.setattr(supervisor, name, lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "revive_kept", lambda *a, **k: [])
    import hub.threads as th
    import hub.user_tmux as ut
    monkeypatch.setattr(ut, "sync_live", lambda: None)
    monkeypatch.setattr(ut, "revive", lambda: [])
    monkeypatch.setattr(th, "sweep", lambda: [])
    state = {"checked_at": supervisor.time.time() - 2 * supervisor.WATCHER_STALE_S}   # mini 剛開機
    supervisor.housekeeping(state)
    assert not sv["posts"]
    state["checked_at"] = supervisor.time.time()
    supervisor.housekeeping(state)
    assert not sv["posts"]                                                             # 下一分鐘也還在寬限期
    state["watcher_grace_until"] = 0
    monkeypatch.setattr(common, "discord_post", lambda text, *a, **k: None)
    supervisor.housekeeping(state)
    assert "watcher_stale_s" not in state                                             # 沒發出去：不記


def test_reload_notes_when_alex_tools_are_older_than_the_code(tmp_path):
    import os
    from hub import reload as rl
    (tmp_path / "named.py").write_text("x")
    os.utime(tmp_path / "named.py", (2000, 2000))
    assert rl.alex_tools_stale(1000, tmp_path) is True          # 程式比 Alex 開起來的時間新
    assert rl.alex_tools_stale(3000, tmp_path) is False
    assert rl.alex_tools_stale(None, tmp_path) is False


def test_save_state_keeps_a_newer_start_written_by_another_process(sv):
    supervisor.save_state({"started_at": NOW, "restarts": [NOW], "x": 1})
    stale = {"started_at": NOW - 600, "restarts": [NOW - 600], "x": 2}      # ensure() 開頭讀到的
    supervisor.save_state(stale)
    got = supervisor.load_state()
    assert got["started_at"] == NOW and got["restarts"] == [NOW] and got["x"] == 2
