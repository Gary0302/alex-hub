"""資料夾 session（named）、Alex 的新工具、藏討論串的防線。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hub import common, event_channel, guard_outbound, merge, named, status, threads, usage, user_reply


@pytest.fixture
def code_dir(tmp_path, monkeypatch):
    code = tmp_path / "code"
    (code / "demo-autofix").mkdir(parents=True)
    (code / "alex-hub").mkdir()
    monkeypatch.setattr(named, "CODE_DIR", code)
    monkeypatch.setattr(common, "HUB_DIR", code / "alex-hub")
    monkeypatch.setattr(common, "projects", lambda: {"s": {"path": str(code / "demo-autofix")}})
    return code


def test_resolve_dir_creates_new_folders_under_code(code_dir):
    path, created = named.resolve_dir("new-app")
    assert created and path == (code_dir / "new-app").resolve() and path.is_dir()
    assert named.resolve_dir(str(path)) == (path, False)                 # 絕對路徑也行；已存在就不算新建
    assert named.resolve_dir("group/sub")[0].is_dir()


@pytest.mark.parametrize("spec", ["", ".", "..", "../outside", "a/../../outside", "/etc", "/tmp/x", "~/.config/x",
                                  ".hidden", "ok/.ssh", "demo-autofix", "demo-autofix/sub", "alex-hub",
                                  "alex-hub/hub"])
def test_resolve_dir_refuses_outside_hidden_and_busy_folders(code_dir, spec):
    with pytest.raises(named.SessionError):
        named.resolve_dir(spec)


def test_resolve_dir_does_not_follow_a_symlink_out_of_code(code_dir, tmp_path):
    (tmp_path / "secret").mkdir()
    (code_dir / "link").symlink_to(tmp_path / "secret")
    with pytest.raises(named.SessionError):
        named.resolve_dir("link")


def test_folder_session_still_carries_deny_rules_and_no_demo_add_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "projects", lambda: {"s": {"path": "/x/demo"}})
    entry = {"name": "dev", "model": "sonnet", "effort": "high", "session_id": "abc", "cwd": "/Users/me/code/app"}
    args = named.launch_args(entry, tmp_path / "m.json", resume=False)
    settings = Path(args[args.index("--settings") + 1])
    assert settings == named.SESSIONS_DIR / ".claude" / "settings.json"              # 由 hub/setup.py 從範本產生
    assert (settings.parent / "settings.template.json").exists()
    assert Path(args[args.index("--append-system-prompt-file") + 1]) == named.SESSIONS_DIR / "CLAUDE.md"
    assert "--strict-mcp-config" in args and "--add-dir" not in args
    plain = named.launch_args({**entry, "cwd": None}, tmp_path / "m.json", resume=False)
    assert "--settings" not in plain and "--add-dir" in plain            # 一般 session 不變


def test_transcript_follows_the_folder(monkeypatch):
    entry = {"session_id": "sid", "cwd": "/Users/me/code/my_app"}
    assert named.transcript(entry).parent.name == "-Users-me-code-my-app"
    # 不看 checkout 在哪（/tmp 的 worktree 也要過）：一般 session 的對話紀錄跟著 sessions/ 走
    assert named.transcript({"session_id": "sid"}).parent == common.transcript_dir(named.SESSIONS_DIR)


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(named, "REGISTRY", tmp_path / "sessions.json")
    monkeypatch.setattr(named, "LOCK_FILE", tmp_path / "sessions.lock")
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(named, "alex_channels", lambda: set())
    monkeypatch.setattr(named, "_spawn", lambda entry: None)
    monkeypatch.setattr(named, "_alive", lambda tmux: False)
    monkeypatch.setattr(named.subprocess, "run", lambda *a, **k: None)   # end() 會 kill tmux：不能碰到真的 session


def _talked(monkeypatch, tmp_path, entry):
    """讓這個 session 有對話紀錄（講過話）。"""
    monkeypatch.setattr(common, "CLAUDE_PROJECTS", tmp_path / "projects")
    path = named.transcript(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")


def test_same_name_cannot_silently_jump_to_another_folder(registry, monkeypatch, tmp_path):
    entry, _ = named.create("dev", "1", cwd="/code/a")
    _talked(monkeypatch, tmp_path, entry)
    named.end("dev")
    with pytest.raises(named.SessionError, match="換個名字"):
        named.create("dev", "1", cwd="/code/b")
    with pytest.raises(named.SessionError, match="換個名字"):
        named.precheck("dev", "/code/b")                                 # 開討論串之前就擋得到
    entry, resumed = named.create("dev", "1")                            # 不指定＝留在原本的資料夾
    assert resumed and entry["cwd"] == "/code/a"


def test_a_name_that_never_talked_can_move_to_a_folder(registry, monkeypatch, tmp_path):
    """owner 2026-11-13：/session new rl-exp 開過一次（sessions/，沒講話），再加 folder:webapp 被擋。"""
    monkeypatch.setattr(common, "CLAUDE_PROJECTS", tmp_path / "projects")
    named.create("rl-exp", "1")
    named.end("rl-exp")
    named.precheck("rl-exp", "/code/webapp")
    entry, resumed = named.create("rl-exp", "2", cwd="/code/webapp")
    assert resumed and entry["cwd"] == "/code/webapp"


def test_folder_conflict_opens_no_thread_and_takes_back_the_new_folder(registry, code_dir, discord, monkeypatch, tmp_path):
    entry, _ = named.create("dev", "1")
    _talked(monkeypatch, tmp_path, entry)
    named.end("dev")
    threads_made = []
    monkeypatch.setattr(common, "discord_thread", lambda *a, **k: threads_made.append(a) or "555")
    assert "換個名字" in event_channel.tool_open_session("dev", "brand-new", "", None, None)
    assert not threads_made and not (code_dir / "brand-new").exists()
    with pytest.raises(named.SessionError):
        named.open_thread("dev", cwd=code_dir / "elsewhere")
    assert not threads_made


def test_handoff_keeps_its_session_id_and_may_move_folder(registry):
    entry, resumed = named.create("job", "1", session_id="sid-1", cwd="/code/a")
    assert not resumed and entry["session_id"] == "sid-1"
    named.end("job")
    again, _ = named.create("job", "1", session_id="sid-1", cwd="/cache/w", move=True)
    assert again["cwd"] == "/cache/w"
    named.end("job")
    home, _ = named.create("job", "1", session_id="sid-1", move=True)    # 這次沒帶程式碼：回到 sessions/
    assert "cwd" not in home
    named.end("job")
    with pytest.raises(named.SessionError):
        named.create("job", "1", session_id="another-conversation")


def test_trust_prompt_is_only_answered_when_owner_named_the_folder(monkeypatch):
    screens = ["Is this a project you created or one you trust", "Is this a project you created or one you trust"]
    keys = []
    monkeypatch.setattr(named.session_ctl, "_capture", lambda **kw: screens[0])
    monkeypatch.setattr(named, "_accept_trust", lambda tmux: keys.append(tmux) or screens.clear() or screens.append(""))
    monkeypatch.setattr(named.session_ctl, "screen_info", lambda raw: {"input_box": raw == ""})
    monkeypatch.setattr(named.time, "sleep", lambda s: None)
    assert named.wait_ready("s-x", timeout=1, trust=False) is False and keys == []
    assert named.wait_ready("s-x", timeout=1, trust=True) is True and keys == ["s-x"]


def test_new_alex_tools_are_alex_only():
    names = {t["name"] for t in event_channel.TOOLS}
    assert {"open_session", "list_threads", "hide_thread"} <= names
    for role_tools in (event_channel.WORKER_TOOLS, event_channel.SESSION_TOOLS):
        assert not {"open_session", "list_threads", "hide_thread"} & {t["name"] for t in role_tools}


@pytest.fixture
def discord(monkeypatch, tmp_path):
    """假的 Discord：一個討論串在 #status（100）底下，一個在別的頻道。"""
    calls = []
    chans = {"200": {"type": 11, "parent_id": "100", "name": "job"},
             "300": {"type": 11, "parent_id": "999", "name": "elsewhere"},
             "400": {"type": 0, "parent_id": "100", "name": "not-a-thread"}}

    def api(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET":
            return chans.get(path.rsplit("/", 1)[-1])
        return {}

    monkeypatch.setattr(common, "discord_api", api)
    monkeypatch.setattr(common, "discord_channel_named", lambda name: "100")
    monkeypatch.setattr(common, "append_event", lambda row: calls.append(("EVENT", row["kind"], row["meta"])))
    monkeypatch.setattr(user_reply, "FILE", tmp_path / "replies.json")
    monkeypatch.setattr(merge, "PENDING_FILE", tmp_path / "merges.json")
    monkeypatch.setattr(threads.workers, "by_channel", lambda ch: None)
    monkeypatch.setattr(threads.workers, "load", lambda: {})
    return calls


def _patches(calls):
    return [c for c in calls if c[0] == "PATCH"]


def test_hide_archives_and_logs_but_deletes_nothing(discord):
    assert "藏好了" in threads.set_hidden("200", "做完了")
    assert _patches(discord) == [("PATCH", "/channels/200", {"archived": True})]
    assert ("EVENT", "thread_hidden", {"thread": "200", "why": "做完了"}) in discord
    assert not [c for c in discord if c[0] == "DELETE"]


def test_unhide_puts_it_back(discord):
    assert "放回" in threads.set_hidden("200", "owner 要看", hidden=False)
    assert _patches(discord) == [("PATCH", "/channels/200", {"archived": False})]


@pytest.mark.parametrize("thread_id", ["300", "400", "999", "abc", ""])
def test_hide_only_touches_threads_under_status(discord, thread_id):
    assert "沒動" in threads.set_hidden(thread_id, "x")
    assert not _patches(discord)


def test_hide_refuses_a_pending_reply_card(discord):
    user_reply.FILE.write_text('{"r1": {"state": "pending", "channel": "200"}}', encoding="utf-8")
    assert "審稿卡" in threads.set_hidden("200", "x")
    assert not _patches(discord)
    user_reply.FILE.write_text('{"r1": {"state": "sent", "channel": "200"}}', encoding="utf-8")
    assert "藏好了" in threads.set_hidden("200", "x")


@pytest.mark.parametrize("entry", [{"state": "pending"}, {"state": "running"}, {"state": "held"},
                                   {"state": "done", "result": "retry"}])
def test_hide_refuses_while_the_merge_button_is_live(discord, entry):
    merge.PENDING_FILE.write_text(json.dumps({"k": {"channel": "200", "pr": 42, **entry}}), encoding="utf-8")
    assert "#42" in threads.set_hidden("200", "x")
    assert not _patches(discord)


def test_hide_allows_a_finished_merge(discord):
    merge.PENDING_FILE.write_text(json.dumps({"k": {"channel": "200", "pr": 42, "state": "done", "result": "merged"}}),
                                  encoding="utf-8")
    assert "藏好了" in threads.set_hidden("200", "x")


def test_hide_refuses_a_reply_stuck_mid_send(discord):
    user_reply.FILE.write_text(json.dumps({"r": {"state": "sending", "channel": "200"}}), encoding="utf-8")
    assert "送到一半" in threads.set_hidden("200", "x")
    assert not _patches(discord)


def test_hide_refuses_a_worker_stuck_on_a_dialog(discord, monkeypatch):
    monkeypatch.setattr(threads.workers, "load", lambda: {
        "fix-1": {"name": "fix-1", "state": threads.workers.RUNNING, "dialog_notified": True, "channel_id": "200"}})
    assert "確認框" in threads.set_hidden("200", "x")
    assert not _patches(discord)


def test_any_live_button_blocks_hiding_even_without_a_state_file(discord, monkeypatch):
    """auto_merge_after_min=0 時 Merge 按鈕沒有登記；不管哪一種流程，訊息還掛著按鈕就是還沒結束。"""
    real = common.discord_api
    monkeypatch.setattr(common, "discord_api", lambda m, p, b=None: (
        [{"components": [{"type": 1, "components": [{"type": 2, "style": 3, "custom_id": "hub:merge:x"}]}]}]
        if "/messages" in p else real(m, p, b)))
    assert "按鈕" in threads.set_hidden("200", "x")
    assert not _patches(discord)


def test_link_and_disabled_buttons_do_not_block_hiding():
    """「看 PR」連結一直都在：只剩它（或灰掉的）不算還在等 owner。"""
    link = {"type": 2, "style": 5, "label": "看 PR #1", "url": "https://github.com/x/y/pull/1"}
    gone = {"type": 2, "style": 3, "custom_id": "hub:merge:x", "disabled": True}
    assert not threads.live_buttons([{"type": 1, "components": [link, gone]}])
    assert not threads.live_buttons(None)
    assert threads.live_buttons([{"type": 1, "components": [link, {**gone, "disabled": False}]}])


def test_discord_refusal_is_reported_not_swallowed(discord, monkeypatch):
    real = common.discord_api
    monkeypatch.setattr(common, "discord_api", lambda m, p, b=None: None if m == "PATCH" else real(m, p, b))
    assert "拒絕" in threads.set_hidden("200", "x")


def test_dead_sessions_do_not_use_up_the_limit(registry, monkeypatch):
    for i in range(named.MAX_ACTIVE):
        named.create(f"s{i}", str(100 + i))
    named.create("fifth", "9")                                           # 都死了（_alive False）：不擋
    monkeypatch.setattr(named, "_alive", lambda tmux: True)
    with pytest.raises(named.SessionError):
        named.create("sixth", "10")


def test_open_session_when_full_leaves_no_empty_folder(registry, code_dir, monkeypatch):
    monkeypatch.setattr(named, "precheck", lambda name: (_ for _ in ()).throw(named.SessionError("滿了")))
    assert "沒開" in event_channel.tool_open_session("x", "brand-new", "", None, None)
    assert not (code_dir / "brand-new").exists()


def _case_insensitive(path) -> bool:
    probe = path / "CaseProbe"
    probe.mkdir()
    try:
        return (path / "caseprobe").exists()
    finally:
        probe.rmdir()


@pytest.mark.parametrize("spec", ["Demo-Autofix", "DEMO-AUTOFIX/sub", "Alex-Hub"])
def test_resolve_dir_case_cannot_slip_past_protection(code_dir, spec):
    if not _case_insensitive(code_dir):
        pytest.skip("檔案系統分大小寫")
    with pytest.raises(named.SessionError):
        named.resolve_dir(spec)
    assert not (code_dir / "demo-autofix" / "sub").exists()


def test_resolve_dir_returns_the_real_spelling(code_dir):
    """Claude Code 的對話紀錄資料夾用 getcwd() 的真正寫法：打錯大小寫不換回來，relay 會找不到對話。"""
    if not _case_insensitive(code_dir):
        pytest.skip("檔案系統分大小寫")
    real, _ = named.resolve_dir("my-app")
    assert named.resolve_dir("MY-APP") == (real, False)


@pytest.mark.parametrize("spec", ["a" * 300, "x\0y"])
def test_resolve_dir_turns_os_errors_into_session_errors(code_dir, spec):
    with pytest.raises(named.SessionError):
        named.resolve_dir(spec)


def test_resolve_dir_under_a_file_is_refused(code_dir):
    (code_dir / "file.txt").write_text("x")
    with pytest.raises(named.SessionError):
        named.resolve_dir("file.txt/sub")


def test_standalone_only_for_folders_outside_any_repo(code_dir):
    fresh, _ = named.resolve_dir("brand-new")
    assert named.standalone(fresh)
    (code_dir / "repo" / ".git").mkdir(parents=True)
    inner, created = named.resolve_dir("repo/newdir")
    assert created and not named.standalone(inner)


def test_precheck_rejects_bad_names_before_anything_is_created(registry):
    for bad in ("alex", "Bad Name", "", "x" * 21):
        with pytest.raises(named.SessionError):
            named.precheck(bad)


def test_open_session_does_not_auto_trust_a_new_folder_inside_a_repo(registry, code_dir, monkeypatch):
    seen = {}
    monkeypatch.setattr(named, "open_thread", lambda name, **kw: (
        seen.update(kw) or ({"name": name, "channel_id": "1"}, False, True)))
    (code_dir / "repo" / ".git").mkdir(parents=True)
    event_channel.tool_open_session("a", "repo/newdir", "", None, None)
    assert seen["trust"] is False
    event_channel.tool_open_session("b", "fresh-one", "", None, None)
    assert seen["trust"] is True


def test_open_session_slow_start_is_not_reported_as_trust_and_is_not_killed(registry, code_dir, monkeypatch):
    ended = []
    monkeypatch.setattr(named, "open_thread", lambda name, **kw: ({"name": name, "channel_id": "1"}, False, False))
    monkeypatch.setattr(named, "on_trust_prompt", lambda tmux: False)
    monkeypatch.setattr(named, "end", lambda name: ended.append(name))
    pasted = []
    monkeypatch.setattr(event_channel, "_paste_when_ready", lambda name, task: pasted.append((name, task)))
    text = event_channel.tool_open_session("slow", "", "task", None, None)
    assert "自己貼進去" in text and not ended
    import time
    for _ in range(50):                                   # 背景執行緒
        if pasted:
            break
        time.sleep(0.01)
    assert pasted == [("slow", "task")]


def test_paste_when_ready_pastes_or_says_so(monkeypatch):
    pasted, posts = [], []
    monkeypatch.setattr(named, "paste", lambda tmux, text: pasted.append((tmux, text)))
    monkeypatch.setattr(named, "find", lambda name: {"channel_id": "77"})
    monkeypatch.setattr(event_channel.common, "discord_post", lambda text, ch=None, **k: posts.append((text, ch)))
    monkeypatch.setattr(named, "wait_ready", lambda tmux, timeout=0: True)
    assert event_channel._paste_when_ready("slow", "do it") is True and pasted == [("s-slow", "do it")]
    monkeypatch.setattr(named, "wait_ready", lambda tmux, timeout=0: False)
    assert event_channel._paste_when_ready("slow", "do it") is False and posts[0][1] == "77"


def test_tmux_targets_are_exact_so_a_dead_session_cannot_hit_its_sibling(monkeypatch):
    calls = []
    monkeypatch.setattr(named.subprocess, "run", lambda cmd, **k: calls.append(cmd))
    monkeypatch.setattr(named.time, "sleep", lambda s: None)
    named.paste("s-proj", "hi")
    named._accept_trust("s-proj")
    targets = [c[c.index("-t") + 1] for c in calls if "-t" in c]
    assert targets and all(t == "=s-proj:" for t in targets)
    assert common.tmux_session("s-proj") == "=s-proj"


def test_every_slash_command_is_in_help():
    """新增指令忘了寫進 /help 就失敗：/help 是 owner 記不得時唯一會看的地方。"""
    import re
    source = (Path(common.__file__).parent / "hubd.py").read_text(encoding="utf-8")
    names = set(re.findall(r'tree\.command\(name="([a-z]+)"', source)) - {"help"}
    assert len(names) > 10
    missing = [name for name in names if f"/{name}" not in usage.HELP]
    assert not missing
    assert "/session new" in usage.HELP and "/session list" in usage.HELP and "/session end" in usage.HELP
    assert "/handoff" in usage.HELP and "alex-pull" in usage.HELP
    assert len(usage.HELP) < 2000                                        # Discord 一則上限


@pytest.mark.parametrize("tool", [
    "mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Gmail__reply", "mcp__claude_ai_Gmail__forward",
    "mcp__claude_ai_Gmail__create_draft", "mcp__claude_ai_Gmail__trash_thread",
    "mcp__claude_ai_Vercel__create_deployment", "mcp__plugin_vercel_vercel__request_promote",
    "mcp__plugin_vercel_vercel__edit_project_env", "mcp__plugin_vercel_vercel__get_project_env",
    "mcp__plugin_vercel_vercel__filter_project_envs", "mcp__plugin_vercel_vercel__get_or_create_drive",
    "mcp__plugin_vercel_vercel__get_access_to_vercel_url", "mcp__plugin_vercel_vercel__get_edge_config_token",
    "mcp__claude_ai_Notion__notion-create-pages", "mcp__claude_ai_Notion__notion-update-page",
    "mcp__claude_ai_Google_Calendar__create_event", "mcp__claude_ai_Canva__authenticate",
    "mcp__remote-devices__Claude_Browser__read_page", "mcp__claude-in-chrome__get_page_text",
    "mcp__some_future_connector__do_something"])
def test_outbound_guard_blocks_anything_that_is_not_plain_reading(tool):
    assert guard_outbound.problem(tool)


@pytest.mark.parametrize("tool", [
    "mcp__claude_ai_Gmail__search_threads", "mcp__claude_ai_Gmail__get_message", "mcp__claude_ai_Gmail__list_labels",
    "mcp__claude_ai_Google_Calendar__list_events", "mcp__claude_ai_Notion__notion-fetch",
    "mcp__claude_ai_Notion__notion-search", "mcp__plugin_vercel_vercel__get_deployment",
    "mcp__plugin_vercel_vercel__get_runtime_logs", "mcp__alex_events__propose_user_reply",
    "mcp__alex_events__hide_thread", "mcp__plugin_discord_discord__reply",
    "mcp__plugin_connect_connect__codex_ask", "Bash", "Read"])
def test_outbound_guard_lets_reads_and_hub_tools_through(tool):
    assert guard_outbound.problem(tool) is None


def test_alex_settings_actually_load_the_outbound_guard():
    from hub import setup
    settings = setup.render("session")             # settings.json 是從範本產生的（gitignore），測試看產生的結果
    blocks = [b for b in settings["hooks"]["PreToolUse"] if any("guard_outbound" in h["command"] for h in b["hooks"])]
    assert len(blocks) == 1 and blocks[0]["matcher"] == "mcp__.*"


def test_status_board_shows_only_what_is_really_waiting():
    now = 1_800_000_000.0
    base = {"host": {"error": "x"}, "services": {"error": "x"}, "sessions": {"error": "x"}, "issues": {"error": "x"}}
    assert status.render({**base, "waiting": []}, now)[0]["title"] != "等你"
    held = [{"thread": "1", "reason": "先不要", "urgent": False}]
    assert status.render({**base, "waiting": held}, now)[0]["title"] != "等你"
    assert status.render({**base, "waiting": {"error": "壞了"}}, now)[0]["title"] != "等你"   # 壞了不能讓面板掛掉
    live = [{"thread": "1", "reason": "審稿卡還沒按", "urgent": True}]
    first = status.render({**base, "waiting": live}, now)[0]
    assert first["title"] == "等你" and "<#1>" in first["description"] and "審稿卡" in first["description"]


def test_waiting_items_covers_each_flow_and_marks_held_as_not_urgent(discord, monkeypatch):
    user_reply.FILE.write_text(json.dumps({"a": {"state": "pending", "channel": "1"}, "b": {"state": "sent", "channel": "2"}}))
    merge.PENDING_FILE.write_text(json.dumps({"x": {"state": "held", "channel": "3", "pr": 7},
                                              "y": {"state": "done", "result": "merged", "channel": "4", "pr": 8}}))
    monkeypatch.setattr(threads.workers, "load", lambda: {"w": {"name": "w", "state": threads.workers.RUNNING,
                                                                "dialog_notified": True, "channel_id": "5"}})
    items = {i["thread"]: i for i in threads.waiting_items()}
    assert set(items) == {"1", "3", "5"} and not items["3"]["urgent"] and items["1"]["urgent"] and items["5"]["urgent"]


def _thread(tid, parent="100", age_s=0, now=1_800_000_000.0):
    snowflake = (int((now - age_s) * 1000) - threads.DISCORD_EPOCH_MS) << 22
    return {"id": tid, "parent_id": parent, "name": f"t{tid}", "last_message_id": str(snowflake)}


def test_sweep_only_hides_threads_that_are_certainly_finished(discord, monkeypatch):
    now, day = 1_800_000_000.0, 86400
    sessions = {"10": {"state": "ended", "name": "a"}, "11": {"state": "active", "name": "b"}, "15": {"state": "ended", "name": "c"},
                "16": {"state": "active", "name": "dead"}, "17": {"state": "active", "name": "dead2"}}
    wk = {"20": {"state": "done", "outcome": "no_action", "name": "w"}, "21": {"state": "done", "outcome": "diagnosed", "name": "w"},
          "22": {"state": threads.workers.RUNNING, "outcome": "no_action", "name": "w"},
          "23": {"state": "done", "outcome": "no_action", "name": "w"}, "24": {"state": "done", "outcome": "fixed", "name": "w"},
          "25": {"state": "timeout", "name": "w"}}
    active = [_thread("10", age_s=2 * 3600), _thread("11", age_s=9 * day), _thread("15", age_s=60), _thread("20", age_s=2 * day),
              _thread("16", age_s=2 * day), _thread("17", age_s=3600),
              _thread("21", age_s=9 * day), _thread("22", age_s=9 * day), _thread("23", age_s=3600), _thread("24", age_s=2 * day),
              _thread("25", age_s=2 * day), _thread("99", parent="555", age_s=9 * day)]
    merge.PENDING_FILE.write_text(json.dumps({"m": {"state": "done", "result": "merged", "channel": "24", "pr": 1}}))
    monkeypatch.setattr(threads.named, "by_channel", lambda ch: sessions.get(str(ch)))
    monkeypatch.setattr(threads.named, "_alive", lambda tmux: tmux == named.tmux_name("b"))
    monkeypatch.setattr(threads.workers, "by_channel", lambda ch: wk.get(str(ch)))
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": "7"})

    def api(method, path, body=None):
        discord.append((method, path, body))
        if path == "/channels/7":
            return {"guild_id": "g"}
        if "threads/active" in path:
            return {"threads": active}
        if method == "GET" and "/messages" in path:
            return []
        if method == "GET":
            return {"type": 11, "parent_id": "100", "name": "x"}
        return {}

    monkeypatch.setattr(common, "discord_api", api)
    threads.sweep(now)
    # 21：🔴 還沒解決，但 worker 結束 9 天了（owner 2026-12-03：做完或逾時的都收）；25：逾時才 2 天，還留著
    assert {p[1].rsplit("/", 1)[-1] for p in _patches(discord)} == {"10", "16", "20", "21", "24"}


def test_sweep_respects_a_waiting_card_even_on_a_finished_session(discord, monkeypatch):
    user_reply.FILE.write_text(json.dumps({"r": {"state": "pending", "channel": "10"}}))
    monkeypatch.setattr(threads.named, "by_channel", lambda ch: {"state": "ended", "name": "a"})
    monkeypatch.setattr(common, "discord_api", lambda m, p, b=None: discord.append((m, p, b)) or (
        {"guild_id": "g"} if p == "/channels/7" else {"threads": [_thread("10", age_s=9 * 86400)]} if "active" in p
        else {"type": 11, "parent_id": "100", "name": "x"}))
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": "7"})
    assert threads.sweep(1_800_000_000.0) == [] and not _patches(discord)


def test_ending_a_session_hides_its_thread_but_never_a_live_one(registry, discord):
    both = {"a": {"name": "a", "state": "ended", "channel_id": "200"}, "b": {"name": "b", "state": "active", "channel_id": "200"}}
    named.REGISTRY.write_text(json.dumps(both))
    threads.hide_ended("b")
    threads.hide_ended("", "200")          # 同一個討論串還綁著開著的 session
    threads.hide_ended("nobody")
    assert not _patches(discord)
    threads.hide_ended(" S-A ")            # 指名結束：大小寫和 s- 前綴跟 /session end 一樣放寬
    assert [p[1] for p in _patches(discord)] == ["/channels/200"]
    named.REGISTRY.write_text(json.dumps({"a": both["a"]}))
    threads.hide_ended("", "200")          # 在討論串裡打 /session end，不帶名字
    assert len(_patches(discord)) == 2


def test_handing_back_to_the_laptop_hides_the_thread(registry, discord, tmp_path, monkeypatch):
    from hub import handoff
    transcript = tmp_path / "t.jsonl"
    transcript.write_text('{"type":"user"}\n')
    named.REGISTRY.write_text(json.dumps({"a": {"name": "a", "state": "active", "channel_id": "200", "session_id": "sid",
                                                "cwd": str(tmp_path), "tmux": "s-a"}}))
    posts = []
    monkeypatch.setattr(handoff, "INBOX", tmp_path / "inbox")
    monkeypatch.setattr(handoff, "gather_code", lambda *a, **k: {"repos": [], "primary": None, "folder": None})
    monkeypatch.setattr(named, "transcript", lambda entry: transcript)
    monkeypatch.setattr(common, "discord_post", lambda text, channel: posts.append(channel))
    assert handoff.op_release("a", False)["ok"]
    assert posts == ["200"] and [p[1] for p in _patches(discord)] == ["/channels/200"]
    assert named.load()["a"]["state"] == "ended"


def test_room_problem_names_what_is_short():
    assert named.room_problem(80, 100.0) is None
    assert named.room_problem(None, None) is None                         # 讀不到就不擋
    assert "記憶體" in named.room_problem(named.MIN_FREE_MEM_PCT - 1, 100.0)
    assert named.room_problem(named.MIN_FREE_MEM_PCT, 100.0) is None
    assert "硬碟" in named.room_problem(80, named.MIN_FREE_DISK_GB - 0.5)


def test_low_memory_or_disk_blocks_new_sessions_before_the_thread(registry, monkeypatch):
    monkeypatch.setattr(named, "_free_mem_pct", lambda: 10)
    with pytest.raises(named.SessionError, match="記憶體"):
        named.precheck("new-one")
    with pytest.raises(named.SessionError, match="記憶體"):
        named.create("new-one", "5")
    monkeypatch.setattr(named, "_free_mem_pct", lambda: 80)
    monkeypatch.setattr(named, "_free_disk_gb", lambda: 2.0)
    with pytest.raises(named.SessionError, match="硬碟"):
        named.create("new-one", "5")
    monkeypatch.setattr(named, "_free_disk_gb", lambda: 50.0)
    named.create("new-one", "5")
    assert named.load()["new-one"]["state"] == named.ACTIVE


_REAL_FREE_MEM_PCT, _REAL_FREE_DISK_GB = named._free_mem_pct, named._free_disk_gb   # conftest 蓋掉之前先留一份


def test_free_mem_and_disk_read_this_mac():
    pct, disk = _REAL_FREE_MEM_PCT(), _REAL_FREE_DISK_GB()
    assert pct is None or 0 <= pct <= 100
    assert disk is None or disk > 0
