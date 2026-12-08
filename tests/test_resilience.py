"""mini 重開、網路晚到、Claude Code 轉背景分出新 id 時，hub 自己恢復。不碰 tmux、不碰 Discord。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import claude_live, hubd, named, supervisor, user_tmux  # noqa: E402

A = "aaaaaaaa-0000-4000-8000-000000000001"
B = "bbbbbbbb-0000-4000-8000-000000000002"
C = "cccccccc-0000-4000-8000-000000000003"


def _turn(kind: str, ts: str) -> str:
    return json.dumps({"type": kind, "timestamp": ts, "message": {"content": "x"}})


def _write(folder: Path, sid: str, rows: list[str]) -> Path:
    path = folder / f"{sid}.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _at(iso: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _cont(parent: str, child: str, ts: str = "2026-11-18T10:00:00Z") -> str:
    return json.dumps({"type": "continued-in", "timestamp": ts, "sessionId": parent, "continuedInSessionId": child})


# --- claude_live --------------------------------------------------------------------------------

def test_live_session_reads_pid_file_and_checks_cwd(tmp_path):
    (tmp_path / "123.json").write_text(json.dumps({"sessionId": A, "cwd": "/x/APP", "name": "s-app"}))
    assert claude_live.live_session_id(123, meta_dir=tmp_path) == A
    assert claude_live.live_session_id(123, "/x/APP", meta_dir=tmp_path) == A
    assert claude_live.live_session_id(123, "/x/other", meta_dir=tmp_path) is None   # pid 被別的程式重用
    assert claude_live.live_session_id(999, meta_dir=tmp_path) is None
    assert claude_live.live_session_id(None, meta_dir=tmp_path) is None
    (tmp_path / "124.json").write_text(json.dumps({"sessionId": "../../etc", "cwd": "/x"}))
    assert claude_live.live_session_id(124, meta_dir=tmp_path) is None               # 不像 uuid 不收
    (tmp_path / "125.json").write_text("{broken")
    assert claude_live.live_session_id(125, meta_dir=tmp_path) is None


def test_continuations_and_last_turn(tmp_path):
    p = _write(tmp_path, A, [_turn("user", "2026-11-13T22:00:00Z"), _turn("assistant", "2026-11-13T22:42:00Z"),
                             _cont(A, B), json.dumps({"type": "cost-state"}), _cont(A, C), _cont(A, B)])
    assert claude_live.continuations(p) == [B, C]
    assert claude_live.last_turn(p) == "2026-11-13T22:42:00Z"
    assert claude_live.last_turn(tmp_path / "nope.jsonl") == ""
    assert claude_live.continuations(tmp_path / "nope.jsonl") == []


def test_latest_leaf_follows_real_work_not_stale_copies(tmp_path):
    """s-app-exp 的實況：A 在 11-16 被續寫到 B（後來在 B 做了好幾天），11-18 又分出 C（只是抄過去、沒再講話）。"""
    old = [_turn("user", "2026-11-13T22:35:00Z"), _turn("assistant", "2026-11-13T22:42:00Z")]
    _write(tmp_path, A, old + [_cont(A, B), _cont(A, C)])
    _write(tmp_path, B, old + [_turn("user", "2026-11-17T10:00:00Z"), _turn("assistant", "2026-11-18T02:53:00Z")])
    _write(tmp_path, C, old + [json.dumps({"type": "bridge-session"})])
    assert claude_live.latest_leaf(tmp_path, A) == B
    assert claude_live.latest_leaf(tmp_path, B) == B


def test_latest_leaf_stays_when_copy_is_not_newer_or_missing(tmp_path):
    old = [_turn("assistant", "2026-11-13T22:42:00Z")]
    _write(tmp_path, A, old + [_cont(A, B), _cont(A, C)])     # C 的檔不在
    _write(tmp_path, B, old)                                 # 一樣新：只是抄過去
    assert claude_live.latest_leaf(tmp_path, A) == A


def test_latest_leaf_survives_cycles_and_chains(tmp_path):
    _write(tmp_path, A, [_turn("assistant", "2026-11-01T00:00:00Z"), _cont(A, B)])
    _write(tmp_path, B, [_turn("assistant", "2026-11-02T00:00:00Z"), _cont(B, C)])
    _write(tmp_path, C, [_turn("assistant", "2026-11-03T00:00:00Z"), _cont(C, A)])
    assert claude_live.latest_leaf(tmp_path, A) == C


# --- named：跟著實際的 session id ---------------------------------------------------------------

def test_follow_live_switches_and_skips_copied_history(tmp_path, monkeypatch):
    monkeypatch.setattr(named.common, "transcript_dir", lambda cwd: tmp_path)
    meta = tmp_path / "meta"
    meta.mkdir()
    _write(tmp_path, A, [_turn("user", "2026-11-18T00:00:00Z"), _turn("assistant", "2026-11-18T00:05:00Z")])
    entry = {"name": "app", "session_id": A, "offset": 10, "pid": 77, "cwd": "/x/APP"}
    (meta / "77.json").write_text(json.dumps({"sessionId": A, "cwd": "/x/APP"}))
    assert named.follow_live(entry, 77, meta) is False            # 還是同一份

    (meta / "77.json").write_text(json.dumps({"sessionId": B, "cwd": "/x/APP"}))
    assert named.follow_live(entry, 77, meta) is False            # 新檔還沒出現：下一輪再說
    assert entry["session_id"] == A

    copied = [_turn("user", "2026-11-18T00:00:00Z"), _turn("assistant", "2026-11-18T00:05:00Z")]
    fresh = _turn("assistant", "2026-11-18T00:09:00Z")
    newfile = _write(tmp_path, B, copied + [fresh])
    assert named.follow_live(entry, 77, meta, now=_at("2026-11-18T00:09:05Z")) is True
    assert entry["session_id"] == B
    assert newfile.read_bytes()[entry["offset"]:].decode().strip() == fresh   # 抄過去的不重貼，新的照貼


def test_follow_live_ignores_dead_or_reused_pids(tmp_path, monkeypatch):
    monkeypatch.setattr(named.common, "transcript_dir", lambda cwd: tmp_path)
    meta = tmp_path / "meta"
    meta.mkdir()
    _write(tmp_path, B, [_turn("assistant", "2026-11-18T00:09:00Z")])
    (meta / "77.json").write_text(json.dumps({"sessionId": B, "cwd": "/x/APP"}))
    entry = {"name": "app", "session_id": A, "offset": 0, "pid": 77, "cwd": "/x/APP"}
    assert named.follow_live(entry, None, meta) is False          # tmux 不在：pid 是舊的
    assert named.follow_live(entry, 88, meta) is False            # pane 換了一支：pid 77 現在是別人的
    assert named.follow_live({**entry, "pid": None}, 77, meta) is False
    assert entry["session_id"] == A


def test_follow_live_after_clear_relays_from_start(tmp_path, monkeypatch):
    """/clear 開的新檔沒有抄舊對話：整份都比舊檔最後一則新，從頭貼。"""
    monkeypatch.setattr(named.common, "transcript_dir", lambda cwd: tmp_path)
    meta = tmp_path / "meta"
    meta.mkdir()
    _write(tmp_path, A, [_turn("assistant", "2026-11-18T00:05:00Z")])
    _write(tmp_path, B, [json.dumps({"type": "mode"}), _turn("user", "2026-11-18T00:06:00Z")])
    (meta / "77.json").write_text(json.dumps({"sessionId": B, "cwd": "/x/APP"}))
    entry = {"name": "app", "session_id": A, "offset": 99, "pid": 77, "cwd": "/x/APP"}
    assert named.follow_live(entry, 77, meta, now=_at("2026-11-18T00:06:03Z")) is True
    assert entry["offset"] == len(json.dumps({"type": "mode"})) + 1


def test_follow_live_does_not_repost_last_answer_after_late_attachment(tmp_path, monkeypatch):
    """實際的對話紀錄：最後一則回答前常有一行晚 1ms 寫的附件（deferred_tools_record）。抄過去的那份不能再貼一次。"""
    monkeypatch.setattr(named.common, "transcript_dir", lambda cwd: tmp_path)
    meta = tmp_path / "meta"
    meta.mkdir()
    rows = [_turn("user", "2026-11-18T00:00:00.000Z"),
            json.dumps({"type": "attachment", "timestamp": "2026-11-18T00:00:09.001Z"}),
            _turn("assistant", "2026-11-18T00:00:09.000Z")]
    _write(tmp_path, A, rows)
    newfile = _write(tmp_path, B, rows)                           # 轉到背景：整段抄過去
    (meta / "77.json").write_text(json.dumps({"sessionId": B, "cwd": "/x/APP"}))
    entry = {"name": "app", "session_id": A, "offset": 0, "pid": 77, "cwd": "/x/APP"}
    assert named.follow_live(entry, 77, meta, now=_at("2026-11-18T00:00:10Z")) is True
    assert entry["offset"] == newfile.stat().st_size


def test_follow_live_resume_of_other_history_is_not_reposted(tmp_path, monkeypatch):
    """/resume 到另一段（比舊檔還新的）對話，或舊檔根本不在：那段歷史不灌進討論串，只貼換過去之後的。"""
    monkeypatch.setattr(named.common, "transcript_dir", lambda cwd: tmp_path)
    meta = tmp_path / "meta"
    meta.mkdir()
    history = [_turn("user", "2026-11-18T05:00:00Z"), _turn("assistant", "2026-11-18T05:10:00Z")]
    after = _turn("assistant", "2026-11-18T06:00:05Z")
    newfile = _write(tmp_path, B, history + [after])
    import os
    os.utime(newfile, (_at("2026-11-18T05:00:00Z"),) * 2)       # 早就有的對話（macOS 會把建立時間一起往前）
    (meta / "77.json").write_text(json.dumps({"sessionId": B, "cwd": "/x/APP"}))
    entry = {"name": "x", "session_id": A, "offset": 0, "pid": 77, "cwd": "/x/APP"}   # A 沒有對話檔
    assert named.follow_live(entry, 77, meta, now=_at("2026-11-18T06:00:08Z")) is True
    assert newfile.read_bytes()[entry["offset"]:].decode().strip() == after


def test_offset_after_and_session_in_use(tmp_path, monkeypatch):
    p = _write(tmp_path, A, [_turn("user", "2026-11-01T00:00:00Z"), _turn("user", "2026-11-02T00:00:00Z")])
    assert claude_live.offset_after(p, "2026-11-03T00:00:00Z") == p.stat().st_size
    assert claude_live.offset_after(p, "") == 0
    assert claude_live.offset_after(tmp_path / "nope.jsonl", "") == 0
    import os
    monkeypatch.setattr(claude_live, "_is_claude", lambda pid: pid == os.getpid())
    (tmp_path / f"{os.getpid()}.json").write_text(json.dumps({"sessionId": A, "cwd": "/x"}))
    (tmp_path / "999999.json").write_text(json.dumps({"sessionId": B, "cwd": "/x"}))   # 程式已經不在
    assert claude_live.session_in_use(A, tmp_path) is True
    assert claude_live.session_in_use(B, tmp_path) is False
    assert claude_live.session_in_use(C, tmp_path) is False


# --- supervisor：Discord plugin、補送從哪裡算 ------------------------------------------------------

def test_discord_plugin_running_looks_only_under_alex():
    rows = [(10, 1, 0, "claude --continue --channels plugin:discord@claude-plugins-official"),
            (11, 10, 0, "python hub/event_channel.py"),
            (12, 10, 0, "bun run --cwd /Users/me/.claude/plugins/cache/claude-plugins-official/discord/0.0.6 start"),
            (20, 1, 0, "Cursor Helper: mcp-process"),
            (21, 20, 0, "bun run --cwd /Users/me/.claude/plugins/cache/claude-plugins-official/discord/0.0.5 start")]
    assert supervisor.discord_plugin_running(rows, 10) is True
    assert supervisor.discord_plugin_running([r for r in rows if r[0] != 12], 10) is False   # 只有 Cursor 那份不算
    assert supervisor.discord_plugin_running(rows, None) is False


def test_discord_action_waits_counts_and_gives_up():
    now = 10_000.0
    st: dict = {}
    assert supervisor.discord_action(st, False, now, 60, busy=False, bash=False) == "wait"      # claude 剛開
    stale = {"discord_missing": 1}
    assert supervisor.discord_action(stale, False, now, 30, busy=False, bash=False) == "wait"
    assert "discord_missing" not in stale                  # 新的一支 claude：上一支的計數歸零
    assert supervisor.discord_action(st, False, now, 300, busy=False, bash=False) == "wait"     # 第一輪看到
    assert supervisor.discord_action(st, False, now, 360, busy=True, bash=False) == "wait"     # 在忙
    st2 = {"discord_missing": 1}
    assert supervisor.discord_action(st2, False, now, 360, busy=False, bash=True) == "wait"    # 背景 Bash 在跑
    st3 = {"discord_missing": 1}
    assert supervisor.discord_action(st3, False, now, 360, busy=False, bash=False) == "restart"
    st4 = {"discord_missing": 5, "discord_restart_at": now - 100}
    assert supervisor.discord_action(st4, False, now, 360, busy=False, bash=False) == "wait"   # 10 分鐘一次
    st5 = {"discord_missing": 5, "discord_restarts": supervisor.DISCORD_MAX_RESTARTS}
    assert supervisor.discord_action(st5, False, now, 360, busy=False, bash=False) == "give_up"
    st5["discord_gave_up"] = True
    assert supervisor.discord_action(st5, False, now, 360, busy=False, bash=False) == "wait"   # 只通知一次
    assert supervisor.discord_action(st5, True, now, 360, busy=False, bash=False) == "ok"
    assert "discord_restarts" not in st5 and "discord_gave_up" not in st5 and st5["discord_ok_at"] == now


def test_missed_since_extends_back_to_when_plugin_was_last_seen():
    started = 1_000_000.0
    assert supervisor.missed_since({}, started) == started - supervisor.MISSED_BEFORE_S
    assert supervisor.missed_since({"missed_from": started - 14 * 3600}, started) == started - 14 * 3600
    assert supervisor.missed_since({"missed_from": started - 3 * 86400}, started) == started - supervisor.MISSED_MAX_BACK_S
    assert supervisor.missed_since({"missed_from": started - 60}, started) == started - supervisor.MISSED_BEFORE_S
    assert supervisor.missed_since({"missed_from": "x"}, started) == started - supervisor.MISSED_BEFORE_S


def test_missed_messages_honours_since():
    def sf(ts):
        return str(((int(ts * 1000) - 1420070400000) << 22))
    started = 1794900000.0
    owner = "42"
    old = {"id": sf(started - 10 * 3600), "author": {"id": owner}, "content": "在嗎", "timestamp": "t"}
    assert supervisor.missed_messages([old], set(), started, owner, set()) == []
    got = supervisor.missed_messages([old], set(), started, owner, set(), since=started - 14 * 3600)
    assert [m["content"] for m in got] == ["在嗎"]


# --- hubd：Alex 的「輸入中」 ----------------------------------------------------------------------

def test_alex_typing_step_while_busy_then_stops():
    t0 = 1000.0
    pend = {"9": {"at": t0}}
    out, pend = hubd.alex_typing_step(pend, busy=False, now=t0 + 5)
    assert out == [] and "9" in pend                       # 還沒開始：等
    out, pend = hubd.alex_typing_step(pend, busy=True, now=t0 + 10)
    assert out == ["9"]
    out, pend = hubd.alex_typing_step(pend, busy=True, now=t0 + 12)
    assert out == []                                       # 8 秒內不重送
    out, pend = hubd.alex_typing_step(pend, busy=True, now=t0 + 19)
    assert out == ["9"]
    out, pend = hubd.alex_typing_step(pend, busy=False, now=t0 + 25)
    assert out == [] and pend == {}                        # 做完就停


def test_alex_typing_step_gives_up_when_alex_never_starts():
    t0 = 1000.0
    out, pend = hubd.alex_typing_step({"9": {"at": t0}}, busy=False, now=t0 + hubd.ALEX_TYPING_START_S + 1)
    assert out == [] and pend == {}
    out, pend = hubd.alex_typing_step({"9": {"at": t0, "busy_seen": True}}, busy=True,
                                      now=t0 + hubd.ALEX_TYPING_MAX_S + 1)
    assert out == [] and pend == {}                        # 再久也有上限


# --- user_tmux ---------------------------------------------------------------------------------

def test_claude_window_runs_in_login_shell_without_handoff():
    cmd = user_tmux.window_command({"name": "app-gpu", "cwd": "/x/APP",
                                    "claude": {"session_id": A, "args": ["-n", "app-gpu", "--permission-mode", "auto"]}})
    assert cmd[:2] == ["/bin/zsh", "-lc"]
    inner = cmd[2]
    assert f"{claude_live.NO_HANDOFF_ENV}=1" in inner
    assert f"claude --resume {A} -n app-gpu --permission-mode auto" in inner
    assert inner.rstrip().endswith("exec /bin/zsh -l")      # /exit 之後留著 shell，不會被當成不見


def test_claude_window_quotes_args():
    inner = user_tmux.claude_shell(A, ["-n", "a b; rm -rf ~"])[2]
    assert "'a b; rm -rf ~'" in inner


def test_missing_windows():
    defn = {"windows": [{"name": "app-page-ts", "cwd": "/x", "cmd": ["a"]}, {"name": "app-page", "cwd": "/x", "cmd": ["b"]}]}
    assert [w["name"] for w in user_tmux.missing_windows(defn, None)] == ["app-page-ts", "app-page"]
    assert [w["name"] for w in user_tmux.missing_windows(defn, {"app-page-ts"})] == ["app-page"]
    assert user_tmux.missing_windows(defn, {"app-page-ts", "app-page", "zsh"}) == []
    assert user_tmux.window_command(defn["windows"][1]) == ["b"]


# --- 開的時候都有關掉「轉到背景」 ----------------------------------------------------------------

def test_launchers_disable_background_handoff():
    assert "claude_live.NO_HANDOFF_ENV}=1" in (HUB / "hub" / "named.py").read_text(encoding="utf-8")
    assert "claude_live.NO_HANDOFF_ENV}=1" in (HUB / "hub" / "workers.py").read_text(encoding="utf-8")
    script = (HUB / "bin" / "alex-session").read_text(encoding="utf-8")
    assert f"export {claude_live.NO_HANDOFF_ENV}=1" in script
    assert 'getaddrinfo("discord.com"' in script            # 開機先等網路
    assert "supervisor.py\" resume-id" in script


def test_iso_utc_matches_transcript_format_and_max_ts(tmp_path):
    assert claude_live.iso_utc(_at("2026-11-18T10:48:53.687Z")) == "2026-11-18T10:48:53.687Z"
    p = _write(tmp_path, A, [_turn("assistant", "2026-11-18T00:00:09.000Z"),
                             json.dumps({"type": "attachment", "timestamp": "2026-11-18T00:00:09.001Z"})])
    assert claude_live.max_ts(p) == "2026-11-18T00:00:09.001Z"
    assert claude_live.max_ts(tmp_path / "nope.jsonl") == ""


def test_follow_live_clear_noticed_late_still_relays(tmp_path, monkeypatch):
    """/clear 之後 hubd 正好在重開、過了好幾分鐘才發現換 id：新檔是之後才建的，照樣從頭貼。"""
    monkeypatch.setattr(named.common, "transcript_dir", lambda cwd: tmp_path)
    meta = tmp_path / "meta"
    meta.mkdir()
    import time as _t
    old_ts = claude_live.iso_utc(_t.time() - 3600)
    _write(tmp_path, A, [_turn("assistant", old_ts)])
    first = _turn("assistant", claude_live.iso_utc(_t.time() - 600))
    _write(tmp_path, B, [first])
    (meta / "77.json").write_text(json.dumps({"sessionId": B, "cwd": "/x/APP"}))
    entry = {"name": "x", "session_id": A, "offset": 5, "pid": 77, "cwd": "/x/APP"}
    assert named.follow_live(entry, 77, meta) is True
    assert entry["offset"] == 0
