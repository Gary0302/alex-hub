"""面板和各種文字顯示的修正（2026-11-20 審查）：context 上限、<synthetic>、spinner 那一行、Discord plugin 旗標、時區。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import claude_state, common, status, workers  # noqa: E402


def _row(**kw):
    base = {"kind": "alex", "name": "Alex", "alive": True, "busy": False, "doing": "", "last": None,
            "context": 250_000, "window": 1_000_000, "model": "opus", "effort": "xhigh", "since": None,
            "extra": "", "cache": None, "goal": None}
    return {**base, **kw}


def test_context_window_comes_from_the_statusline_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_state, "SNAP_DIR", tmp_path)
    sid = "0219849d-d171-433e-904e-3ebdb60a1794"
    (tmp_path / f"{sid}.json").write_text(json.dumps({"context_size": 1_000_000}))
    assert claude_state.context_window(sid, 500_000) == 1_000_000
    assert claude_state.context_window("aaaaaaaa-0000-4000-8000-000000000001", 500_000) == 500_000   # 沒有快照
    assert claude_state.context_window(None) is None


def test_synthetic_error_messages_do_not_reset_context_to_zero(tmp_path):
    path = tmp_path / "t.jsonl"
    real = {"message": {"role": "assistant", "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 10, "cache_read_input_tokens": 240_000}}}
    fake = {"message": {"role": "assistant", "model": "<synthetic>", "usage": {"input_tokens": 0}}}
    path.write_text("\n".join(json.dumps(x) for x in (real, fake)) + "\n")
    assert common.transcript_usage(path)["context"] == 240_010


def test_busy_text_is_the_spinner_line_not_a_tip():
    tail = "✳ Fiddle-faddling… (1m 3s · ↓ 4.5k tokens)\n  ⎿  Tip: Use ctrl+v to paste images"
    assert status.doing_line(tail).startswith("✳ Fiddle-faddling")
    assert status.doing_line("讀檔中\n  ⎿  Tip: x") == "讀檔中"
    assert status.doing_line("") == ""


def test_discord_down_is_its_own_flag_not_a_stuck_screen():
    level, text = status._session_row(_row(discord_down=True), time.time())
    assert level == "bad" and "Discord plugin 不在" in text and "畫面卡在" not in text
    level, text = status._session_row(_row(extra="dev_warning", discord_down=True), time.time())
    assert "開發 channel 警告" in text and "dev_warning" not in text
    level, text = status._session_row(_row(), time.time())
    assert level == "ok" and "（25%）" in text


def test_resumed_worker_minutes_count_from_the_resume(monkeypatch):
    now = time.time()
    monkeypatch.setattr(common, "transcript_usage", lambda path: None)
    entry = {"started_at": now - 8 * 86400, "resumed_at": now - 120, "session_id": "x"}
    assert workers.usage_line(entry, now).startswith("2 分")


def test_discord_down_notice_uses_taipei_time():
    from datetime import datetime
    ts = 1795141714            # 台北 11-20 10:28；mini 的 shell 是太平洋時間（11-19 18:28）
    assert f"{datetime.fromtimestamp(ts, common.TZ_TAIPEI):%m-%d %H:%M}" == "11-20 10:28"
    src = (HUB / "hub" / "supervisor.py").read_text()
    assert "datetime.fromtimestamp(down_since)" not in src and "datetime.fromtimestamp(since)" not in src


def test_hubd_waits_for_the_network_instead_of_crashing(monkeypatch):
    import urllib.error
    hubd = __import__("pytest").importorskip("hub.hubd")
    calls, logs = [], []

    def api(path):
        calls.append(path)
        if len(calls) < 3:
            raise urllib.error.URLError("nodename nor servname provided")
        return {"guild_id": "42"}

    monkeypatch.setattr(hubd, "_api", api)
    monkeypatch.setattr(hubd, "log", logs.append)
    assert hubd.wait_for_guild("c", sleep=lambda s: None) == 42
    assert len(calls) == 3 and len(logs) == 1


def test_hubd_still_crashes_on_a_real_discord_error(monkeypatch):
    import urllib.error
    import pytest
    hubd = pytest.importorskip("hub.hubd")

    def api(path):
        raise urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)

    monkeypatch.setattr(hubd, "_api", api)
    with pytest.raises(urllib.error.HTTPError):
        hubd.wait_for_guild("c", sleep=lambda s: None)


def test_discord_api_waits_out_a_rate_limit_once(monkeypatch):
    import io
    import urllib.error
    import urllib.request
    monkeypatch.setattr(common, "_discord_token", lambda: "t")
    slept, calls = [], []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=10):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError("u", 429, "Too Many", {}, io.BytesIO(b'{"retry_after": 1.5}'))
        return Resp(b'{"id": "9"}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(common.time, "sleep", slept.append)
    assert common.discord_api("POST", "/channels/1/messages", {"content": "x"}) == {"id": "9"}
    assert slept == [1.5] and len(calls) == 2


def test_command_on_an_idle_stopped_session_resumes_it_first(monkeypatch):
    import pytest
    hubd = pytest.importorskip("hub.hubd")
    from hub import named, session_ctl
    did = []
    monkeypatch.setattr(named, "find", lambda t: {"name": "beta", "state": named.ACTIVE})
    monkeypatch.setattr(named, "_alive", lambda t: False)
    monkeypatch.setattr(named, "ensure_running", lambda e: did.append("resume") or True)
    monkeypatch.setattr(named, "wait_ready", lambda t: did.append("ready") or True)
    monkeypatch.setattr(session_ctl, "execute", lambda typed, cmd, target=None, wait_idle_s=0: (
        did.append(("run", typed, target)) or (None, True, "ok")))
    assert hubd.alex_command("/context", target="s-beta") == (None, True, "ok")
    assert did == ["resume", "ready", ("run", "/context", "s-beta")]
    monkeypatch.setattr(named, "wait_ready", lambda t: False)
    reason, _, _ = hubd.alex_command("/context", target="s-beta")
    assert "45 秒內沒看到輸入框" in reason


def test_relay_skips_a_line_longer_than_the_read_window(tmp_path, monkeypatch):
    """2MB 以上的一行（大的工具結果）：以前 offset 永遠卡住，之後什麼都不轉貼（2026-11-20 審查）。"""
    from hub import named
    monkeypatch.setattr(named, "REGISTRY", tmp_path / "sessions.json")
    monkeypatch.setattr(named, "LOCK_FILE", tmp_path / "sessions.lock")
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(named, "_pane_pid", lambda tmux: None)
    path = tmp_path / "t.jsonl"
    big = json.dumps({"type": "user", "message": {"content": "x" * 2_100_000}})
    final = json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                                         "content": [{"type": "text", "text": "做完了"}]}})
    path.write_text(big + "\n" + final + "\n")
    monkeypatch.setattr(named, "transcript", lambda e: path)
    with named._registry() as reg:
        reg["beta"] = {"name": "beta", "state": named.ACTIVE, "channel_id": "1", "session_id": "x", "offset": 0}
    named.take_new("beta")                                       # 第一輪：跳過那一大行
    assert named.load()["beta"]["offset"] == len(big) + 1
    items = named.take_new("beta")
    assert any("做完了" in text for _, text in items)


def test_names_with_the_tmux_prefix_are_refused():
    import pytest
    from hub import named
    with pytest.raises(named.SessionError, match="s-"):
        named.check_name_and_channel("s-foo", "1", None, set())


def test_plan_usage_takes_the_highest_number_in_the_current_window():
    """ts 最新的不一定是最新的數字：閒著的 session 重畫 statusline 時帶的是舊的用量。"""
    snaps = [
        {"ts": 300, "rate_limits": {"five_hour": None, "seven_day": {"used_percentage": 21, "resets_at": 9000}}},
        {"ts": 299, "rate_limits": {"five_hour": {"used_percentage": 64, "resets_at": 5000},
                                    "seven_day": {"used_percentage": 25, "resets_at": 9000}}},
        {"ts": 100, "rate_limits": {"five_hour": {"used_percentage": 90, "resets_at": 1000}}},   # 上一個 5 小時窗
    ]
    p = claude_state.plan(snaps)
    assert p["seven_day"]["used_percentage"] == 25 and p["five_hour"]["used_percentage"] == 64 and p["ts"] == 299
    assert claude_state.plan([{"ts": 1, "rate_limits": None}]) is None
