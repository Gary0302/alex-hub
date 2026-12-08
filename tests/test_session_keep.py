"""📌 一直開著（/session keep）和每天的「還開著」清單。不碰 tmux、不碰 Discord。"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, named, session_ctl, supervisor  # noqa: E402

HOUR = 3600


@pytest.fixture
def registry(monkeypatch, tmp_path):
    monkeypatch.setattr(named, "REGISTRY", tmp_path / "sessions.json")
    monkeypatch.setattr(named, "LOCK_FILE", tmp_path / "sessions.lock")
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    with named._registry() as reg:
        reg["one"] = {"name": "one", "state": named.ACTIVE, "channel_id": "1"}
        reg["old"] = {"name": "old", "state": named.ENDED, "channel_id": "2"}
    return tmp_path


# ---------------------------------------------------------------------------
# /session keep
# ---------------------------------------------------------------------------

def test_keep_sets_and_clears_the_flag(registry):
    assert named.set_keep("s-One ", True)["keep"] is True
    assert named.load()["one"]["keep"] is True
    assert "keep" not in named.set_keep("one", False)
    assert "keep" not in named.load()["one"]


@pytest.mark.parametrize("name", ["old", "nope", ""])
def test_keep_only_works_on_open_sessions(registry, name):
    with pytest.raises(named.SessionError):
        named.set_keep(name, True)


def test_kept_session_is_never_stopped_for_idling(monkeypatch, tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}")
    now = transcript.stat().st_mtime + 30 * HOUR
    monkeypatch.setattr(named, "load", lambda: {"one": {"name": "one", "state": named.ACTIVE, "keep": True}})
    monkeypatch.setattr(named, "transcript", lambda e: transcript)
    monkeypatch.setattr(supervisor, "pane_info", lambda name: (10, int(now - 30 * HOUR)))
    monkeypatch.setattr(supervisor, "pane_text", lambda *a, **k: "")
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: False)
    monkeypatch.setattr(supervisor, "tmux", lambda *a, **k: pytest.fail("📌 的不能關"))
    assert supervisor.stop_idle_sessions([], now) == []


# ---------------------------------------------------------------------------
# 📌 的不在了 → 開回來
# ---------------------------------------------------------------------------

def _revive_env(monkeypatch, alive: set[str]):
    spawned = []
    reg = {"one": {"name": "one", "state": named.ACTIVE, "keep": True},
           "two": {"name": "two", "state": named.ACTIVE},                       # 沒 📌：等下一則訊息
           "up": {"name": "up", "state": named.ACTIVE, "keep": True},
           "gone": {"name": "gone", "state": named.ENDED, "keep": True}}        # 結束了就不管
    monkeypatch.setattr(named, "load", lambda: reg)
    monkeypatch.setattr(named, "_alive", lambda tmux: tmux in alive)
    monkeypatch.setattr(named, "_spawn", lambda entry: spawned.append(entry["name"]))
    return spawned


def test_dead_kept_session_is_revived_once_then_backs_off(monkeypatch):
    spawned = _revive_env(monkeypatch, alive={"s-up"})
    state: dict = {}
    assert supervisor.revive_kept(state, 1000.0) == ["one"]
    assert supervisor.revive_kept(state, 1000.0 + 60) == []                    # 一開就掛：不要每分鐘重開
    assert supervisor.revive_kept(state, 1000.0 + supervisor.KEEP_REVIVE_EVERY_S) == ["one"]
    assert spawned == ["one", "one"]


def test_revive_failure_does_not_stop_the_others(monkeypatch):
    _revive_env(monkeypatch, alive=set())
    monkeypatch.setattr(supervisor, "log", lambda msg: None)

    def spawn(entry):
        if entry["name"] == "one":
            raise named.SessionError("資料夾不見了")
    monkeypatch.setattr(named, "_spawn", spawn)
    assert supervisor.revive_kept({}, 1000.0) == ["up"]


# ---------------------------------------------------------------------------
# 每天的清單
# ---------------------------------------------------------------------------

def _e(name, keep=False):
    return {"name": name, "channel_id": f"c-{name}", **({"keep": True} if keep else {})}


def test_digest_lists_unkept_sessions_quietest_first_with_buttons():
    rows = [(_e("one"), 3 * HOUR, True), (_e("gamma"), 3 * 24 * HOUR, False), (_e("delta", keep=True), 9 * HOUR, True)]
    text, components = named.digest(rows, "<@42>")
    assert text.startswith("<@42> ")
    assert "2 個沒設成一直開著" in text
    assert text.index("`gamma`") < text.index("`one`")
    assert "3 天沒講話 · 已先關掉 tmux" in text
    assert "3 小時沒講話" in text
    assert "已設成一直開著：`delta`" in text
    ids = [b["custom_id"] for row in components for b in row["components"]]
    assert ids == ["hub:sess:keep:gamma:0", "hub:sess:keep:one:0", "hub:sess:end:gamma:0", "hub:sess:end:one:0"]
    assert len(text) < 1990


def test_digest_is_skipped_when_everything_is_kept_or_nothing_is_open():
    assert named.digest([]) is None
    assert named.digest([(_e("delta", keep=True), HOUR, True)]) is None


def test_digest_caps_buttons_to_what_one_discord_message_allows():
    rows = [(_e(f"s{i}"), i * HOUR, True) for i in range(14)]
    text, components = named.digest(rows)
    assert len(components) <= 5 and all(len(r["components"]) <= 5 for r in components)
    assert sum(len(r["components"]) for r in components) == 2 * named.DIGEST_MAX
    assert "還有 4 個" in text


@pytest.mark.parametrize("custom_id,expected", [
    ("hub:sess:keep:one:1794900000", ("keep", "one", 1794900000)),
    ("hub:sess:end:app-exp:7", ("end", "app-exp", 7)),
    ("hub:sess:end:one", None),                                  # 舊格式（沒有世代）不認
    ("hub:sess:end:One:1", None),
    ("hub:sess:kill:one:1", None),
    ("hub:sess:end:one;rm:1", None),
    ("hub:reply:send:x:y", None),
])
def test_digest_button_parsing(custom_id, expected):
    assert named.parse_digest_button(custom_id) == expected


def test_pressing_a_name_removes_both_of_its_buttons():
    ids = ["hub:sess:keep:a:1", "hub:sess:keep:b:2", "hub:sess:end:a:1", "hub:sess:end:b:2", "other"]
    left = [b["custom_id"] for row in named.digest_after(ids, "a") for b in row["components"]]
    assert left == ["hub:sess:keep:b:2", "hub:sess:end:b:2"]                 # 世代跟著留下來
    assert named.digest_after(["hub:sess:keep:a:1", "hub:sess:end:a:1"], "a") == []


@pytest.mark.parametrize("hour,state,expected", [
    (10, {}, True),
    (9, {}, False),                                             # 還沒到
    (23, {}, True),                                             # 錯過了（mini 關機）當天晚點補發
    (10, {"session_digest_date": "2026-11-16"}, False),         # 今天發過了
    (10, {"session_digest_date": "2026-11-15"}, True),
])
def test_digest_is_due_once_a_day_after_the_hour(hour, state, expected):
    when = datetime(2026, 11, 16, hour, 5, tzinfo=common.TZ_TAIPEI)
    assert supervisor.digest_due(state, when, 10) is expected


def test_digest_can_be_turned_off():
    assert not supervisor.digest_due({}, datetime(2026, 11, 16, 23, tzinfo=common.TZ_TAIPEI), None)


def test_session_digest_posts_once_and_pings_owner(monkeypatch):
    posts = []
    now = datetime(2026, 11, 16, 10, 1, tzinfo=common.TZ_TAIPEI).timestamp()
    monkeypatch.setattr(common, "setting", lambda key: 10 if key == "session_digest_hour" else None)
    monkeypatch.setattr(common, "owner_discord_id", lambda: "42")
    monkeypatch.setattr(named, "load", lambda: {"one": {**_e("one"), "state": named.ACTIVE},
                                                "old": {**_e("old"), "state": named.ENDED}})
    monkeypatch.setattr(named, "transcript", lambda e: None)
    monkeypatch.setattr(named, "_alive", lambda tmux: True)
    monkeypatch.setattr(common, "discord_post", lambda text, **kw: posts.append((text, kw)) or "m1")
    state: dict = {}
    assert supervisor.session_digest(state, now) is True
    assert supervisor.session_digest(state, now + 60) is False
    assert len(posts) == 1
    text, kw = posts[0]
    assert text.startswith("<@42>") and "`old`" not in text
    assert kw["ping_owner"] is True and kw["components"]


def test_discord_post_only_lets_owner_be_pinged(monkeypatch):
    sent = []
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": "9"})
    monkeypatch.setattr(common, "owner_discord_id", lambda: "42")
    monkeypatch.setattr(common, "discord_api", lambda method, path, body=None: sent.append(body) or {"id": "1"})
    common.discord_post("<@42> hi <@7>", ping_owner=True)
    common.discord_post("<@42> hi")
    assert sent[0]["allowed_mentions"] == {"parse": [], "users": ["42"]}
    assert sent[1]["allowed_mentions"] == {"parse": []}


def test_list_marks_kept_sessions(monkeypatch):
    monkeypatch.setattr(named, "load", lambda: {"one": {**_e("one", keep=True), "state": named.ACTIVE,
                                                        "model": "opus", "effort": "high"}})
    monkeypatch.setattr(named, "_alive", lambda tmux: False)
    monkeypatch.setattr(named, "transcript", lambda e: Path("/nonexistent"))
    monkeypatch.setattr(common, "transcript_usage", lambda path: None)
    out = named.list_text()
    assert "• [一直開著] `one`" in out and "session keep" in out


# ---------------------------------------------------------------------------
# /goal（2026-11-17 在 Claude Code 2.1.326 實測的畫面與對話紀錄）
# ---------------------------------------------------------------------------

from hub import hub_text  # noqa: E402

SEP = "─" * 60
READY_SCREEN = f"⏺ ok\n{SEP}\n❯ \n{SEP}\n  owner@owners-Mac-mini:~/code (main)  [Opus 5.5]\n"

GOAL_SET = ("❯ /goal reply with the single word ok\n"
            "  ⎿  Goal set: reply with the single word ok\n"
            "⏺ ok\n"
            "✔ Goal achieved (2s · 1 turn · 204 tokens)\n")
GOAL_PANEL = ("   ◎ Goal active\n   running 10s · 349 tokens\n"
              "   Goal: write the numbers 1 to 30, each in a separate message turn\n"
              "   /goal clear to stop early\n   Esc to close\n")
NO_GOAL_PANEL = "   Goal\n   No goal set\n   /goal <condition> to set one\n   Esc to close\n"


@pytest.mark.parametrize("raw,typed,panel", [
    ("/goal 測試全過而且開了 PR", "/goal 測試全過而且開了 PR", False),
    ("/goal clear", "/goal clear", False),
    ("/goal", "/goal", True),                                   # 只打 /goal 是狀態面板，抓完要按 Esc
    ("/goal a\nb", "/goal a b", False),                         # 換行不能變成多按一次 Enter
])
def test_goal_command_parses(raw, typed, panel):
    kind, text, cmd = session_ctl.parse(raw)
    assert (kind, text, cmd.panel) == ("command", typed, panel)


def test_goal_allows_a_long_condition_but_compact_does_not():
    assert session_ctl.parse("/goal " + "x" * 900)[0] == "command"
    with pytest.raises(ValueError):
        session_ctl.parse("/goal " + "x" * 1100)
    with pytest.raises(ValueError):
        session_ctl.parse("/compact " + "x" * 400)


@pytest.mark.parametrize("body,expected", [
    (GOAL_SET, "Goal set: reply with the single word ok"),
    ("  ⎿  Goal cleared: write the numbers 1 to 30\n", "Goal cleared: write the numbers 1 to 30"),
    ("  ⎿  No goal set\n", "No goal set"),
    (GOAL_PANEL, "Goal active\nrunning 10s · 349 tokens\nGoal: write the numbers 1 to 30, each in a separate message turn"),
    (NO_GOAL_PANEL, "No goal set"),
    ("  ⎿  Goal set: old one\n⏺ done\n❯ /goal new\n  ⎿  Goal set: new one\n", "Goal set: new one"),   # 拿最後一次
    ("⏺ 沒有 goal 的畫面\n", None),
])
def test_goal_lines_reads_the_confirmation(body, expected):
    assert hub_text.goal_lines(body) == expected


def _att(**att):
    return {"type": "attachment", "attachment": {"type": "goal_status", **att}}


def test_goal_done_only_for_a_real_achievement():
    assert named.goal_done(_att(met=False, sentinel=True, condition="x")) is None      # 剛設好
    assert named.goal_done(_att(met=True, sentinel=True, condition="x")) is None       # /goal clear
    assert named.goal_done({"type": "assistant", "message": {}}) is None
    done = named.goal_done(_att(met=True, condition="x", reason="最後一則是 ok", iterations=3, durationMs=125000))
    assert done == "**目標達成**（3 輪 · 2 分鐘）：最後一則是 ok"


def test_relay_posts_goal_achievement_in_the_thread():
    import json as _json
    rows = [_att(met=False, sentinel=True, condition="x"),
            {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}},
            _att(met=True, condition="x", reason="做完了", iterations=1, durationMs=2900)]
    raw = b"".join(_json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in rows)
    items, _ = named.relay_items(raw)
    assert items == [("final", "ok"), ("final", "**目標達成**（1 輪 · 3 秒）：做完了")]


# ---------------------------------------------------------------------------
# claude_state：statusline 快照（cache、方案用量）和 goal
# ---------------------------------------------------------------------------

from hub import claude_state  # noqa: E402

SID = "20055ab4-dc79-4ee0-9bfe-5854be8e4967"
NOW = 1794900000.0


def _snap(ts=NOW, **kw):
    return {"session_id": SID, "ts": ts, **kw}


def test_cache_is_warm_until_expires_at_then_cold_with_the_rebuild_size():
    snap = _snap(prompt_cache={"warm": True, "expires_at": NOW + 1800, "recache_tokens_if_cold": 192_000})
    assert claude_state.cache_state(snap, NOW) == ("warm", f"cache 熱，<t:{int(NOW + 1800)}:R>變冷")
    assert claude_state.cache_state(snap, NOW + 3600) == ("cold", "cache 冷了，下一則要重建 192k")
    assert claude_state.cache_state(_snap(), NOW) is None
    assert claude_state.cache_state(None, NOW) is None


def test_plan_takes_the_newest_snapshot_with_limits():
    old = _snap(ts=NOW - 600, rate_limits={"five_hour": {"used_percentage": 10, "resets_at": NOW + 99}})
    new = _snap(ts=NOW - 60, rate_limits={"five_hour": {"used_percentage": 30, "resets_at": NOW + 3600},
                                           "seven_day": {"used_percentage": 43, "resets_at": NOW + 86400}})
    none = _snap(ts=NOW)                                  # 沒有 rate_limits（例如 API key 的 session）
    p = claude_state.plan([none, new, old])
    assert p["five_hour"]["used_percentage"] == 30 and p["ts"] == NOW - 60
    text = claude_state.plan_text(p, NOW)
    assert text == (f"5 小時 **30%**，<t:{int(NOW + 3600)}:R>重置 · 本週 **43%**，<t:{int(NOW + 86400)}:R>重置")
    assert claude_state.plan_level(p, NOW) == "ok"


def test_plan_after_reset_and_stale_numbers_are_labelled():
    p = {"five_hour": {"used_percentage": 95, "resets_at": NOW - 1},
         "seven_day": {"used_percentage": 80, "resets_at": NOW + 99}, "ts": NOW - 3600}
    text = claude_state.plan_text(p, NOW)
    assert text.startswith("5 小時 已重置 · 本週 **80%**") and "之後沒有 session 呼叫過" in text
    assert claude_state.plan_level(p, NOW) == "warn"      # 已重置的 95% 不算
    assert claude_state.plan_text(None, NOW) is None


def test_snapshots_are_read_by_session_id_and_old_ones_pruned(monkeypatch, tmp_path):
    import json as _json
    monkeypatch.setattr(claude_state, "SNAP_DIR", tmp_path)
    (tmp_path / f"{SID}.json").write_text(_json.dumps(_snap()))
    old = "11111111-1111-1111-1111-111111111111"
    (tmp_path / f"{old}.json").write_text(_json.dumps({"session_id": old, "ts": NOW - 8 * 86400}))
    (tmp_path / "bad.json").write_text("not json")
    assert claude_state.snapshot(SID)["session_id"] == SID
    assert claude_state.snapshot("../../etc/passwd") is None
    assert [s["session_id"] for s in claude_state.snapshots(NOW)] == [SID]
    assert not (tmp_path / f"{old}.json").exists() and not (tmp_path / "bad.json").exists()


def _gs(**att):
    import json as _json
    return _json.dumps({"type": "attachment", "attachment": {"type": "goal_status", **att}}).encode()


def test_goal_is_active_until_achieved_or_cleared():
    assert claude_state.goal_from_lines([]) is None
    active = [_gs(met=False, sentinel=True, condition="測試全過  而且開了 PR")]
    assert claude_state.goal_from_lines(active) == {"condition": "測試全過 而且開了 PR"}
    assert claude_state.goal_from_lines(active + [b'{"type": "assistant"}']) == {"condition": "測試全過 而且開了 PR"}
    assert claude_state.goal_from_lines(active + [_gs(met=True, condition="x", reason="done")]) is None
    assert claude_state.goal_from_lines(active + [_gs(met=True, sentinel=True, condition="x")]) is None   # clear
    assert claude_state.goal_text({"condition": "x" * 80}, limit=10) == "goal：" + "x" * 9 + "…"


def test_goal_reads_the_transcript_tail_and_caches(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_bytes(_gs(met=False, sentinel=True, condition="ship it") + b"\n")
    assert claude_state.goal(path) == {"condition": "ship it"}
    with open(path, "ab") as fh:
        fh.write(_gs(met=True, condition="ship it", reason="ok") + b"\n")
    assert claude_state.goal(path) is None
    assert claude_state.goal(tmp_path / "missing.jsonl") is None


def test_goal_survives_a_long_quiet_stretch_and_reads_incrementally(tmp_path):
    """設好之後一直在做、很久沒有新的 goal_status：不能因為對話長了就以為 goal 沒了（Codex 11-17）。"""
    path = tmp_path / "long.jsonl"
    path.write_bytes(_gs(met=False, sentinel=True, condition="keep going") + b"\n")
    assert claude_state.goal(path) == {"condition": "keep going"}
    with open(path, "ab") as fh:
        fh.write((b'{"type": "assistant", "pad": "' + b"x" * 2_000_000 + b'"}\n') * 2)
    assert claude_state.goal(path) == {"condition": "keep going"}
    with open(path, "ab") as fh:
        fh.write(_gs(met=True, condition="keep going", reason="ok")[:20])      # 寫到一半
    assert claude_state.goal(path) == {"condition": "keep going"}
    with open(path, "ab") as fh:
        fh.write(_gs(met=True, condition="keep going", reason="ok")[20:] + b"\n")
    assert claude_state.goal(path) is None
    path.write_bytes(_gs(met=False, condition="new file") + b"\n")            # 換檔（變小）：重來
    assert claude_state.goal(path) == {"condition": "new file"}


def test_digest_buttons_carry_the_session_generation():
    rows = [({"name": "one", "channel_id": "c", "started_at": 1794900123.9}, 3 * HOUR, True)]
    _, components = named.digest(rows)
    assert components[0]["components"][0]["custom_id"] == "hub:sess:keep:one:1794900123"
    assert named.generation({"started_at": 1794900123.9}) == 1794900123


def test_ensure_running_does_not_revive_an_ended_session(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(named, "load", lambda: {"one": {"name": "one", "state": named.ENDED, "keep": True}})
    monkeypatch.setattr(named, "_alive", lambda tmux: False)
    monkeypatch.setattr(named, "_spawn", lambda entry: pytest.fail("/session end 之後不能被 📌 開回來"))
    assert named.ensure_running({"name": "one", "state": named.ACTIVE, "keep": True}) is False   # 舊快照說還開著


def test_sessions_nobody_saw_ready_wait_for_the_input_box(monkeypatch, tmp_path):
    """別人（supervisor）開的、還沒人看到輸入框：不管過了多久，貼之前都要等（Codex 11-17）。"""
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    calls = []
    monkeypatch.setattr(named, "_alive", lambda tmux: True)
    monkeypatch.setattr(named, "paste", lambda tmux, text: calls.append("paste"))
    screens = iter(["", READY_SCREEN])                                         # 第一次還在開機，第二次好了
    monkeypatch.setattr(session_ctl, "_capture", lambda escapes=False, target=None, **kw: next(screens))
    monkeypatch.setattr(named.time, "sleep", lambda s: calls.append("sleep"))
    named._unready_file("s-one").write_text(str(time.time() - 3600))          # 一小時前開的，還是沒人確認過
    assert named.deliver({"name": "one"}, "hi") is False
    assert calls == ["sleep", "paste"] and not named.unready("s-one")         # 看到輸入框就清掉
    calls.clear()
    named.deliver({"name": "one"}, "hi")
    assert calls == ["paste"]                                                  # 確認過了：直接貼


def test_goal_panel_reads_only_below_the_panel_edge():
    body = ("❯ /goal reply ok\n  ⎿  Goal set: reply ok\n⏺ ok\n" + "▔" * 40 + "\n"
            "   ✔ Goal achieved\n   2s · 1 turn · 52 tokens\n   Goal: reply ok\n   /goal <condition> to set another\n   Esc to close\n")
    assert hub_text.goal_panel(body) == "✔ Goal achieved\n2s · 1 turn · 52 tokens\nGoal: reply ok"
    assert hub_text.goal_panel("▔" * 40 + "\n" + NO_GOAL_PANEL) == "No goal set"
    assert hub_text.goal_panel(GOAL_SET) is None


def test_generation_is_checked_inside_the_lock(registry):
    with named._registry() as reg:
        reg["one"]["started_at"] = 200.0
    with pytest.raises(named.StaleGeneration):
        named.set_keep("one", True, gen=100)
    assert "keep" not in named.load()["one"]
    assert named.set_keep("one", True, gen=200)["keep"] is True


def test_create_holds_the_lifecycle_lock_until_spawned(monkeypatch, registry):
    """登記和開之間不能讓 /session end 插進來（Codex 11-17 第二輪）。"""
    held = []
    monkeypatch.setattr(named, "check_name_and_channel", lambda *a: None)
    monkeypatch.setattr(named, "alex_channels", lambda: set())
    monkeypatch.setattr(named, "_alive", lambda tmux: False)
    monkeypatch.setattr(named, "transcript", lambda e: registry / "none.jsonl")

    def spawn(entry):
        import fcntl
        with open(registry / "spawn-new.lock", "w") as other:               # 這時候別人拿不到鎖
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(entry["name"])
    monkeypatch.setattr(named, "_spawn", spawn)
    named.create("new", "123", None, "opus", "high")
    assert held == ["new"]


# ---------------------------------------------------------------------------
# 清單發出去之後在別處處理掉的要劃掉；還沒講過話的不要寫成 20777 天（owner 2026-11-20）
# ---------------------------------------------------------------------------

def test_digest_says_never_talked_instead_of_days_since_1970():
    text, components = named.digest([(_e("beta"), None, True), (_e("one"), 3 * HOUR, True)])
    assert "`beta` <#c-beta> 還沒講過話" in text and "天沒講話" not in text
    assert text.index("`beta`") < text.index("`one`")


def test_session_digest_remembers_which_message_and_marks_never_talked(monkeypatch):
    posts, refs = [], []
    now = datetime(2026, 11, 16, 10, 1, tzinfo=common.TZ_TAIPEI).timestamp()
    monkeypatch.setattr(common, "setting", lambda key: 10 if key == "session_digest_hour" else None)
    monkeypatch.setattr(common, "owner_discord_id", lambda: "42")
    monkeypatch.setattr(common, "config", lambda: {"notify_channel_id": "777"})
    monkeypatch.setattr(named, "load", lambda: {"beta": {**_e("beta"), "state": named.ACTIVE}})
    monkeypatch.setattr(named, "transcript", lambda e: None)       # 還沒有對話紀錄
    monkeypatch.setattr(named, "_alive", lambda tmux: True)
    monkeypatch.setattr(common, "discord_post", lambda text, **kw: posts.append(text) or "m9")
    monkeypatch.setattr(named, "remember_digest", lambda ch, mid: refs.append((ch, mid)))
    assert supervisor.session_digest({}, now) is True
    assert "還沒講過話" in posts[0] and refs == [("777", "m9")]


def test_struck_removes_that_sessions_buttons_and_notes_why():
    ids = ["hub:sess:keep:alpha:5", "hub:sess:keep:beta:6", "hub:sess:end:alpha:5", "hub:sess:end:beta:6"]
    text, components = named.struck("清單", ids, "alpha", "`alpha` 已結束")
    assert text == "清單\n→ `alpha` 已結束"
    left = [b["custom_id"] for row in components for b in row["components"]]
    assert left == ["hub:sess:keep:beta:6", "hub:sess:end:beta:6"]
    assert named.struck("清單", left, "alpha", "x") is None                  # 已經劃掉：不再動
    assert named.struck("清單", left, "zeta", "x") is None                        # 不在清單上


def test_strike_digest_edits_the_remembered_message(monkeypatch, tmp_path):
    from conftest import REAL_REMEMBER_DIGEST, REAL_STRIKE_DIGEST
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    assert REAL_STRIKE_DIGEST("beta", "x") is False                               # 還沒發過清單
    REAL_REMEMBER_DIGEST("777", "m9")
    msg = {"content": "清單", "components": [{"type": 1, "components": [
        {"type": 2, "custom_id": "hub:sess:keep:beta:6"}, {"type": 2, "custom_id": "hub:sess:end:beta:6"}]}]}
    edits = []
    monkeypatch.setattr(common, "discord_api", lambda m, path, b=None: msg if path == "/channels/777/messages/m9" else None)
    monkeypatch.setattr(common, "discord_edit", lambda ch, mid, **kw: edits.append((ch, mid, kw)) or True)
    assert REAL_STRIKE_DIGEST("beta", "`beta` 已結束") is True
    assert edits == [("777", "m9", {"text": "清單\n→ `beta` 已結束", "components": []})]
    monkeypatch.setattr(common, "discord_api", lambda *a, **k: None)                # Discord 沒回：不丟例外
    assert REAL_STRIKE_DIGEST("beta", "x") is False


def test_ending_elsewhere_strikes_the_digest_but_the_button_path_does_not(monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    struck_names = []
    monkeypatch.setattr(hubd, "_bg", lambda fn, *a: fn(*a))
    monkeypatch.setattr(named, "strike_digest", lambda name, note: struck_names.append((name, note)) or True)
    monkeypatch.setattr(named, "end", lambda name, gen=None: {"name": name, "state": named.ENDED})
    monkeypatch.setattr(named, "transcript", lambda e: None)
    monkeypatch.setattr(common, "transcript_usage", lambda path: None)
    hubd.session_end_text("alpha", None)
    hubd.session_end_text("beta", None, gen=6)                                      # 清單按鈕：按鈕那條路自己改
    assert struck_names == [("alpha", "`alpha` 已結束")]


def test_deleted_thread_ends_its_session(monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    ended, struck_names = [], []
    reg = {"alpha": {"name": "alpha", "channel_id": "155", "state": named.ACTIVE}}
    monkeypatch.setattr(named, "load", lambda: reg)
    monkeypatch.setattr(named, "end", lambda name, gen=None: ended.append(name) or {"name": name})
    monkeypatch.setattr(named, "strike_digest", lambda name, note: struck_names.append(name) or True)
    monkeypatch.setattr(hubd, "log", lambda msg: None)
    assert hubd.thread_deleted("155") == "alpha"
    assert ended == ["alpha"] and struck_names == ["alpha"]
    assert hubd.thread_deleted("999") is None                                       # 不是 session 的討論串
    reg["alpha"]["state"] = named.ENDED
    assert hubd.thread_deleted("155") is None                                       # 已經結束的不動
