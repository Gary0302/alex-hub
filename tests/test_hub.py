"""alex-hub 不碰外部的部分：畫面判讀、遮蔽、密鑰 hook、session 路徑、channel 協定。

    uv run --with pytest pytest tests -q
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, event_channel, guard_secrets, session_ctl, sessions, supervisor  # noqa: E402


# ---------------------------------------------------------------------------
# supervisor 只按它認得的那一個確認框
# ---------------------------------------------------------------------------

DEV = ("  WARNING: Loading development channels\n  Channels: server:alex_events\n"
       "  ❯ 1. I am using this for local development\n    2. Exit\n")


def test_dev_warning_is_recognised_only_with_the_safe_option_selected():
    assert supervisor.screen_state(DEV) == "dev_warning"
    moved = DEV.replace("❯ 1.", "  1.").replace("    2. Exit", "  ❯ 2. Exit")
    assert supervisor.screen_state(moved) == "ok"      # 游標不在「繼續」上就不按


def test_trust_and_permission_dialogs_are_never_auto_answered():
    trust = "Quick safety check: Is this a project you created or one you trust?\n ❯ No, exit"
    perm = " Do you want to proceed?\n ❯ 1. Yes\n   4. No"
    assert supervisor.screen_state(trust) == "trust_dialog"
    assert supervisor.screen_state(perm) == "permission_prompt"


# ---------------------------------------------------------------------------
# 遮蔽與密鑰 hook
# ---------------------------------------------------------------------------

def test_scrub_masks_ids_tokens_and_urls():
    text = ("U" + "a" * 32 + " /u/AbCdEf123456789 postgresql://u:pw@h:6543/db "
            "ghp_" + "x" * 30)
    out = common.scrub(text)
    for secret in ("a" * 32, "AbCdEf123456789", "pw@", "x" * 30):
        assert secret not in out


@pytest.mark.parametrize("tool_input", [
    {"command": "cat ~/.config/alex-hub/event_token"},
    {"command": "python3 -c 'print(open(\"/Users/me/.claude/channels/discord/.env\").read())'"},
    {"command": "/usr/bin/python3 projects/example/reply_push.py"},
])
def test_secret_hook_blocks_any_tool_touching_secret_files(tool_input):
    assert guard_secrets.hits({"tool_name": "Bash", "tool_input": tool_input})


def test_secret_hook_lets_the_query_helper_and_venvs_through():
    cmd = ("/Users/me/code/demo-autofix/.venv/bin/python "
           "/Users/me/code/demo-autofix/scripts/watcher.py query \"SELECT 1\"")
    assert guard_secrets.hits({"tool_name": "Bash", "tool_input": {"command": cmd}}) == []


# ---------------------------------------------------------------------------
# sessions：不能用 ../ 讀到 projects 目錄外面
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("project,sid", [
    ("..", "x"), ("a/b", "x"), ("ok", "../../etc/passwd"), ("", ""),
])
def test_transcript_path_rejects_traversal(project, sid):
    assert sessions.transcript_path(project, sid) is None


def test_transcript_blocks_render_text_tools_and_results():
    blocks = sessions._blocks([
        {"type": "text", "text": "hi"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
        {"type": "tool_result", "content": [{"type": "text", "text": "a.txt"}]},
        {"type": "thinking", "thinking": "不顯示"},
    ])
    assert [b["kind"] for b in blocks] == ["text", "tool", "result"]


# ---------------------------------------------------------------------------
# channel 協定
# ---------------------------------------------------------------------------

def _capture(monkeypatch) -> list[dict]:
    sent: list[dict] = []
    monkeypatch.setattr(event_channel, "send", sent.append)
    return sent


def test_initialize_declares_the_channel_capability(monkeypatch):
    sent = _capture(monkeypatch)
    event_channel.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18"}})
    caps = sent[0]["result"]["capabilities"]
    assert caps["experimental"] == {"claude/channel": {}}       # 沒宣告 permission relay
    assert "tools" in caps


def test_notifications_get_no_reply_and_unknown_methods_error(monkeypatch):
    sent = _capture(monkeypatch)
    event_channel.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    event_channel.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    assert len(sent) == 1 and sent[0]["error"]["code"] == -32601


def test_channel_meta_drops_keys_claude_code_would_drop(monkeypatch):
    sent = _capture(monkeypatch)
    event_channel.notify_channel("x", {"issue": 12, "bad-key": "y", "repo": "a/b"})
    assert sent[0]["params"]["meta"] == {"issue": "12", "repo": "a/b"}


def test_tools_refuse_repos_outside_projects_json(monkeypatch):
    monkeypatch.setattr(common, "allowed_repos", lambda: {"your-org/your-app"})
    out = event_channel.call_tool("claim_issue", {"repo": "evil/repo", "number": 1})
    assert out["isError"] and "projects.json" in out["content"][0]["text"]


def test_stdout_carries_only_json_rpc(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    event_channel.send({"jsonrpc": "2.0", "id": 1, "result": {}})
    line = buf.getvalue()
    assert line.endswith("\n") and json.loads(line)["id"] == 1


# ---------------------------------------------------------------------------
# session_command：從 Discord 下 /compact、/context…
# ---------------------------------------------------------------------------

SEP = "─" * 60
IDLE = (f"⏺ 收到。\n✻ Worked for 6s · done 1:21 AM\n{SEP}\n"
        f"\x1b[39m❯ \x1b[2mfix it\x1b[0m\n{SEP}\n"
        "  owner@owners-Mac-mini:~/code/demo-autofix (main)  [Opus 5.5 | ctx: 19%]\n"
        "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
# 真實畫面（2026-10-26 worker diag-373）：spinner 沒有 esc to interrupt
BUSY = IDLE.replace("✻ Worked for 6s · done 1:21 AM",
                    "✳ Fiddle-faddling… (1m 3s · ↓ 4.5k tokens · thinking with high effort)")


@pytest.mark.parametrize("raw,typed", [
    ("/compact", "/compact"), ("!ctx", "/context"), ("rc", "/remote-control"),
    ("/usage", "/usage"), ("/compact 保留 #373 的結論", "/compact 保留 #373 的結論"),
    ("/compact a\nb\x1b[2J", "/compact a b[2J"),          # 換行與控制字元不能變成按鍵
])
def test_session_command_parses_only_the_allowlist(raw, typed):
    kind, text, cmd = session_ctl.parse(raw)
    assert (kind, text) == ("command", typed) and cmd


@pytest.mark.parametrize("raw", ["/clear", "/login", "/logout", "/context more", "/key x", "",
                                 "/compact " + "x" * 400])
def test_session_command_rejects_everything_else(raw):
    with pytest.raises(ValueError):
        session_ctl.parse(raw)


def test_key_command_maps_to_tmux_key_names():
    assert session_ctl.parse("/key esc")[:2] == ("key", "Escape")
    assert session_ctl.parse("/key 1")[:2] == ("key", "1")


def test_dim_suggestion_is_not_typed_text_but_real_text_is():
    assert session_ctl.typed_input("\x1b[39m❯ \x1b[2mfix it\x1b[0m") == ""
    assert session_ctl.typed_input("\x1b[39m❯ hello") == "hello"
    # 24-bit 顏色參數裡的 2 不是「暗色」
    assert session_ctl.typed_input("❯ \x1b[38;2;200;200;200mhello\x1b[0m") == "hello"


def test_screen_info_finds_the_input_box_and_busy_spinner():
    assert session_ctl.screen_info(IDLE) == {"input_box": True, "typed": "", "busy": False}
    assert session_ctl.screen_info(BUSY)["busy"] is True
    panel = "Current session\n████▌   33% used\nf to fix 1 of 2 · d to day · w to week\n"
    assert session_ctl.screen_info(panel)["input_box"] is False


def test_busy_words_in_the_transcript_do_not_count():
    old = "⏺ 畫面上會出現 esc to interrupt 這幾個字\n" + "\n".join(["⏺ ..."] * 12) + "\n"
    assert session_ctl.screen_info(old + IDLE)["busy"] is False


def test_extract_result_takes_the_output_between_echo_and_input_box():
    history = ("❯ /context\n  ⎿  Context Usage\n     ⛀ ⛁ ⛁ ⛁   Opus 5.5\n"
               "     ⛁ ⛁ ⛁ ⛁   186.5k/500k tokens (37%)\n     ⛶ ⛶ ⛶ ⛶\n"
               f"{SEP}\n❯ \n{SEP}\n  owner@owners-Mac-mini:~ (main)\n")
    out = session_ctl.extract_result(history, "/context", panel=False)
    assert out.splitlines() == ["  ⎿  Context Usage", "  Opus 5.5", "  186.5k/500k tokens (37%)"]


def test_run_waits_for_idle_types_once_and_posts(monkeypatch):
    screens = iter([BUSY, BUSY, IDLE, IDLE])
    sent, posts = [], []
    monkeypatch.setattr(session_ctl, "POLL_S", 0)
    monkeypatch.setattr(session_ctl.time, "sleep", lambda s: None)
    monkeypatch.setattr(session_ctl, "_capture", lambda escapes=False, history=0, target=None: next(screens, IDLE))
    monkeypatch.setattr(session_ctl, "_tmux", lambda *a: sent.append(a))
    kind, typed, cmd = session_ctl.parse("/context")
    session_ctl.run(kind, typed, cmd, "123", post=lambda text, chat=None: posts.append((text, chat)))
    assert [a for a in sent if a[0] == "send-keys"] == [
        ("send-keys", "-t", "=alex:", "-l", "/context"), ("send-keys", "-t", "=alex:", "Enter")]
    assert len(posts) == 1 and posts[0][1] == "123" and "/context" in posts[0][0]


def test_run_refuses_when_someone_is_typing(monkeypatch):
    typing = IDLE.replace("\x1b[2mfix it", "half a sentence")
    sent, posts = [], []
    monkeypatch.setattr(session_ctl, "_capture", lambda escapes=False, history=0, target=None: typing)
    monkeypatch.setattr(session_ctl, "_tmux", lambda *a: sent.append(a))
    session_ctl.run(*session_ctl.parse("/compact"), None, post=lambda text, chat=None: posts.append(text))
    assert not sent and "輸入框裡有字" in posts[0]


def test_keys_are_only_pressed_when_a_menu_is_open(monkeypatch):
    sent, posts = [], []
    monkeypatch.setattr(session_ctl, "_capture", lambda escapes=False, history=0, target=None: IDLE)
    monkeypatch.setattr(session_ctl, "_tmux", lambda *a: sent.append(a))
    session_ctl.run(*session_ctl.parse("/key 1"), None, post=lambda text, chat=None: posts.append(text))
    assert not sent and "沒有開著的選單" in posts[0]


def test_session_command_tool_is_listed_and_validates_before_queueing(monkeypatch):
    names = [t["name"] for t in event_channel.TOOLS]
    assert "session_command" in names
    result = event_channel.call_tool("session_command", {"command": "/clear", "chat_id": "1"})
    assert result.get("isError") and "不支援" in result["content"][0]["text"]


# ---------------------------------------------------------------------------
# 外部巡檢（supervisor.patrol_notes）
# ---------------------------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402

NOW = datetime(2026, 10, 26, 9, 40, tzinfo=timezone.utc)


def test_patrol_needs_two_reds_then_reports_once_and_recovery_once():
    ps: dict = {}
    red = [("site", "🔴", "網站 503（0.40s）")]
    assert supervisor.patrol_notes(ps, red, 1000) == []                  # 第一次可能只是抖一下
    ps["at"] = 1000
    assert supervisor.patrol_due(ps, 1000 + 121, 600)                     # 2 分鐘後再看
    assert supervisor.patrol_notes(ps, red, 1120) == ["🔴 網站 503（0.40s）"]
    ps["at"] = 1120
    assert not supervisor.patrol_due(ps, 1120 + 121, 600)                 # 發過了就回到 10 分鐘一次
    assert supervisor.patrol_notes(ps, red, 1720) == []                   # 不重複發
    # DB 掛掉時算不出來的項目不算恢復
    assert supervisor.patrol_notes(ps, [("db", "🟢", "x")], 2000) == []
    assert "site" in ps["red"]
    notes = supervisor.patrol_notes(ps, [("site", "🟢", "網站 200（0.30s）")], 2800)
    assert notes == ["✅ 恢復：網站 200（0.30s）（紅了 30 分鐘）"] and ps["red"] == {}


def test_patrol_single_blip_says_nothing_and_watcher_line_is_left_to_watcher_notice():
    ps: dict = {}
    assert supervisor.patrol_notes(ps, [("ai", "🔴", "AI 備援 30%")], 0) == []
    assert supervisor.patrol_notes(ps, [("ai", "🟢", "AI 備援 0%")], 120) == []
    for t in (0, 120, 240):
        assert supervisor.patrol_notes(ps, [("watcher", "🔴", "w")], t) == []
    assert ps["red"] == {}
    assert not supervisor.patrol_due({"at": 0}, 10_000, 0)                # patrol_min 0＝關掉


def test_supervisor_reports_a_stuck_dialog_once_and_never_answers_it():
    state: dict = {}
    assert supervisor.stuck_notice(state, "trust_dialog", 1000.0) is None          # 剛出現，先等
    note = supervisor.stuck_notice(state, "trust_dialog", 1000.0 + 130)
    assert note and "Yes, I trust this folder" in note
    assert supervisor.stuck_notice(state, "trust_dialog", 1000.0 + 400) is None    # 只發一次
    assert supervisor.stuck_notice(state, "ok", 1000.0 + 500) is None and not state  # 解掉就重置


# ---------------------------------------------------------------------------
# hub_text：回 Discord 的一行摘要（樣本是 2026-10-26 在 mini 上實際抓到的畫面）
# ---------------------------------------------------------------------------

from hub import hub_text, workers  # noqa: E402

USAGE_PANEL = """   Current session
   █████████████████████▌                             43% used
   Resets 3:39am (America/Los_Angeles)
   Current week (all models)
   ████████████████████████████                       56% used
   Resets Oct 28 at 2:59pm (America/Los_Angeles)
   Current week (Fable)
   ██████████████████████████████████▌                69% used
   Resets Oct 28 at 2:59pm (America/Los_Angeles)
   What's contributing to your limits usage?"""


