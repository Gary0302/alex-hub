"""整套系統一鍵關／開（hub/system.py，owner 2026-12-05）。不碰 tmux、不碰 Discord、不關機。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, hubd, named, supervisor, system, workers  # noqa: E402


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(system, "kick_supervisor", lambda: True)
    monkeypatch.setattr(system, "schedule_shutdown", lambda *a, **k: pytest.fail("測試不能關機"))
    posts = []
    monkeypatch.setattr(common, "discord_post", lambda text, *a, **k: posts.append((text, a, k)) or "1")
    monkeypatch.setattr(common, "append_event", lambda *a, **k: None)
    return posts


def _nothing_running(monkeypatch):
    monkeypatch.setattr(system, "running", lambda: {"alex": (False, False), "sessions": [], "workers": []})
    monkeypatch.setattr(workers, "stop_all", lambda reason: [])


def test_off_then_on_flips_the_flag(state, monkeypatch):
    _nothing_running(monkeypatch)
    assert not system.is_off()
    system.turn_off("測試")
    assert system.is_off()
    assert system.state()["by"] == "測試"
    assert "開了" in system.turn_on("測試")
    assert not system.is_off()


def test_off_stops_workers_and_sessions_before_alex(state, monkeypatch):
    order = []
    monkeypatch.setattr(system, "running", lambda: {"alex": (True, True), "sessions": [("one", False)],
                                                     "workers": [("diag-1-1", True)]})
    monkeypatch.setattr(workers, "stop_all", lambda reason: order.append("workers") or
                        [{"name": "diag-1-1", "channel_id": "55"}])
    monkeypatch.setattr(system, "_tmux_kill", lambda name: order.append(f"kill {name}"))
    monkeypatch.setattr(supervisor, "stop", lambda: order.append("alex"))
    text = system.turn_off("測試")
    assert order == ["workers", f"kill {named.tmux_name('one')}", "alex"]     # Alex 最後：呼叫的可能就是它
    assert "diag-1-1" in text and "one" in text
    assert "做到一半被停的：diag-1-1、Alex" in text
    channels = [a[0] if a else k.get("channel_id") for _t, a, k in state]
    assert "55" in channels                                    # worker 的討論串收到一行
    assert any(k.get("components") == system.on_button() for _t, _a, k in state)   # 回報附「開啟」按鈕


def test_off_without_announce_does_not_post(state, monkeypatch):
    _nothing_running(monkeypatch)
    system.turn_off("Discord", announce=False)
    assert state == []


def test_shutdown_is_scheduled_only_when_asked(state, monkeypatch):
    _nothing_running(monkeypatch)
    asked = []
    monkeypatch.setattr(system, "schedule_shutdown", lambda *a, **k: asked.append(1))
    system.turn_off("測試")
    assert asked == []
    text = system.turn_off("測試", shutdown=True)
    assert asked == [1]
    assert "電源鍵" in text


def test_supervisor_does_nothing_while_off(state, monkeypatch):
    _nothing_running(monkeypatch)
    system.turn_off("測試")
    monkeypatch.setattr(supervisor, "alive", lambda: pytest.fail("關著不該看 Alex"))
    monkeypatch.setattr(supervisor, "housekeeping", lambda st: pytest.fail("關著不該照顧任何東西"))
    saved = {}
    monkeypatch.setattr(supervisor, "load_state", lambda: {})
    monkeypatch.setattr(supervisor, "save_state", lambda st: saved.update(st))
    assert supervisor.ensure() == 0
    assert saved.get("checked_at")                               # 面板看得出 supervisor 活著


def test_supervisor_start_refuses_while_off(state, monkeypatch):
    _nothing_running(monkeypatch)
    system.turn_off("測試")
    monkeypatch.setattr(supervisor, "alive", lambda: False)
    monkeypatch.setattr(supervisor, "tmux", lambda *a, **k: pytest.fail("關著不能開 Alex"))
    supervisor.start()


def test_workers_and_sessions_cannot_start_while_off(state, monkeypatch):
    _nothing_running(monkeypatch)
    system.turn_off("測試")
    with pytest.raises(workers.WorkerError, match="系統關著"):
        workers.spawn("your-org/your-app", 1, "diagnose")
    with pytest.raises(named.SessionError, match="系統關著"):
        named._spawn({"name": "one"})


def test_intake_queues_events_while_off(state, monkeypatch):
    _nothing_running(monkeypatch)
    system.turn_off("測試")
    code, body = hubd.handle_event({"meta": {"kind": "issue", "repo": "a/b", "issue": 3}}, b"")
    assert code == 503 and "系統關著" in body["error"]          # watcher 收到 503 會放回佇列


def test_off_summary_mentions_what_was_stopped():
    text = system.off_summary(["fix-2-1"], ["a", "b"], True, [], False)
    assert text.startswith("**整套系統關了**：收掉 Alex、具名 session 2 個（a、b）、worker 1 個（fix-2-1）")
    assert "做到一半" not in text
    assert "/system on" in text
    assert "本來就沒有" in system.off_summary([], [], False, [], False)


def test_stop_all_marks_running_workers_killed(state, monkeypatch, tmp_path):
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers.subprocess, "run", lambda *a, **k: None)
    with workers._registry() as reg:
        reg["diag-1-1"] = {"name": "diag-1-1", "state": workers.RUNNING}
        reg["fix-2-1"] = {"name": "fix-2-1", "state": "done"}
    stopped = workers.stop_all("系統關閉（測試）")
    assert [w["name"] for w in stopped] == ["diag-1-1"]
    reg = workers.load()
    assert reg["diag-1-1"]["state"] == "killed" and reg["diag-1-1"]["end_reason"] == "系統關閉（測試）"
    assert reg["fix-2-1"]["state"] == "done"


def test_merge_hold_all_holds_only_counting_down(monkeypatch, tmp_path):
    from hub import merge
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(merge, "PENDING_FILE", tmp_path / "merges.json")
    monkeypatch.setattr(merge, "PENDING_LOCK", tmp_path / "merges.lock")
    with merge._pending() as reg:
        reg["a/b#1"] = {"repo": "a/b", "pr": 1, "sha": "abc", "state": "pending", "deadline": 0}
        reg["a/b#2"] = {"repo": "a/b", "pr": 2, "sha": "def", "state": "running"}
    held = merge.hold_all(100.0)
    assert [e["pr"] for e in held] == [1]
    assert merge.take_due(10 ** 10) == []                       # 過了期限也不會被拿去自動 merge
    reg = common.load_json(merge.PENDING_FILE, {})
    assert reg["a/b#1"]["state"] == "held" and reg["a/b#2"]["state"] == "running"
    assert merge.start_manual("a/b", 1, "abc", 200.0) == "ok"   # Merge 按鈕照樣能按


def test_hold_auto_actions_rewrites_cards(monkeypatch):
    from hub import merge, user_reply
    monkeypatch.setattr(merge, "hold_all", lambda now: [{"project": "demo", "repo": "a/b", "pr": 7, "sha": "abc",
                                                          "channel": "9", "message_id": "10",
                                                          "content": "報告\n-# ⏱️ 10 分鐘後自動 merge"}])
    reasons, redrawn, edits = [], [], []
    monkeypatch.setattr(user_reply, "disable_pending",
                        lambda now, reason: reasons.append(reason) or [{"id": "r1"}])
    monkeypatch.setattr(hubd, "redraw_manual", lambda e: redrawn.append(e["id"]))
    monkeypatch.setattr(common, "discord_edit", lambda ch, mid, **k: edits.append((ch, mid, k)))
    lines = hubd.hold_auto_actions(1.0)
    assert len(lines) == 2 and redrawn == ["r1"] and "系統關" in reasons[0]
    ch, mid, k = edits[0]
    assert (ch, mid) == ("9", "10") and "整套系統關了" in k["text"] and "10 分鐘後" not in k["text"]


def test_background_kicks_skip_while_off(state, monkeypatch):
    from hub import plan_kick
    _nothing_running(monkeypatch)
    system.turn_off("測試")
    monkeypatch.setattr(common, "setting", lambda key: True)
    monkeypatch.setattr(plan_kick, "run", lambda: pytest.fail("關著不該開額度窗"))
    assert plan_kick.once() is None
    monkeypatch.setattr(common, "alex_transcript", lambda: pytest.fail("關著不該看 Alex 的 context"))
    assert hubd.auto_compact_once() is None
