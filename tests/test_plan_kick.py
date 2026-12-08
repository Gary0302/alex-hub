"""owner 2026-11-22：每天 9:30（他當地）替他開 5 小時額度窗；時區跟著他（mbp 回報、/tz）。
不跑真的 claude、不碰真的 Discord 和 ~/.config。"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import common, hubd, plan_kick, usage  # noqa: E402
from hub.common import quiet_until as REAL_QUIET_UNTIL  # noqa: E402  conftest 會把 common.quiet_until 換掉

TPE = ZoneInfo("Asia/Taipei")
LA = ZoneInfo("America/Los_Angeles")


def tpe(hh: int, mm: int = 0, ss: int = 0, day: int = 23) -> datetime:
    return datetime(2026, 11, day, hh, mm, ss, tzinfo=TPE)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """狀態檔都放 tmp；設定用 DEFAULTS 加上測試給的。"""
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(common, "OWNER_TZ_FILE", tmp_path / "owner_tz.json")
    overrides: dict = {}
    monkeypatch.setattr(common, "setting", lambda key: overrides.get(key, common.DEFAULTS.get(key)))
    return overrides


# ---------------------------------------------------------------------------
# 時區
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["Asia/Taipei", "America/Los_Angeles", "America/Argentina/Buenos_Aires", "UTC"])
def test_real_zone_names_are_accepted(name):
    assert common.zone_named(name).key == name


@pytest.mark.parametrize("name", ["", None, "Taipei/Nowhere", "../../etc/passwd", "Asia/Taipei; rm -rf ~", "/etc/localtime"])
def test_bad_zone_names_are_refused(name):
    assert common.zone_named(name) is None


def test_zone_falls_back_to_config_then_local(home):
    assert common.owner_zone() is None                         # 什麼都沒有＝這台的本地時間
    assert common.owner_now().tzinfo is not None                # 但一律是 aware 的
    home["plan_window_tz"] = "America/Vancouver"
    assert common.owner_zone().key == "America/Vancouver"
    common.set_owner_tz("Asia/Taipei", "discord")
    assert common.owner_zone().key == "Asia/Taipei"
    assert common.owner_now().tzinfo.key == "Asia/Taipei"


def test_mbp_follows_real_changes_but_does_not_undo_a_manual_tz(home):
    assert common.set_owner_tz("America/Los_Angeles", "mbp")[0] is True
    assert common.set_owner_tz("America/Los_Angeles", "mbp")[0] is False      # 每 15 分鐘重報：沒事
    assert common.set_owner_tz("Asia/Taipei", "discord")[0] is True           # 沒帶 mbp 出門，手動設
    assert common.set_owner_tz("America/Los_Angeles", "mbp")[0] is False      # mbp 還在家：不蓋掉
    assert common.owner_zone().key == "Asia/Taipei"
    assert common.set_owner_tz("Asia/Tokyo", "mbp")[0] is True                # mbp 真的換時區了：跟上
    data = json.loads(common.OWNER_TZ_FILE.read_text())
    assert data["tz"] == data["mbp_tz"] == "Asia/Tokyo" and data["source"] == "mbp"


def test_setting_a_bad_zone_raises_and_keeps_the_old_one(home):
    common.set_owner_tz("Asia/Taipei", "discord")
    with pytest.raises(ValueError):
        common.set_owner_tz("Mars/Olympus", "discord")
    assert common.owner_zone().key == "Asia/Taipei"


def test_unknown_zone_uses_this_machines_rules(home, monkeypatch):
    """不知道他在哪：用這台的時區規則（不是固定偏移），夏令時間切換那晚照樣算對（資安審查 2026-11-22）。"""
    monkeypatch.setattr(common, "local_zone", lambda: LA)
    assert common.owner_now().tzinfo is LA
    night = datetime(2026, 3, 7, 22, 30, tzinfo=LA)          # 03-08 02:00 跳到 03:00：離 04:00 只剩 4.5 小時
    assert REAL_QUIET_UNTIL(night, "04:00") == datetime(2026, 3, 8, 4, 0, tzinfo=LA)
    monkeypatch.setattr(common, "local_zone", lambda: None)
    assert common.owner_now().tzinfo is None                  # 讀不到規則：naive 本地時間（.timestamp() 照樣對）


def test_quiet_hours_use_owners_zone():
    """mini 在美西，他人在台北：台北 07:00 在安靜時段，台北 23:00（＝美西 07:00）不是。"""
    assert REAL_QUIET_UNTIL(tpe(7, 0), "09:30") == tpe(9, 30)
    assert REAL_QUIET_UNTIL(tpe(23, 0), "09:30") is None


def test_quiet_hours_read_the_zone_when_no_time_is_given(home, monkeypatch):
    common.set_owner_tz("Asia/Taipei", "discord")
    seen = []
    real = common.owner_now
    monkeypatch.setattr(common, "owner_now", lambda: seen.append(1) or real())
    end = REAL_QUIET_UNTIL(None, "09:30")
    assert seen == [1] and (end is None or end.tzinfo.key == "Asia/Taipei")


# ---------------------------------------------------------------------------
# 什麼時候開窗
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("now,expected", [
    (tpe(9, 29, 59), None),
    (tpe(9, 30), tpe(9, 30)),
    (tpe(9, 59, 59), tpe(9, 30)),
    (tpe(10, 0), None),                      # 過了 30 分鐘就算了：他自己會打
    (tpe(21, 30), None),
])
def test_due_only_in_the_half_hour_after_the_anchor(now, expected):
    assert plan_kick.due(now, "09:30", {}) == expected


def test_due_once_per_anchor_and_retries_slowly():
    key = tpe(9, 30).isoformat()
    assert plan_kick.due(tpe(9, 40), "09:30", {"done": key}) is None
    tried = {"tried": key, "tried_at": tpe(9, 30).timestamp()}
    assert plan_kick.due(tpe(9, 32), "09:30", tried) is None               # 失敗了 3 分鐘後再試
    assert plan_kick.due(tpe(9, 33), "09:30", tried) == tpe(9, 30)


def test_grace_crosses_midnight():
    assert plan_kick.due(tpe(0, 1, day=24), "23:45", {}) == tpe(23, 45, day=23)
    assert plan_kick.due(tpe(0, 16, day=24), "23:45", {}) is None
    assert plan_kick.due(tpe(23, 50), "23:45", {}) == tpe(23, 45)


def test_a_new_zone_is_a_new_anchor():
    """台北 09:30 開過了，飛到美西：美西 09:30 是另一個 anchor（偏移不同），照樣開。"""
    done = {"done": tpe(9, 30).isoformat()}
    la = datetime(2026, 11, 23, 9, 31, tzinfo=LA)
    assert plan_kick.due(la, "09:30", done) == la.replace(minute=30)


@pytest.mark.parametrize("anchor", ["", None, "9點半", "24:00"])
def test_no_anchor_no_kick(anchor):
    assert plan_kick.due(tpe(9, 30), anchor, {}) is None


# ---------------------------------------------------------------------------
# 跑一次
# ---------------------------------------------------------------------------

def stream(resets: float | None, ok: bool = True) -> str:
    lines = [{"type": "system", "subtype": "init", "model": "claude-haiku-5-5"},
             {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}]
    if resets:
        lines.append({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "seven_day", "resetsAt": 1795644000,
            "unifiedWindows": {"five_hour": {"utilization": 0.01, "resetsAt": resets, "status": "allowed"}}}})
    lines.append({"type": "result", "subtype": "success" if ok else "error_during_execution", "is_error": not ok})
    return "\n".join(json.dumps(x) for x in lines) + "\nnot json\n"


def test_parse_reads_the_five_hour_window():
    assert plan_kick.parse(stream(1795440600.0)) == {"ok": True, "resets_at": 1795440600.0, "utilization": 0.01}
    assert plan_kick.parse(stream(None, ok=False))["ok"] is False
    assert plan_kick.parse("")["ok"] is False


def test_the_kick_is_minimal():
    """Haiku、沒有工具、沒有 MCP、不讀設定（hook、plugin）、不存對話。"""
    args = plan_kick.KICK_ARGS
    assert args[args.index("--model") + 1] == "haiku"
    assert args[args.index("--tools") + 1] == "" and args[args.index("--setting-sources") + 1] == ""
    assert {"-p", "--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"} <= set(args)
    assert "--bare" not in args                      # --bare 不讀 OAuth：開不了訂閱的窗


@pytest.fixture
def kick(home, monkeypatch):
    calls = []
    result = {"value": {"ok": True, "resets_at": tpe(14, 30).timestamp(), "utilization": 0.0}}
    monkeypatch.setattr(plan_kick, "run", lambda: calls.append(1) or dict(result["value"]))
    home["plan_window_anchor"] = "09:30"
    return calls, result


def test_opening_the_window_is_quiet(kick):
    calls, _ = kick
    line, post = plan_kick.once(tpe(9, 30, 20))
    assert calls == [1] and "開了 5 小時額度窗（到 14:30）" in line and post is None
    assert plan_kick.once(tpe(9, 31)) is None and calls == [1]            # 同一個 anchor 不再開


def test_an_earlier_window_is_reported(kick):
    calls, result = kick
    result["value"]["resets_at"] = tpe(11, 10).timestamp()               # 06:10 就有東西開了窗
    line, post = plan_kick.once(tpe(9, 30, 20))
    assert "已經有窗開著（到 11:10）" in line and post and "11:10" in post


def test_rounded_reset_time_still_counts_as_ours(kick):
    calls, result = kick
    result["value"]["resets_at"] = tpe(14, 20).timestamp()               # resetsAt 會取整
    assert plan_kick.once(tpe(9, 30, 20))[1] is None


def test_a_late_kick_compares_with_when_it_really_ran(kick):
    """hubd 09:55 才回來：09:20 就開著的窗 14:20 到期，離「anchor + 5 小時」很近，但不是這次開的（資安審查 2026-11-22）。"""
    calls, result = kick
    result["value"]["resets_at"] = tpe(14, 20).timestamp()
    line, post = plan_kick.once(tpe(9, 55))
    assert "已經有窗開著（到 14:20）" in line and post


def test_failure_is_told_once_and_retried(kick):
    calls, result = kick
    result["value"] = {"ok": False, "resets_at": None, "utilization": None, "error": "network down"}
    line, post = plan_kick.once(tpe(9, 30))
    assert "失敗" in line and post and "network down" in post
    assert plan_kick.once(tpe(9, 31)) is None                             # 3 分鐘內不再試
    line, post = plan_kick.once(tpe(9, 33))
    assert len(calls) == 2 and post is None                               # 再失敗：只記 log
    result["value"] = {"ok": True, "resets_at": tpe(14, 40).timestamp(), "utilization": 0.0}
    line, post = plan_kick.once(tpe(9, 36))
    assert len(calls) == 3 and "開了" in line and post is None
    assert plan_kick.once(tpe(9, 40)) is None


def test_kick_can_be_turned_off(kick, home):
    calls, _ = kick
    home["plan_window_kick"] = False
    assert plan_kick.once(tpe(9, 30)) is None and calls == []


def test_once_uses_owners_zone_by_default(kick, monkeypatch):
    calls, _ = kick
    monkeypatch.setattr(common, "owner_now", lambda: tpe(9, 30, 5))
    assert plan_kick.once() is not None and calls == [1]


# ---------------------------------------------------------------------------
# /tz、mbp 的 tz-set
# ---------------------------------------------------------------------------

def test_tz_text_says_where_and_when(kick):
    common.set_owner_tz("Asia/Taipei", "mbp")
    plan_kick.once(tpe(9, 30, 20))
    text = plan_kick.tz_text()
    assert "Asia/Taipei" in text and "mbp 回報" in text and "04:30–09:30" in text and "09:30 自動開" in text
    assert "上次開窗" in text and "✅" in text and "14:30" in text


def test_tz_text_without_any_zone(home):
    text = plan_kick.tz_text()
    assert "這台 mini 的時區" in text and "/tz" in text


def test_tz_reply_sets_and_refuses(home):
    assert "時區改成 **Asia/Taipei**" in hubd._tz_reply("Asia/Taipei")
    assert "本來就是" in hubd._tz_reply("Asia/Taipei")
    assert "不認得" in hubd._tz_reply("Taipei")
    assert "Asia/Taipei" in hubd._tz_reply("")


def test_tz_autocomplete():
    assert hubd.tz_choices("")[:2] == ["Asia/Taipei", "America/Los_Angeles"]
    assert "Asia/Tokyo" in hubd.tz_choices("toky") and len(hubd.tz_choices("a")) <= 25
    assert hubd.tz_choices("zzzz") == []


def test_mbp_tz_set_posts_only_when_it_changes(home, monkeypatch, capsys):
    posts = []
    monkeypatch.setattr(common, "discord_channel_named", lambda name: "123")
    monkeypatch.setattr(common, "discord_post", lambda text, ch=None, **k: posts.append((text, ch)))
    assert plan_kick.main(["tz-set", "Asia/Taipei", "--source", "mbp"]) == 0
    assert plan_kick.main(["tz-set", "Asia/Taipei", "--source", "mbp"]) == 0
    assert len(posts) == 1 and posts[0][1] == "123" and "Asia/Taipei" in posts[0][0]
    assert plan_kick.main(["tz-set", "Nope/Nowhere", "--source", "mbp"]) == 2
    assert plan_kick.main([]) == 2


def test_help_mentions_tz():
    assert "`/tz`" in usage.HELP