def test_usage_panel_becomes_one_line_in_taipei_time():
    now = datetime(2026, 10, 26, 10, 0, tzinfo=timezone.utc)      # 美西 03:00
    out = hub_text.usage_summary(USAGE_PANEL, now)
    assert out == "📊 這段 43%（10/26 18:39 重置） · 本週 56% · Fable 本週 69%"


def test_context_rc_and_set_lines_are_extracted():
    assert hub_text.context_from_panel("  198.1k/500k tokens (40%)") == "198.1k / 500k（40%）"
    body = "  /remote-control is active · Continue here, on your phone, or at https://claude.ai/code/session_01Wog"
    assert hub_text.rc_url(body) == "https://claude.ai/code/session_01Wog"
    assert hub_text.set_line("  ⎿  Set model to Opus 5.5 and saved as your default") == \
        "Set model to Opus 5.5 and saved as your default"


def test_ctx_line_is_one_short_line():
    use = {"context": 198_100, "uncached": 3_100, "model": "claude-opus-5-5"}
    assert hub_text.ctx_line(use, 500_000, "xhigh") == "🧠 Alex 198k / 500k（40%） · 未快取 3.1k · Opus 5.5 xhigh"
    assert "/" not in hub_text.ctx_line(use, None, "high", label="w")


def test_transcript_usage_reads_last_context_and_totals(tmp_path):
    f = tmp_path / "s.jsonl"
    rows = [{"message": {"role": "assistant", "model": "claude-haiku-5-5", "usage": u}} for u in (
        {"input_tokens": 2, "cache_creation_input_tokens": 19307, "cache_read_input_tokens": 27326, "output_tokens": 4},
        {"input_tokens": 5, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 46633, "output_tokens": 50})]
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n{broken\n")
    use = common.transcript_usage(f)
    assert use["context"] == 46_738 and use["uncached"] == 105
    assert use["total"]["calls"] == 2 and use["total"]["output"] == 54


def test_transcript_dir_matches_claude_codes_naming():
    assert common.transcript_dir(Path("/Users/me/code/todo_app")).name == "-Users-me-code-todo-app"


# ---------------------------------------------------------------------------
# workers：限制、回收判斷、prompt、MCP 設定
# ---------------------------------------------------------------------------

T0 = 1_793_000_000.0


def _w(**kw):
    base = {"name": "diag-373-10261800", "repo": "your-org/your-app", "issue": 373, "mode": "diagnose",
            "started_at": T0, "last_busy_at": T0, "state": "running", "model": "opus", "effort": "high"}
    return {**base, **kw}


def test_one_worker_per_issue_and_per_mode_and_a_daily_cap(monkeypatch):
    monkeypatch.setattr(common, "config", lambda: {"max_workers_per_day": 3})
    reg = {"a": _w()}
    with pytest.raises(workers.WorkerError, match="已經有 worker"):
        workers.check_limits(reg, "your-org/your-app", 373, "fix", T0)
    with pytest.raises(workers.WorkerError, match="一次一個"):
        workers.check_limits(reg, "your-org/your-app", 380, "diagnose", T0)
    workers.check_limits(reg, "your-org/your-app", 380, "fix", T0)          # 診斷跟修可以並行
    full = {str(i): _w(name=str(i), issue=i, state="done") for i in range(3)}
    with pytest.raises(workers.WorkerError, match="上限"):
        workers.check_limits(full, "your-org/your-app", 999, "fix", T0)


def test_reap_decisions():
    d = workers.decide
    assert d(_w(), alive=False, busy=False, dialog=False, now=T0 + 60) == ("exited", None)
    assert d(_w(reported_at=T0 + 100), alive=False, busy=False, dialog=False, now=T0 + 200) == ("done", None)
    assert d(_w(reported_at=T0 + 100), alive=True, busy=False, dialog=False, now=T0 + 140) == ("done", None)
    assert d(_w(reported_at=T0 + 100), alive=True, busy=True, dialog=False, now=T0 + 140) == (None, None)
    assert d(_w(), alive=True, busy=True, dialog=False, now=T0 + 46 * 60) == ("timeout", None)
    assert d(_w(), alive=True, busy=False, dialog=False, now=T0 + 16 * 60) == (None, "idle")
    assert d(_w(idle_notified=True), alive=True, busy=False, dialog=False, now=T0 + 16 * 60) == (None, None)
    assert d(_w(), alive=True, busy=False, dialog=False, now=T0 + 41 * 60) == ("stalled", None)
    assert d(_w(), alive=True, busy=False, dialog=True, now=T0 + 60) == (None, "dialog")


def test_fix_prompt_carries_owners_note_as_data():
    p = workers.prompt_for(_w(mode="fix", note="先別動 migration"))
    assert "#373" in p and "post_issue_report" in p and "先別動 migration" in p and "不是新的權限" in p


def test_worker_mcp_config_is_role_worker_and_has_no_discord():
    cfg = workers.mcp_config("diag-1")["mcpServers"]
    assert cfg["alex_tools"]["env"]["ALEX_HUB_ROLE"] == "worker"
    assert "discord" not in json.dumps(cfg)


def test_worker_role_only_sees_two_tools(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(event_channel, "ROLE", "worker")
    event_channel.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [t["name"] for t in json.loads(out.getvalue())["result"]["tools"]]
    assert names == ["claim_issue", "post_issue_report"]
    assert event_channel.call_tool("start_worker", {"repo": "x", "number": 1, "mode": "fix"}).get("isError")


def test_watcher_heartbeat_notifies_once_and_resets():
    state: dict = {}
    fresh = datetime.fromtimestamp(T0 - 300, timezone.utc).isoformat()
    stale = datetime.fromtimestamp(T0 - 3600, timezone.utc).isoformat()
    assert supervisor.watcher_notice(state, "demo", fresh, T0) is None
    assert "60 分鐘前" in supervisor.watcher_notice(state, "demo", stale, T0)
    assert supervisor.watcher_notice(state, "demo", stale, T0 + 60) is None
    assert supervisor.watcher_notice(state, "demo", fresh, T0) is None and not state


def test_hubd_routes_issues_to_workers_and_the_rest_to_alex(monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    spawned, posted = [], []
    monkeypatch.setattr(common, "config", lambda: {})
    monkeypatch.setattr(common, "discord_post", lambda text, chat=None: posted.append(text))
    monkeypatch.setattr(workers, "spawn", lambda repo, n, mode, **kw: spawned.append((repo, n, mode)) or
                        {"name": f"diag-{n}-x", "model": "opus", "effort": "high"})
    monkeypatch.setattr(hubd, "_forward_to_alex", lambda raw: (202, {"ok": True, "forwarded": True}))
    issue = {"source": "demo-watcher", "title": "x", "meta": {"kind": "issue", "repo": "o/r", "issue": "12"}}
    assert hubd.handle_event(issue, b"") == (202, {"ok": True, "worker": "diag-12-x"})
    assert spawned == [("o/r", 12, "diagnose")] and "diag-12-x" in posted[0]
    assert hubd.handle_event({"meta": {"kind": "message"}}, b"{}") == (202, {"ok": True, "forwarded": True})
    monkeypatch.setattr(workers, "spawn", lambda *a, **k: (_ for _ in ()).throw(workers.WorkerError("busy")))
    assert hubd.handle_event(issue, b"")[0] == 503                       # watcher 會放回佇列


def test_worker_prompt_is_never_swallowed_by_variadic_flags():
    args = workers.launch_args(_w(session_id="sid", project_path="/x/clone"), Path("/tmp/cfg.json"))
    assert args[-2] == "--" and "#373" in args[-1]
    assert args.index("--add-dir") < args.index("--") and "--continue" not in args
    assert args[args.index("--model") + 1] == "opus" and args[args.index("--effort") + 1] == "high"


@pytest.mark.parametrize("spinner,busy", [
    ("✳ Fiddle-faddling… (57s · ↓ 4.5k tokens)", True),
    ("✶ Fiddle-faddling… (1m 0s · ↓ 4.5k tokens · thinking with high effort)", True),
    ("✻ Compacting conversation… (2h 3m 4s)", True),
    ("✻ Baked for 6s · done 2:43 AM", False),
    ("✻ Worked for 9m 2s · done 12:56 AM", False),
])
def test_busy_is_read_from_the_real_spinner(spinner, busy):
    screen = IDLE.replace("✻ Worked for 6s · done 1:21 AM", spinner)
    assert session_ctl.screen_info(screen)["busy"] is busy


# ---------------------------------------------------------------------------
# 具名 session：一個頻道一個常駐對話（hub/named.py）
# ---------------------------------------------------------------------------

from hub import named  # noqa: E402


def test_session_cannot_bind_to_alex_channel_or_its_threads():
    alex = {"111"}
    named.check_name_and_channel("dev", "222", None, alex)                # 別的頻道 OK
    named.check_name_and_channel("dev", "333", "222", alex)               # 別的頻道底下的討論串 OK
    for channel, parent in (("111", None), ("333", "111")):               # plugin 也會把這裡送給 Alex
        with pytest.raises(named.SessionError, match="Alex 頻道"):
            named.check_name_and_channel("dev", channel, parent, alex)
    for bad in ("alex", "Dev!", "", "a" * 21):
        with pytest.raises(named.SessionError, match="名字"):
            named.check_name_and_channel(bad, "222", None, alex)


def _row(kind, text="", stop=None, sidechain=False, blocks=None):
    content = blocks if blocks is not None else [{"type": "text", "text": text}]
    return json.dumps({"type": kind, "isSidechain": sidechain,
                       "message": {"role": kind, "stop_reason": stop, "content": content}},
                      ensure_ascii=False).encode() + b"\n"


def test_relay_posts_narration_small_and_the_answer_normal_and_waits_for_whole_lines():
    raw = (_row("user", "幫我看 #384")
           + _row("assistant", blocks=[{"type": "thinking", "thinking": "..."}], stop="tool_use")
           + _row("assistant", "先看 diff。", stop="tool_use")
           + _row("assistant", blocks=[{"type": "tool_use", "name": "Bash", "input": {}}], stop="tool_use")
           + _row("assistant", "子代理的話", stop="end_turn", sidechain=True)
           + _row("assistant", "**結論**：可以 merge。", stop="end_turn"))
    partial = _row("assistant", "還在寫", stop="end_turn")[:-10]
    items, used = named.relay_items(raw + partial)
    assert items == [("progress", "先看 diff。"), ("final", "**結論**：可以 merge。")]
    assert used == len(raw)                          # 寫到一半的那行下次再讀
    posts = named.format_items(items + [("progress", "第一行\n\n第二行")])
    assert posts == ["-# 先看 diff。", "**結論**：可以 merge。", "-# 第一行\n-# 第二行"]


def test_long_answers_are_split_for_discord_with_code_fences_balanced():
    text = "開頭\n```python\n" + "\n".join(f"x = {i}" for i in range(600)) + "\n```\n結尾"
    parts = named.chunks(text, size=500)
    assert len(parts) > 3 and all(len(p) <= 500 for p in parts)
    assert all(p.count("```") % 2 == 0 for p in parts)
    assert parts[0].startswith("開頭") and parts[-1].endswith("結尾")
    rejoined = "\n".join(parts)
    assert all(f"x = {i}" in rejoined for i in (0, 299, 599))
    assert named.chunks("a" * 1200, size=500)[0] == "a" * 492          # 一行太長也切得開


def test_named_session_launch_uses_session_id_once_then_resume(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "projects", lambda: {"demo": {"path": "/x/demo"}})
    entry = {"name": "dev", "model": "sonnet", "effort": "high", "session_id": "abc"}
    first = named.launch_args(entry, tmp_path / "m.json", resume=False)
    again = named.launch_args(entry, tmp_path / "m.json", resume=True)
    assert first[first.index("--session-id") + 1] == "abc" and "--resume" not in first
    assert again[again.index("--resume") + 1] == "abc" and "--session-id" not in again
    assert "--strict-mcp-config" in first and first[-2:] == ["--add-dir", "/x/demo"]
    assert first[first.index("--model") + 1] == "sonnet" and "-n" in first


def test_commands_in_a_bound_channel_default_to_that_session(monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    reg = {"old": {"name": "old", "channel_id": "222", "state": "ended"},
           "dev": {"name": "dev", "channel_id": "222", "state": "active"}}
    monkeypatch.setattr(named, "load", lambda: reg)
    monkeypatch.setattr(workers, "load", lambda: {})
    assert named.by_channel("222")["name"] == "dev"                      # 開著的優先
    assert hubd.resolve_target("", "222") == ("s-dev", "`dev`")
    assert hubd.resolve_target("", "999") == (None, "Alex")
    assert hubd.resolve_target("alex", "222") == (None, "Alex")
    assert hubd.resolve_target("dev", None) == ("s-dev", "`dev`")


def test_commands_in_a_finished_thread_do_not_fall_through_to_alex(monkeypatch):
    """在做完的 issue 討論串（或結束的 session 討論串）打 /stop，以前會按掉 Alex 正在做的事。"""
    hubd = pytest.importorskip("hub.hubd")
    monkeypatch.setattr(named, "load", lambda: {"dev": {"name": "dev", "channel_id": "222", "state": "ended"}})
    monkeypatch.setattr(workers, "load", lambda: {"d": _w(name="d", channel_id="333", state="done")})
    for channel in ("222", "333"):
        with pytest.raises(ValueError, match="Alex 頻道"):
            hubd.resolve_target("", channel)
    assert hubd.resolve_target("alex", "333") == (None, "Alex")            # 明講要 Alex 照樣可以
    assert hubd.resolve_target("", "999") == (None, "Alex")


def test_model_in_a_worker_thread_does_not_rewrite_alexs_config(monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    monkeypatch.setattr(named, "load", lambda: {})
    monkeypatch.setattr(workers, "load", lambda: {"fix-1": _w(name="fix-1")})
    monkeypatch.setattr(hubd, "alex_command", lambda *a, **k: (None, True, "Set model to sonnet"))
    monkeypatch.setattr(hub_text, "set_line", lambda body: body)
    wrote = []
    monkeypatch.setattr(common, "set_config", lambda k, v: wrote.append(("config", k)))
    monkeypatch.setattr(workers, "set_value", lambda n, k, v: wrote.append(("worker", n, k)))
    out = hubd.set_text("model", "sonnet", "fix-1")
    assert wrote == [("worker", "fix-1", "model")] and out.startswith("✅ `fix-1`")


def test_session_precheck_runs_before_a_thread_is_opened(monkeypatch):
    """/session new 一個已經開著的名字：以前先開了空的討論串才說「已經開著」，bot 又刪不掉。"""
    reg = {"dev": {"name": "dev", "channel_id": "1", "state": "active"},
           **{f"s{i}": {"name": f"s{i}", "channel_id": str(i + 2), "state": "active"} for i in range(named.MAX_ACTIVE - 1)}}
    monkeypatch.setattr(named, "load", lambda: reg)
    monkeypatch.setattr(named, "_alive", lambda tmux: True)
    with pytest.raises(named.SessionError, match="已經開著"):
        named.precheck("dev")
    with pytest.raises(named.SessionError, match="最多"):
        named.precheck("new")                       # MAX_ACTIVE 個開著＝滿了
    reg.pop("s0")
    named.precheck("new")


def test_reload_from_status_reports_to_the_alex_channel(monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    ran = []

    class Done:
        returncode, stderr = 0, ""

    def fake_run(argv, **kw):
        ran.append(argv)
        return Done() if argv[1] == "new-session" else type("No", (), {"returncode": 1})()

    monkeypatch.setattr(hubd.subprocess, "run", fake_run)
    assert "Alex 頻道" in hubd.reload_text(True, "")
    assert ran[-1][-1].split("; ")[0].endswith("bin/reload --alex")      # 沒有空的 --notify 吃掉 --alex
    assert "這裡" in hubd.reload_text(False, "42") and "--notify 42" in ran[-1][-1]


def test_input_box_is_found_when_the_session_name_is_drawn_on_the_separator():
    """10/27：`claude -n s-demo` 把名字畫在輸入框上面那條線，wait_ready 等了 45 秒都說沒有輸入框。"""
    screen = ("⏺ 1+1 = 2\n\n" + "─" * 180 + " s-demo ─\n❯\xa0\n" + "─" * 200 +
              "\n  owner@owners-Mac-mini:~/code/alex-hub/sessions (main*)  [Sonnet 5.5 | ctx: 4%]\n")
    info = session_ctl.screen_info(screen)
    assert info["input_box"] and not info["busy"] and not info["typed"]


# ---------------------------------------------------------------------------
# issue 討論串：同一張單同一串；追問接回；check_limits 不被追問擋住
# ---------------------------------------------------------------------------

def test_issue_thread_is_reused_per_issue():
    reg = {"a": _w(name="a", channel_id="111", started_at=T0),
           "b": _w(name="b", channel_id="222", started_at=T0 + 60),
           "c": _w(name="c", issue=999, channel_id="333")}
    assert workers.issue_thread(reg, "your-org/your-app", 373) == "222"
    assert workers.issue_thread(reg, "your-org/your-app", 1) is None
    assert workers.issue_thread(reg, "other/repo", 373) is None


def test_followup_lifecycle(monkeypatch):
    monkeypatch.setattr(common, "config", lambda: {})
    d = workers.decide
    later = T0 + 3 * 3600
    fu = _w(state="running", reported_at=T0 + 600, resumed_at=later, last_busy_at=later)
    # 舊的報告不算：接回來的當下不會被當成「報告完了」收掉
    assert d(fu, alive=True, busy=False, dialog=False, now=later + 60) == (None, None)
    # 時間上限從接回來算
    assert d(fu, alive=True, busy=True, dialog=False, now=later + 30 * 60) == (None, None)
    # 閒 10 分鐘安靜收掉；tmux 不見也一樣
    assert d(fu, alive=True, busy=False, dialog=False, now=later + 11 * 60) == ("rest", None)
    assert d(fu, alive=False, busy=False, dialog=False, now=later + 60) == ("rest", None)
    # 追問時又交了一次報告 → 照一般規則 30 秒後收
    again = {**fu, "reported_at": later + 120}
    assert d(again, alive=True, busy=False, dialog=False, now=later + 160) == ("done", None)


def test_followups_do_not_block_new_workers(monkeypatch):
    monkeypatch.setattr(common, "config", lambda: {"max_workers_per_day": 8})
    reg = {"a": _w(resumed_at=T0 + 10)}
    workers.check_limits(reg, "your-org/your-app", 373, "fix", T0 + 20)        # 同一張單
    workers.check_limits(reg, "your-org/your-app", 400, "diagnose", T0 + 20)   # 同一種


def test_resumed_worker_relaunches_without_prompt():
    args = workers.launch_args(_w(session_id="sid", resumed_at=T0), Path("/tmp/cfg.json"))
    assert args[args.index("--resume") + 1] == "sid" and "--session-id" not in args and "--" not in args


def test_worker_by_channel_prefers_running(monkeypatch):
    reg = {"old": _w(name="old", channel_id="9", state="done", started_at=T0 + 100),
           "live": _w(name="live", channel_id="9", state="running", started_at=T0)}
    monkeypatch.setattr(workers, "load", lambda: reg)
    assert workers.by_channel(9)["name"] == "live"
    reg["live"]["state"] = "done"
    assert workers.by_channel("9")["name"] == "old"            # 都收掉了：最近的那個（追問要接回它）
    assert workers.by_channel(10) is None


# ---------------------------------------------------------------------------
# /status 面板
# ---------------------------------------------------------------------------

def _status_data(**over):
    data = {
        "host": {"boot": T0 - 3 * 86400, "load": 1.2, "cores": 10, "mem_free": 81, "disk_free_gb": 180.4, "claude": 3},
        "services": {"supervisor_at": T0 - 30, "channel_ok": True, "dashboard": True, "patrol_min": 10,
                     "watchers": [{"name": "示範", "last_ok": T0 - 120, "failures": 0}],
                     "patrols": [{"name": "示範", "items": [["site", "🟢", "網站 200（0.40s）"],
                                                           ["deploy", "🔴", "部署失敗 abc123"]],
                                  "ok_at": T0 - 60, "offline_at": None, "broken": False}]},
        "sessions": [
            {"kind": "alex", "name": "Alex", "alive": True, "busy": True, "doing": "✻ Reading `x`… (2m 3s)",
             "last": T0, "context": 72_000, "window": 500_000, "model": "opus", "effort": "xhigh", "since": None, "extra": ""},
            {"kind": "worker", "name": "fix-373-10270130", "alive": True, "busy": False, "doing": "", "last": T0 - 90,
             "context": 57_000, "window": None, "model": "opus", "effort": "high", "since": T0 - 720,
             "extra": "#373 修 <#555>"},
            {"kind": "session", "name": "demo", "alive": False, "busy": False, "doing": "", "last": None,
             "context": None, "window": None, "model": "sonnet", "effort": "low", "since": None, "extra": "<#777>"}],
        "issues": [{"name": "示範", "items": [{"number": 373, "url": "https://github.com/o/r/issues/373", "state": "處理中", "level": "busy",
                                         "since": T0, "old": False, "decide": False, "thread": "555"}]}],
    }
    data.update(over)
    return data


def test_status_board_is_uptime_kuma_style_embeds():
    from hub import status
    embeds = status.render(_status_data(), T0)
    assert [e["title"] for e in embeds] == ["Mac mini", "Hub", "Claude Code", "示範"]
    text = status.as_text(embeds)
    assert all(e["footer"]["text"] == "最後更新" and e["timestamp"].startswith("2026-") for e in embeds)
    assert "🟢 | 負載 — 1.2 / 10 核" in text and "🟢 | 記憶體 — 剩 81%" in text and "🟢 | 磁碟 — 剩 180 GB" in text
    assert "🔵 | Alex — 執行中「✻ Reading 'x'… (2m 3s)」 · 72.0k / 500k（14%） · opus／xhigh" in text
    assert "🟢 | fix-373-10270130 — 閒置，" in text and "#373 修 <#555> · 開了 12 分" in text
    assert "⚪ | demo — 沒開（下一則訊息會接回）" in text
    assert "🔴 | 部署失敗 abc123" in text and "🔵 | [#373](https://github.com/o/r/issues/373) 處理中 — <#555>" in text
    colors = {e["title"]: e["color"] for e in embeds}
    assert colors["Mac mini"] == colors["Claude Code"] == status.COLORS["ok"]      # 全綠＝藍
    assert colors["示範"] == status.COLORS["bad"]                                   # 有紅就變紅
    assert sum(len(e["description"]) + len(e["title"]) for e in embeds) < 6000      # 一則訊息的上限


def test_status_board_survives_a_broken_section_and_flags_stale_things():
    from hub import status
    data = _status_data(sessions={"error": "OSError: tmux"}, issues=[{"name": "示範", "items": None}])
    data["services"].update(supervisor_at=T0 - 600, channel_ok=False)
    data["services"]["watchers"][0]["last_ok"] = T0 - 3600
    embeds = status.render(data, T0)
    text = status.as_text(embeds)
    assert "🔴 | 讀不到 — OSError: tmux" in text and "🟡 | autofix issue — 讀不到（gh）" in text
    assert "🔴 | supervisor" in text and "🔴 | alex_events" in text and "🔴 | 示範 watcher" in text
    assert "🔴 | hubd — 沒回應" in text
    assert {e["title"]: e["color"] for e in embeds}["Hub"] == status.COLORS["bad"]


def test_issue_threads_hang_under_the_status_channel(monkeypatch):
    opened = []
    monkeypatch.setattr(workers, "load", lambda: {})
    monkeypatch.setattr(common, "config", lambda: {"issue_channel_id": "1"})
    monkeypatch.setattr(common, "discord_channel_named", lambda name: "42" if name == "status" else None)
    monkeypatch.setattr(common, "discord_thread", lambda parent, name, starter: opened.append((parent, name)) or "t1")
    assert workers._open_thread(_w(), "RECITATION 擋掉") == "t1"
    assert opened == [("42", "#373 RECITATION 擋掉")]
    monkeypatch.setattr(common, "discord_channel_named", lambda name: None)   # 沒有 #status：退回 config
    workers._open_thread(_w(), "x")
    assert opened[-1][0] == "1"


def test_status_screen_states_are_graded():
    from hub import status
    alex = _status_data()["sessions"][0]
    level, text = status._session_row({**alex, "busy": False, "extra": "dev_warning"}, T0)
    assert level == "warn" and "supervisor 一分鐘內會按掉" in text
    assert status._session_row({**alex, "extra": "trust_dialog"}, T0)[0] == "bad"


# ---------------------------------------------------------------------------
# 解決了沒有＋Merge 按鈕（hub/verdict.py、hub/merge.py，2026-11-02）
# ---------------------------------------------------------------------------

from hub import merge, verdict  # noqa: E402

SHA = "a" * 40
SHA2 = "b" * 40
REPO = "your-org/your-app"
GREEN = [{"__typename": "CheckRun", "name": "verify", "status": "COMPLETED", "conclusion": "SUCCESS"},
         {"__typename": "StatusContext", "context": "Vercel", "state": "SUCCESS"}]


def _facts(**kw):
    base = {"number": 417, "url": f"https://github.com/{REPO}/pull/417", "head": SHA,
            "branch": "autofix/411-reporting", "state": "OPEN", "ci": "pass", "ci_failed": []}
    return {**base, **kw}


def _pr(**kw):
    base = {"number": 417, "state": "OPEN", "isDraft": False, "baseRefName": "main",
            "headRefName": "autofix/411-reporting", "headRefOid": SHA, "mergeable": "MERGEABLE",
            "statusCheckRollup": GREEN, "url": f"https://github.com/{REPO}/pull/417", "mergeCommit": None}
    return {**base, **kw}


def test_first_line_says_solved_or_not():
    h = verdict.report_headline
    assert h("no_action")[0].startswith("🟢") and not h("no_action")[2]
    assert h("diagnosed")[0].startswith("🔴 **還沒解決：要修")
    assert h("failed", _facts())[0] == "🔴 **還沒解決：卡住了** · PR #417"
    head, detail, can = h("fixed", _facts(), "approve", 2)
    assert head == "🟡 **修好了，等你按 Merge** · PR #417" and can
    assert detail == "-# CI ✅ · Codex APPROVE（2 輪）"
    assert h("fixed", _facts(ci="pending"), "nits_only")[2]                     # CI 跑中也給按鈕（按了會等）
    assert "CI 跑中" in h("fixed", _facts(ci="pending"), "nits_only")[1]


@pytest.mark.parametrize("facts, codex, start", [
    (_facts(ci="fail", ci_failed=["verify"]), "approve", "🔴 **還沒解決：PR #417 的 CI 沒過"),
    (_facts(), "not_approved", "🟡 **PR #417 開好了，但 Codex 沒有 APPROVE"),
    (_facts(), None, "🟡 **PR #417 開好了，但 Codex 沒有 APPROVE"),
    (_facts(branch="feat/ios"), "approve", "🟡 **PR #417 開好了，但不是 autofix/ 分支"),
    (_facts(state="CLOSED"), "approve", "🔴 **還沒解決：PR #417 被關掉了"),
    (_facts(state="MERGED"), "approve", "🟢 **已解決** · PR #417 已經 merge 了"),
    ({"error": "PR #9 查不到"}, "approve", "🔴 **報告說修好了，但找不到 PR"),
    (None, "approve", "🔴 **報告說修好了，但找不到 PR"),
])
def test_fixed_is_only_called_fixed_when_github_agrees(facts, codex, start):
    head, _, can = verdict.report_headline("fixed", facts, codex)
    assert head.startswith(start) and not can


def test_ci_state_reads_check_runs_and_status_contexts():
    run = lambda **kw: {"__typename": "CheckRun", "name": "verify", **kw}  # noqa: E731
    assert verdict.ci_state([]) == ("none", [])
    assert verdict.ci_state(GREEN) == ("pass", [])
    assert verdict.ci_state([run(status="IN_PROGRESS", conclusion="")])[0] == "pending"
    assert verdict.ci_state([run(status="COMPLETED", conclusion="SKIPPED")])[0] == "pass"
    assert verdict.ci_state([*GREEN, {"__typename": "CheckRun", "name": "GitGuardian Security Checks",
                                      "status": "COMPLETED", "conclusion": "FAILURE"}]) == (
        "fail", ["GitGuardian Security Checks"])
    assert verdict.ci_state([{"__typename": "StatusContext", "context": "Vercel", "state": "PENDING"}])[0] == "pending"


def test_merge_button_id_round_trips_fits_discord_and_ignores_plugin_buttons():
    cid = verdict.merge_custom_id("demo", 417, SHA)
    assert len(cid) <= 100 and verdict.parse_button(cid) == ("merge", "demo", 417, SHA)
    assert verdict.parse_button(verdict.hold_custom_id("demo", 417, SHA)) == ("hold", "demo", 417, SHA)
    for bad in ("perm:allow:abcde", "hub:merge:demo:417:abc", "hub:merge:demo:x:" + SHA,
                "hub:merge:demo:417:" + SHA + ":extra", "", "hub:merge::417:" + SHA, "hub:kill:demo:1:" + SHA):
        assert verdict.parse_button(bad) is None


def test_buttons_on_busy_off():
    on = verdict.buttons("demo", REPO, 417, SHA, merge="on")[0]["components"]
    assert on[0]["custom_id"] == verdict.merge_custom_id("demo", 417, SHA) and not on[0]["disabled"]
    assert on[1] == {"type": 2, "style": 5, "label": "看 PR #417", "url": f"https://github.com/{REPO}/pull/417"}
    busy = verdict.buttons("demo", REPO, 417, SHA, merge="busy")[0]["components"]
    assert busy[0]["disabled"] and busy[0]["label"] == "merge 中…"
    off = verdict.buttons("demo", REPO, 417, SHA, merge="off")[0]["components"]
    assert [b["style"] for b in off] == [5]                                  # 只剩連結
    assert verdict.buttons("demo", REPO, None) == []


def test_report_message_starts_with_the_headline_and_it_can_be_replaced():
    text = verdict.report_message("🟡 **修好了，等你按 Merge** · PR #417", "-# CI ✅ · Codex APPROVE",
                                  "your-app#411", "[autofix] bug", "結論：回報模式卡住", "https://x/411")
    assert text.splitlines()[0] == "🟡 **修好了，等你按 Merge** · PR #417"
    new = verdict.replace_headline(text, verdict.after_merge("merged", 417, merge_sha="c" * 40, deploy="success"))
    assert new.splitlines()[0] == "🟢 **已解決・已上線** · PR #417（ccccccc）"
    assert new.splitlines()[1:] == text.splitlines()[1:]


def test_after_merge_headlines():
    a = verdict.after_merge
    assert a("merged", 1, merge_sha=SHA, deploy="failure").startswith("🔴 **merge 了，但部署失敗")
    assert a("merged", 1, merge_sha=SHA, deploy="ignored").startswith("🟢 **已解決・已 merge")
    assert a("merged", 1, merge_sha=SHA, deploy="unknown").startswith("🟡 **已 merge，還沒看到部署完成")
    assert a("retry", 1, "GitHub 不讓 merge").endswith("（可以再按一次）")
    assert a("stop", 1, "CI 沒過：verify") == "🔴 **沒 merge**：CI 沒過：verify"


@pytest.mark.parametrize("pr, behind, action", [
    (_pr(state="MERGED", mergeCommit={"oid": SHA2}), 0, "done"),
    (_pr(state="CLOSED"), 0, "stop"),
    (_pr(baseRefName="dev"), 0, "stop"),
    (_pr(headRefName="feat/login-fix"), 0, "stop"),
    (_pr(isDraft=True), 0, "stop"),
    (_pr(headRefOid=SHA2), 0, "stop"),                       # 報告之後又被推過：owner 沒看過
    (_pr(mergeable="CONFLICTING"), 3, "stop"),
    (_pr(), 2, "update"),
    (_pr(statusCheckRollup=[{"__typename": "CheckRun", "name": "verify", "status": "COMPLETED",
                             "conclusion": "FAILURE"}]), 0, "stop"),
    (_pr(statusCheckRollup=[{"__typename": "CheckRun", "name": "verify", "status": "QUEUED"}]), 0, "wait"),
    (_pr(statusCheckRollup=[]), 0, "wait"),
    (_pr(mergeable="UNKNOWN"), 0, "wait"),
    (_pr(), 0, "ok"),
])
def test_merge_decide(pr, behind, action):
    assert merge.decide(pr, SHA, behind)[0] == action


def test_deploy_state():
    assert merge.deploy_state("success", "Deployment has completed") == "success"
    assert merge.deploy_state("success", "Ignored Build Step") == "ignored"
    assert merge.deploy_state("failure", "Build failed") == "failure"
    assert merge.deploy_state("pending", "Building") is None
    assert merge.deploy_state("", "") is None


class FakeGitHub:
    """merge.run 用到的 GitHub：PR 狀態照劇本走，記下每一個會改東西的指令。"""

    def __init__(self, views, behind=(0,), vercel=(("success", "Deployment has completed"),)):
        self.views, self.behind, self.vercel = list(views), list(behind), list(vercel)
        self.calls: list[list[str]] = []
        self.said: list[str] = []

    def install(self, monkeypatch):
        monkeypatch.setattr(merge, "pr_view", lambda repo, pr: self.views.pop(0) if len(self.views) > 1 else self.views[0])
        monkeypatch.setattr(merge, "behind_by", lambda repo, head: self.behind.pop(0) if len(self.behind) > 1 else self.behind[0])
        monkeypatch.setattr(merge, "vercel_status", lambda repo, sha, *a: self.vercel.pop(0) if len(self.vercel) > 1 else self.vercel[0])
        monkeypatch.setattr(common, "run", lambda argv, **kw: self.calls.append(argv) or "")
        monkeypatch.setattr(common, "config", lambda: {})
        return self

    def go(self, bound=SHA):
        clock = [T0]

        def sleep(s):
            clock[0] += s
        return merge.run(REPO, 417, bound, self.said.append, sleep=sleep, now=lambda: clock[0])


def test_merge_run_catches_up_with_main_waits_for_ci_then_merges_and_deletes_the_branch(monkeypatch):
    pending = [{"__typename": "CheckRun", "name": "verify", "status": "IN_PROGRESS"}]
    merged = _pr(state="MERGED", headRefOid=SHA2, mergeCommit={"oid": "c" * 40})
    gh = FakeGitHub([_pr(), _pr(headRefOid=SHA2, statusCheckRollup=pending),            # 跟上 main → 新 head
                     _pr(headRefOid=SHA2, statusCheckRollup=pending), _pr(headRefOid=SHA2), merged],
                    behind=(2, 0), vercel=(("pending", "Building"), ("success", "Deployment has completed")))
    res = gh.install(monkeypatch).go()
    assert (res.state, res.merge_sha, res.deploy) == ("merged", "c" * 40, "success")
    verbs = [c[1:3] for c in gh.calls]
    assert verbs == [["pr", "update-branch"], ["pr", "merge"], ["api", "-X"]]
    assert gh.calls[1][-3:] == ["--merge", "--match-head-commit", SHA2]        # 綁的是跟上 main 之後的 head
    assert gh.calls[2][-1] == f"repos/{REPO}/git/refs/heads/autofix/411-reporting"
    assert any("把 main 合進來" in s for s in gh.said) and any("已 merge" in s for s in gh.said)


def test_merge_run_never_merges_a_head_owner_did_not_see(monkeypatch):
    gh = FakeGitHub([_pr(headRefOid=SHA2)]).install(monkeypatch)
    res = gh.go(bound=SHA)
    assert res.state == "stop" and gh.calls == []


def test_merge_run_keeps_the_branch_until_github_says_merged(monkeypatch):
    gh = FakeGitHub([_pr()]).install(monkeypatch)                # merge 送出去了但一直是 OPEN
    res = gh.go()
    assert res.state == "retry" and res.head == SHA
    assert [c[1:3] for c in gh.calls] == [["pr", "merge"]]        # 沒有刪分支


def test_merge_run_gives_up_waiting_for_ci_and_lets_owner_press_again(monkeypatch):
    pending = [{"__typename": "CheckRun", "name": "verify", "status": "IN_PROGRESS"}]
    gh = FakeGitHub([_pr(statusCheckRollup=pending)]).install(monkeypatch)
    res = gh.go()
    assert res.state == "retry" and res.head == SHA and gh.calls == []


def test_merge_run_reports_already_merged(monkeypatch):
    gh = FakeGitHub([_pr(state="MERGED", mergeCommit={"oid": SHA2})]).install(monkeypatch)
    res = gh.go()
    assert res.state == "done" and "已經 merge 過了（bbbbbbb）" in res.why and gh.calls == []


def _report_env(monkeypatch, tmp_path, pr_json=None, config=None, sent="1"):
    posted, runs = [], []
    monkeypatch.setattr(merge, "PENDING_FILE", tmp_path / "merges.json")       # 不要寫到真的 ~/.config
    monkeypatch.setattr(merge, "PENDING_LOCK", tmp_path / "merges.lock")
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(common, "config", lambda: dict(config or {}))
    monkeypatch.setattr(common, "projects", lambda: {"demo": {"repo": REPO}})
    monkeypatch.setattr(common, "gh_issue", lambda repo, n: {
        "title": "[autofix] bug|-|manual", "url": f"https://github.com/{REPO}/issues/411", "labels": []})
    monkeypatch.setattr(common, "gh_set_labels", lambda *a, **k: None)
    monkeypatch.setattr(common, "run", lambda argv, **kw: runs.append(argv) or "")
    monkeypatch.setattr(common, "append_event", lambda rec: None)
    monkeypatch.setattr(common, "discord_post",
                        lambda text, chat=None, components=None: posted.append((text, components)) or sent)
    monkeypatch.setattr(merge, "pr_view", lambda repo, pr: pr_json or _pr())
    monkeypatch.setattr(event_channel, "ROLE", "alex")
    return posted


def test_report_leads_with_the_verdict_and_offers_merge_only_when_ready(monkeypatch, tmp_path):
    posted = _report_env(monkeypatch, tmp_path, config={"auto_merge_after_min": 0})
    out = event_channel.tool_post_issue_report(REPO, 411, "**結論**：回報模式卡住", "fixed",
                                               pr=417, codex="approve", codex_rounds=2)
    text, comps = posted[-1]
    assert text.splitlines()[0] == "🟡 **修好了，等你按 Merge** · PR #417"
    assert text.splitlines()[1] == "-# CI ✅ · Codex APPROVE（2 輪）"
    assert verdict.parse_button(comps[0]["components"][0]["custom_id"]) == ("merge", "demo", 417, SHA)
    assert [b["style"] for b in comps[0]["components"]] == [3, 5]              # 自動 merge 關著：沒有「先不要」
    assert "不要 merge" in out and "aaaaaaa" in out

    event_channel.tool_post_issue_report(REPO, 411, "**結論**：還有 blocker", "fixed", pr=417, codex="not_approved")
    text, comps = posted[-1]
    assert text.startswith("🟡 **PR #417 開好了，但 Codex 沒有 APPROVE")
    assert [b["style"] for b in comps[0]["components"]] == [5]                # 沒有 Merge 按鈕

    event_channel.tool_post_issue_report(REPO, 411, "**結論**：誤報", "no_action")
    text, comps = posted[-1]
    assert text.startswith("🟢 **沒壞，不用修**") and comps is None


def test_report_with_a_missing_pr_never_says_fixed(monkeypatch, tmp_path):
    posted = _report_env(monkeypatch, tmp_path)
    monkeypatch.setattr(merge, "pr_view", lambda repo, pr: (_ for _ in ()).throw(RuntimeError("no pull requests found")))
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：修好了", "fixed", pr=999, codex="approve")
    text, comps = posted[-1]
    assert text.startswith("🔴 **報告說修好了，但找不到 PR") and comps is None


def test_report_tool_schema_lists_the_new_outcomes():
    tool = next(t for t in event_channel.TOOLS if t["name"] == "post_issue_report")
    props = tool["inputSchema"]["properties"]
    assert props["outcome"]["enum"] == ["no_action", "diagnosed", "fixed", "failed"]
    assert props["codex"]["enum"] == ["approve", "nits_only", "not_approved"] and props["pr"]["type"] == "integer"
    assert event_channel.call_tool("post_issue_report", {"repo": REPO, "number": 1, "markdown": "x",
                                                         "outcome": "diagnosed", "codex": "lgtm"}).get("isError")


def test_settlement_is_small_when_reported_and_red_when_not():
    assert workers.settle_text(_w(), "done", "12 分").startswith("-# 🧾 worker")
    for end in ("timeout", "stalled", "exited"):
        assert workers.settle_text(_w(), end, "12 分").startswith("🔴 **還沒解決**：")



# ---------------------------------------------------------------------------
# 自動 merge：owner 10 分鐘沒按就自己 merge（merges.json，2026-11-02）
# ---------------------------------------------------------------------------

def _pending_env(monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "PENDING_FILE", tmp_path / "merges.json")
    monkeypatch.setattr(merge, "PENDING_LOCK", tmp_path / "merges.lock")
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)


def _add(sha=SHA, msg="m1", now=T0):
    return merge.add_pending(project="demo", repo=REPO, pr=417, sha=sha, channel="c1", message_id=msg,
                             content="🟡 head\n-# ⏱️ 倒數", now=now, after_min=10)


def test_report_with_merge_button_starts_a_ten_minute_countdown(monkeypatch, tmp_path):
    posted = _report_env(monkeypatch, tmp_path, config={"notify_channel_id": "alexch"})
    out = event_channel.tool_post_issue_report(REPO, 411, "**結論**：修好了", "fixed", pr=417, codex="approve")
    text, comps = posted[-1]
    lines = text.splitlines()
    assert lines[0] == "🟡 **修好了，等你按 Merge** · PR #417"
    assert lines[2].startswith(verdict.COUNTDOWN) and "10 分鐘" in lines[2] and "先不要" in lines[2]
    assert [b["style"] for b in comps[0]["components"]] == [3, 2, 5]           # Merge、先不要、看 PR
    assert verdict.parse_button(comps[0]["components"][1]["custom_id"])[0] == "hold"
    entry = json.loads((tmp_path / "merges.json").read_text())[f"{REPO}#417"]
    assert entry["state"] == "pending" and entry["sha"] == SHA and entry["message_id"] == "1"
    assert entry["channel"] == "alexch" and entry["deadline"] - entry["posted_at"] == 600
    assert "10 分鐘內沒按" in out


def test_no_countdown_if_owner_was_never_told(monkeypatch, tmp_path):
    _report_env(monkeypatch, tmp_path, sent=None)                               # Discord 沒發出去
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：修好了", "fixed", pr=417, codex="approve")
    assert not (tmp_path / "merges.json").exists()


def test_no_countdown_when_merge_is_not_offered(monkeypatch, tmp_path):
    _report_env(monkeypatch, tmp_path)
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：還有 blocker", "fixed", pr=417, codex="not_approved")
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：誤報", "no_action")
    assert not (tmp_path / "merges.json").exists()


def test_a_newer_report_retires_the_old_buttons(monkeypatch, tmp_path):
    posted = _report_env(monkeypatch, tmp_path)
    edits = []
    monkeypatch.setattr(common, "discord_edit", lambda ch, mid, **kw: edits.append((ch, mid, kw)) or True)
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：修好了", "fixed", pr=417, codex="approve")
    first = posted[-1][0]
    monkeypatch.setattr(merge, "pr_view", lambda repo, pr: _pr(headRefOid=SHA2))
    monkeypatch.setattr(common, "discord_post",
                        lambda text, chat=None, components=None: posted.append((text, components)) or "2")
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：改好了", "fixed", pr=417, codex="approve")
    (ch, mid, kw), = edits
    assert mid == "1" and verdict.STALE_LINE in kw["text"] and kw["text"].splitlines()[0] == first.splitlines()[0]
    assert [b["style"] for b in kw["components"][0]["components"]] == [5]      # 舊的那則只剩連結
    entry = json.loads((tmp_path / "merges.json").read_text())[f"{REPO}#417"]
    assert (entry["sha"], entry["message_id"], entry["state"]) == (SHA2, "2", "pending")


def test_a_newer_report_that_cannot_merge_cancels_the_old_countdown(monkeypatch, tmp_path):
    """worker 重新報告「還沒修好」：舊的倒數不能照跑、自己 merge（2026-11-20 審查）。"""
    _report_env(monkeypatch, tmp_path)
    edits = []
    monkeypatch.setattr(common, "discord_edit", lambda ch, mid, **kw: edits.append((ch, mid, kw)) or True)
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：修好了", "fixed", pr=417, codex="approve")
    monkeypatch.setattr(common, "discord_post", lambda text, chat=None, components=None: "2")
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：還有 blocker", "fixed", pr=417, codex="not_approved")
    entry = json.loads((tmp_path / "merges.json").read_text())[f"{REPO}#417"]
    assert (entry["state"], entry["result"]) == ("done", "superseded")
    assert merge.take_due(T0 + 10**9) == []                                    # 倒數不會到
    (ch, mid, kw), = edits
    assert mid == "1" and verdict.STALE_LINE in kw["text"]
    assert [b["style"] for b in kw["components"][0]["components"]] == [5]
    assert merge.start_manual(REPO, 417, SHA, T0) == "stale"                     # 舊卡片的 Merge 也不准


def test_a_report_with_another_pr_for_the_same_issue_cancels_the_first_pr(monkeypatch, tmp_path):
    _report_env(monkeypatch, tmp_path)
    monkeypatch.setattr(common, "discord_edit", lambda ch, mid, **kw: True)
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：修好了", "fixed", pr=417, codex="approve")
    monkeypatch.setattr(common, "discord_post", lambda text, chat=None, components=None: "2")
    monkeypatch.setattr(merge, "pr_view", lambda repo, pr: _pr(number=pr, headRefOid=SHA2))
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：換個做法", "fixed", pr=418, codex="approve")
    reg = json.loads((tmp_path / "merges.json").read_text())
    assert reg[f"{REPO}#417"]["result"] == "superseded"
    assert reg[f"{REPO}#418"]["state"] == "pending" and reg[f"{REPO}#418"]["issue"] == 411


def test_supersede_leaves_running_merges_and_other_issues_alone(monkeypatch, tmp_path):
    _pending_env(monkeypatch, tmp_path)
    assert merge.supersede(REPO, pr=417, issue=411, keep_message_id=None, now=T0) == []   # 沒有檔案：不建檔
    assert not (tmp_path / "merges.json").exists()
    merge.add_pending(project="demo", repo=REPO, pr=500, sha=SHA, channel="c", message_id="m5",
                      content="x", now=T0, after_min=10, issue=999)
    _add()
    assert merge.start_manual(REPO, 417, SHA, T0 + 1) == "ok"                   # 417 正在 merge
    assert merge.supersede(REPO, pr=417, issue=411, keep_message_id=None, now=T0 + 2) == []
    assert json.loads((tmp_path / "merges.json").read_text())[f"{REPO}#500"]["state"] == "pending"


def test_countdown_lifecycle(monkeypatch, tmp_path):
    _pending_env(monkeypatch, tmp_path)
    entry, old = _add()
    assert entry["deadline"] == T0 + 600 and old is None
    assert merge.take_due(T0 + 599) == []
    due = merge.take_due(T0 + 600)
    assert [(e["pr"], e["sha"], e["how"]) for e in due] == [(417, SHA, "auto")]
    assert merge.take_due(T0 + 700) == []                                       # 只會被拿走一次
    assert merge.start_manual(REPO, 417, SHA, T0 + 700) == "running"            # 自動在跑：owner 按也不會跑第二次
    assert _add(now=T0 + 700) == (None, None)                                   # 跑的時候新報告不蓋掉它
    merge.finish(REPO, 417, "merged", T0 + 900)
    assert merge.pending_list() == []


def test_hold_stops_the_countdown_but_owner_can_still_merge(monkeypatch, tmp_path):
    _pending_env(monkeypatch, tmp_path)
    _add()
    assert merge.hold(REPO, 417, SHA2, T0 + 60) == "stale"                     # 舊報告的「先不要」
    assert merge.hold(REPO, 417, SHA, T0 + 60) == "held"
    assert merge.hold(REPO, 417, SHA, T0 + 61) == "held"
    assert merge.take_due(T0 + 3600) == []                                      # 先不要＝永遠不自己 merge
    assert merge.start_manual(REPO, 417, SHA2, T0 + 3600) == "stale"            # 舊報告的 Merge
    assert merge.start_manual(REPO, 417, SHA, T0 + 3600) == "ok"
    assert merge.start_manual(REPO, 417, SHA, T0 + 3601) == "running"
    assert merge.hold(REPO, 417, SHA, T0 + 3602) == "running"
    assert merge.start_manual(REPO, 417, SHA, T0 + 3600 + merge.STALE_RUNNING_S + 1) == "ok"   # hubd 半路掛了


def test_manual_merge_without_any_countdown_record(monkeypatch, tmp_path):
    _pending_env(monkeypatch, tmp_path)
    assert merge.start_manual(REPO, 404, SHA, T0) == "ok"
    assert merge.hold(REPO, 405, SHA, T0) == "none"


def test_countdown_line_is_replaced_or_removed():
    text = verdict.report_message("🟡 head", "-# CI ✅\n" + verdict.countdown_line("11:05", 10), "r#1", "t", "結論", "u")
    assert verdict.countdown_line("11:05", 10) in text
    held = verdict.replace_countdown(text, verdict.HELD_LINE)
    assert verdict.HELD_LINE in held and "11:05" not in held and held.splitlines()[0] == "🟡 head"
    gone = verdict.replace_countdown(text, "")
    assert verdict.COUNTDOWN not in gone and len(gone.splitlines()) == len(text.splitlines()) - 1
    assert verdict.replace_countdown("no countdown", "x") == "no countdown"


def test_hold_button_only_while_merge_is_offered():
    assert [b["style"] for b in verdict.buttons("demo", REPO, 417, SHA, merge="on", hold=True)[0]["components"]] == [3, 2, 5]
    assert [b["style"] for b in verdict.buttons("demo", REPO, 417, SHA, merge="busy", hold=True)[0]["components"]] == [3, 5]
    assert [b["style"] for b in verdict.buttons("demo", REPO, 417, SHA, merge="off", hold=True)[0]["components"]] == [5]


def test_dialog_words_in_scrollback_do_not_count_when_the_input_box_is_there():
    """Alex 讀 hub 自己的程式時畫面上會出現這些字：輸入框還在就不是卡在確認框（2026-11-20 審查）。"""
    sep = "─" * 60
    screen = "\n".join([DEV, 'TRUST_PROMPT = "Is this a project you created or one you trust"', "", sep, "❯ ", sep,
                        "  [Opus 5.5 | ctx: 25%]"])
    assert supervisor.screen_state(screen) == "ok"
    assert supervisor.screen_state(DEV) == "dev_warning"


def test_workers_list_counts_today_like_the_limit_does(monkeypatch):
    import time
    """「今天開了 N／上限」跟 check_limits 同一套算法：回饋 worker、前幾天開還在跑的不算（2026-11-20 審查）。"""
    now = time.time()
    reg = {
        "w-old": {"name": "w-old", "issue": 1, "mode": "fix", "state": workers.RUNNING, "started_at": now - 3 * 86400,
                  "model": "opus", "effort": "high", "session_id": "x"},
        "w-new": {"name": "w-new", "issue": 2, "mode": "diagnose", "state": "done", "started_at": now - 60,
                  "model": "opus", "effort": "high", "session_id": "y"},
        "fb-3": {"name": "fb-3", "issue": 3, "mode": "reply", "state": "done", "started_at": now - 60,
                 "model": "opus", "effort": "high", "session_id": "z"},
    }
    monkeypatch.setattr(workers, "load", lambda: reg)
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: False)
    monkeypatch.setattr(common, "transcript_usage", lambda path: None)
    monkeypatch.setattr(common, "setting", lambda key: {"max_workers_per_day": 8}.get(key, "x"))
    text = workers.list_text(now)
    assert "今天開了 1／8" in text and "`w-new`" in text and "`w-old`" in text


def test_merge_run_rides_out_a_github_blip_and_binds_retry_to_the_new_head(monkeypatch):
    """跟過 main 之後 gh 一直 502：按鈕要綁新的 head，不然再按永遠是「分支又有新的 commit」（2026-11-20 審查）。"""
    gh = FakeGitHub([_pr()], behind=(2,)).install(monkeypatch)
    views = iter([_pr(), _pr(headRefOid=SHA2)])

    def view(repo, pr):
        try:
            return next(views)
        except StopIteration:
            raise RuntimeError("HTTP 502")

    monkeypatch.setattr(merge, "pr_view", view)
    res = gh.go()
    assert res.state == "retry" and res.head == SHA2 and "連續" in res.why


def test_merge_run_retries_once_after_a_single_github_error(monkeypatch):
    merged = _pr(state="MERGED", mergeCommit={"oid": "c" * 40})
    gh = FakeGitHub([_pr()]).install(monkeypatch)
    seq = [RuntimeError("timeout"), _pr(), merged]

    def view(repo, pr):
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(merge, "pr_view", view)
    assert gh.go().state == "merged"


def test_hubd_restart_mid_merge_puts_the_button_back_and_pings_owner(monkeypatch, tmp_path):
    hubd = pytest.importorskip("hub.hubd")
    _pending_env(monkeypatch, tmp_path)
    assert merge.interrupted(T0) == []                                         # 沒有檔案：不建檔
    assert merge.start_manual(REPO, 417, SHA, T0, project="demo", channel="c9", message_id="m9",
                              content="🟡 head") == "ok"
    edits, posts = [], []
    monkeypatch.setattr(common, "discord_edit", lambda ch, mid, **kw: edits.append((ch, mid, kw)) or True)
    monkeypatch.setattr(common, "discord_post", lambda text, ch=None, **kw: posts.append((text, ch, kw)) or "1")
    monkeypatch.setattr(common, "owner_discord_id", lambda: "42")
    monkeypatch.setattr(hubd, "log", lambda msg: None)
    assert hubd.recover_merges() == [f"{REPO}#417"]
    (ch, mid, kw), = edits
    assert (ch, mid) == ("c9", "m9") and verdict.INTERRUPTED_LINE in kw["text"]
    assert kw["components"][0]["components"][0]["style"] == 3 and not kw["components"][0]["components"][0]["disabled"]
    assert posts[0][0].startswith("<@42>") and posts[0][2]["ping_owner"] and posts[0][1] == "c9"
    assert merge.start_manual(REPO, 417, SHA, T0 + 60) == "ok"                 # 再按一次可以
    assert hubd.recover_merges() == [f"{REPO}#417"] and merge.interrupted(T0) == []


def test_kill_by_number_only_hits_issue_workers(monkeypatch, tmp_path):
    monkeypatch.setattr(workers, "REGISTRY", tmp_path / "workers.json", raising=False)
    reg = {"w-375": {"name": "w-375", "issue": 375, "mode": "fix", "state": workers.RUNNING},
           "fb-375": {"name": "fb-375", "issue": 375, "mode": "reply", "state": workers.RUNNING}}
    from contextlib import contextmanager

    @contextmanager
    def fake_registry():
        yield reg

    monkeypatch.setattr(workers, "_registry", fake_registry)
    monkeypatch.setattr(workers.subprocess, "run", lambda *a, **k: None)
    assert workers.kill("375") == ["w-375"] and reg["fb-375"]["state"] == workers.RUNNING
    assert workers.kill("fb-375") == ["fb-375"]


def test_merge_run_timeout_after_catching_up_binds_retry_to_the_new_head(monkeypatch, tmp_path):
    """gh 卡住是 TimeoutExpired：一樣要接住、按鈕綁新的 head，也寫回 merges.json（hubd 重開放回按鈕用）。"""
    _pending_env(monkeypatch, tmp_path)
    assert merge.start_manual(REPO, 417, SHA, T0, channel="c", message_id="m") == "ok"
    gh = FakeGitHub([_pr()], behind=(2,)).install(monkeypatch)
    views = iter([_pr(), _pr(headRefOid=SHA2)])

    def view(repo, pr):
        try:
            return next(views)
        except StopIteration:
            raise ValueError("garbled json")                   # 不是 RuntimeError 的也要接住

    monkeypatch.setattr(merge, "pr_view", view)
    monkeypatch.setattr(merge, "GH_RETRIES", 99)
    monkeypatch.setattr(merge, "_run", lambda repo, pr, cur, say, **kw: (cur.update(bound=SHA2),
                                                                         merge.rebind(repo, pr, SHA2),
                                                                         (_ for _ in ()).throw(KeyError("x")))[2])
    res = merge.run(REPO, 417, SHA, lambda t: None)
    assert res.state == "retry" and res.head == SHA2 and "KeyError" in res.why
    assert json.loads((tmp_path / "merges.json").read_text())[f"{REPO}#417"]["sha"] == SHA2


def test_common_run_turns_a_hang_into_runtime_error(monkeypatch):
    import subprocess as sp

    def hang(*a, **k):
        raise sp.TimeoutExpired("gh", 60)

    monkeypatch.setattr(common.subprocess, "run", hang)
    with pytest.raises(RuntimeError, match="逾時"):
        common.run(["gh", "pr", "view"])


def test_superseded_card_check_uses_the_pressed_message(monkeypatch, tmp_path):
    _pending_env(monkeypatch, tmp_path)
    _add()
    merge.supersede(REPO, pr=417, issue=None, keep_message_id="new", now=T0)
    assert merge.start_manual(REPO, 417, SHA, T0, message_id="m1") == "stale"     # 按的是作廢的那張
    assert merge.start_manual(REPO, 417, SHA, T0, message_id="m2") == "ok"        # 同 sha 的新卡片可以


def test_gh_blip_on_re_report_does_not_cancel_a_valid_countdown(monkeypatch, tmp_path):
    _report_env(monkeypatch, tmp_path)
    monkeypatch.setattr(common, "discord_edit", lambda ch, mid, **kw: True)
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：修好了", "fixed", pr=417, codex="approve")
    monkeypatch.setattr(common, "discord_post", lambda text, chat=None, components=None: "2")
    monkeypatch.setattr(merge, "pr_view", lambda repo, pr: (_ for _ in ()).throw(RuntimeError("502")))
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：補充", "fixed", pr=417, codex="approve")
    assert json.loads((tmp_path / "merges.json").read_text())[f"{REPO}#417"]["state"] == "pending"
    event_channel.tool_post_issue_report(REPO, 411, "**結論**：查了一下", "diagnosed")      # 沒帶 PR 的診斷
    assert json.loads((tmp_path / "merges.json").read_text())[f"{REPO}#417"]["state"] == "pending"


def test_handoff_default_name_drops_the_tmux_prefix():
    from hub import handoff
    assert handoff.default_name("/Users/x/s-foo", "abcd1234") == "foo-abcd"
