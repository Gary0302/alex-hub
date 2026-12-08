"""issue 做完之後怎麼收（hub/issues.py，owner 2026-12-03）：面板分類、舊單清單、按鈕、沒報告的 worker 補標 failed。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from hub import common, issues, status, supervisor, workers

REPO = "your-org/your-app"
T0 = 1_796_000_000.0
DAY = 86400


def _row(n, *labels, updated=None):
    when = datetime.fromtimestamp(updated if updated is not None else T0 - 10 * DAY, timezone.utc)
    return {"number": n, "labels": [{"name": "autofix"}, *({"name": x} for x in labels)],
            "url": f"https://github.com/{REPO}/issues/{n}", "updatedAt": when.isoformat().replace("+00:00", "Z")}


def _w(name, n, **over):
    base = {"name": name, "repo": REPO, "issue": n, "mode": "diagnose", "state": "done",
            "started_at": T0 - 5 * DAY, "ended_at": T0 - 5 * DAY + 600}
    base.update(over)
    return base


@pytest.fixture
def proj(monkeypatch):
    monkeypatch.setattr(common, "projects", lambda: {"demo": {"name": "示範", "repo": REPO, "issues": {}}})


# ---------------------------------------------------------------------------
# 分類
# ---------------------------------------------------------------------------

def test_reports_are_told_apart_and_age_from_the_report_not_github_updates():
    """以前「沒壞」「要修」都是「有報告」；GitHub 的 updatedAt 會被「還在發生」的留言刷新，不能拿來算放多久。"""
    fresh_github = T0 - 600                              # 剛有人留言「還在發生」
    ok = issues.classify(_row(405, common.LABEL_DONE, updated=fresh_github),
                         _w("a", 405, outcome="no_action", reported_at=T0 - 2 * DAY), T0)
    assert (ok["state"], ok["level"], ok["old"]) == ("沒壞", "ok", True)          # 沒壞放 1 天就收
    fix = issues.classify(_row(408, common.LABEL_DONE), _w("b", 408, outcome="diagnosed", reported_at=T0 - 2 * DAY), T0)
    assert (fix["state"], fix["old"]) == ("要修，等你 /fix", False)              # 要修放 3 天
    merged = issues.classify(_row(9, common.LABEL_DONE), _w("c", 9, outcome="fixed", reported_at=T0 - DAY), T0)
    assert merged["state"].startswith("修好了")
    stuck = issues.classify(_row(7, common.LABEL_FAILED), None, T0)              # watcher 標的、hub 沒紀錄：看 GitHub 時間
    assert (stuck["state"], stuck["level"], stuck["old"]) == ("卡住", "bad", True)
    unknown = issues.classify(_row(6, common.LABEL_DONE, updated=T0 - 3600), None, T0)   # Alex 處理的（沒有 worker）
    assert (unknown["state"], unknown["old"]) == ("有報告", False)


def test_queued_and_running_never_count_as_old():
    for label, state in ((common.LABEL_RUNNING, "處理中"), (common.LABEL_SENT, "排隊"), (None, "排隊")):
        item = issues.classify(_row(1, *([label] if label else []), updated=T0 - 30 * DAY), None, T0)
        assert item["state"] == state and not item["old"] and not item["decide"]


def test_a_followup_report_does_not_count_without_reported_at():
    w = _w("a", 405, outcome="no_action")                      # outcome 沒有 reported_at：不採信
    assert issues.classify(_row(405, common.LABEL_DONE), w, T0)["state"] == "有報告"


# ---------------------------------------------------------------------------
# 面板
# ---------------------------------------------------------------------------

def _panel_text(items, failures=0):
    data = {"services": {"supervisor_at": T0, "channel_ok": True, "dashboard": True, "patrol_min": 10,
                         "watchers": [{"name": "示範", "last_ok": T0 - 120, "failures": failures}],
                         "patrols": [{"name": "示範", "items": [["site", "🟢", "網站 200"]], "ok_at": T0 - 60,
                                      "offline_at": None, "broken": False}],
                         "hubd": True, "discord": True},
            "host": {"error": "x"}, "sessions": {"error": "x"}, "issues": [{"name": "示範", "items": items}]}
    return status.as_text(status.render(data, T0))


def test_panel_links_github_and_folds_old_reports():
    reg = {"a": _w("a", 405, outcome="no_action", reported_at=T0 - 2 * DAY, channel_id="111"),
           "b": _w("b", 495, outcome="diagnosed", reported_at=T0 - 3600, channel_id="222")}
    items = issues.panel([_row(495, common.LABEL_DONE), _row(405, common.LABEL_DONE),
                          _row(408, common.LABEL_FAILED)], REPO, reg, T0)
    text = _panel_text(items)
    assert f"🟡 | [#495](https://github.com/{REPO}/issues/495) 要修，等你 /fix — <#222>" in text
    assert "#405 沒壞" not in text and "#408 卡住" not in text                       # 舊的不各占一列
    assert (f"🟡 | 2 張舊單等你決定 — [#405](https://github.com/{REPO}/issues/405)、"
            f"[#408](https://github.com/{REPO}/issues/408)（每天的清單有按鈕）") in text


def test_hidden_threads_are_not_linked(monkeypatch, proj):
    """藏起來的討論串 <#id> 在 Discord 是 unknown：只附還開著的。"""
    reg = {"a": _w("a", 495, outcome="diagnosed", reported_at=T0 - 3600, channel_id="222"),
           "b": _w("b", 496, outcome="diagnosed", reported_at=T0 - 3600, channel_id="333")}
    monkeypatch.setattr(workers, "load", lambda: reg)
    monkeypatch.setattr(issues, "open_issues", lambda repo: [_row(495, common.LABEL_DONE), _row(496, common.LABEL_DONE)])
    monkeypatch.setattr(status.time, "time", lambda: T0)
    status._issues_cache.clear()
    issues._thread_cache.clear()
    meta = {"222": {"thread_metadata": {"archived": True}}, "333": {"thread_metadata": {"archived": False}}}
    monkeypatch.setattr(common, "discord_api", lambda method, path, body=None: meta.get(path.rsplit("/", 1)[-1]))
    got = {i["number"]: i["thread"] for i in status.issues()[0]["items"]}
    assert got == {495: None, 496: "333"}


def test_one_watcher_blip_does_not_turn_the_panel_yellow():
    assert "🟢 | 示範 watcher" in _panel_text([], failures=1)
    assert "🟡 | 示範 watcher" in _panel_text([], failures=supervisor.WATCHER_WARN_FAILURES)


# ---------------------------------------------------------------------------
# 每天的清單
# ---------------------------------------------------------------------------

def test_digest_lists_old_ones_skips_snoozed_and_busy():
    items = [issues.classify(_row(n, common.LABEL_DONE, updated=T0 - d * DAY), None, T0)
             for n, d in ((405, 30), (408, 5), (411, 10), (495, 1))]
    due = issues.due_for_digest(items, {"411": T0 + DAY}, busy={408}, now=T0)
    assert [i["number"] for i in due] == [405]                    # 411 晚點再問、408 有 worker、495 還新
    assert issues.due_for_digest(items, {"411": T0 - 1}, busy=set(), now=T0)[1]["number"] == 411   # 到期了再列


def test_digest_text_and_buttons():
    items = [issues.classify(_row(n, common.LABEL_FAILED, updated=T0 - 9 * DAY), None, T0) for n in range(1, 8)]
    text, comps = issues.digest("demo", "示範", items, T0, "<@owner>")
    assert text.startswith("<@owner> **示範 還開著的舊單**（7 張）") and "還有 2 張" in text and "放了 9 天" in text
    assert len(comps) == issues.DIGEST_MAX and all(len(r["components"]) == 4 for r in comps)
    ids = [c["custom_id"] for r in comps for c in r["components"]]
    assert ids[:4] == ["hub:iss:close:demo:1:f0", "hub:iss:drop:demo:1:f0", "hub:iss:rerun:demo:1:f0",
                       "hub:iss:snooze:demo:1:f0"]
    assert all(len(i) <= 100 for i in ids)
    assert issues.parse_button("hub:iss:drop:demo:405:d1796000000") == ("drop", "demo", 405, "d1796000000")
    assert issues.parse_button("hub:iss:drop:demo:405") is None                   # 沒綁輪次的不認
    assert issues.parse_button("hub:iss:merge:demo:405:d1") is None
    after = issues.buttons_after(ids, "demo", 1)
    assert len(after) == 4 and "hub:iss:close:demo:1:" not in json.dumps(after)
    assert "hub:iss:close:demo:2:f0" in json.dumps(after)
    assert issues.digest("demo", "示範", [], T0) is None


def test_issue_digest_runs_once_a_day(monkeypatch):
    sent = []
    monkeypatch.setattr(common, "setting", lambda k: 10 if k == "session_digest_hour" else None)
    monkeypatch.setattr(issues, "send_digest", lambda now: sent.append(now) or True)
    at = datetime(2026, 12, 3, 10, 5, tzinfo=common.TZ_TAIPEI).timestamp()
    state: dict = {}
    assert not supervisor.issue_digest(state, at - 3600)             # 還沒到 10 點
    assert supervisor.issue_digest(state, at) and not supervisor.issue_digest(state, at + 60)
    assert len(sent) == 1


# ---------------------------------------------------------------------------
# 按鈕做的事
# ---------------------------------------------------------------------------

@pytest.fixture
def gh(monkeypatch, tmp_path, proj):
    calls = []
    state = {"state": "OPEN", "labels": [{"name": "autofix"}, {"name": common.LABEL_DONE}]}
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(common, "gh_issue", lambda repo, n, **kw: dict(state))
    monkeypatch.setattr(common, "run", lambda argv, **kw: calls.append(argv) or "")
    monkeypatch.setattr(workers, "load", lambda: {})
    return calls, state


def test_close_and_drop_use_the_right_reason(gh):
    calls, _ = gh
    assert issues.act("demo", 445, "close", "d0", T0) == "#445 關掉了"
    assert calls[-1][:4] == ["gh", "issue", "close", "445"] and "completed" in calls[-1]
    assert issues.act("demo", 405, "drop", "d0", T0) == "#405 關成不再追"
    assert "not planned" in calls[-1]


def test_rerun_removes_the_state_label(gh):
    calls, _ = gh
    assert "重新排隊" in issues.act("demo", 408, "rerun", "d0", T0)
    edit = next(c for c in calls if c[:3] == ["gh", "issue", "edit"])
    assert edit[edit.index("--remove-label") + 1] == common.LABEL_DONE and "--add-label" not in edit


def test_buttons_do_nothing_to_closed_or_busy_issues_or_unknown_projects(gh):
    calls, state = gh
    state["state"] = "CLOSED"
    assert "已經關了" in issues.act("demo", 445, "close", "d0", T0)
    state.update(state="OPEN", labels=[{"name": common.LABEL_RUNNING}])
    assert "有 worker" in issues.act("demo", 445, "drop", "d0", T0)
    assert "不認得" in issues.act("evil", 1, "close", "d0", T0)
    assert calls == []


def test_old_buttons_do_not_touch_a_newer_round(gh, monkeypatch):
    """資安審查第 1 輪：清單發出後單被重開、重查過，舊的「不再追」不能把新一輪關成 not planned。"""
    calls, state = gh
    monkeypatch.setattr(workers, "load", lambda: {"new": _w("new", 405, started_at=T0 - 600)})
    assert "新動靜" in issues.act("demo", 405, "drop", "d0", T0)                 # 清單那時還沒有這個 worker
    state["labels"] = [{"name": common.LABEL_FAILED}]
    assert "新動靜" in issues.act("demo", 405, "close", f"d{int(T0 - 600)}", T0)   # 標籤換了
    state["labels"] = []                                                              # 重開了、在排隊
    assert "新動靜" in issues.act("demo", 405, "snooze", "d0", T0)
    assert calls == []
    state["labels"] = [{"name": common.LABEL_DONE}]
    assert issues.act("demo", 405, "close", f"d{int(T0 - 600)}", T0) == "#405 關掉了"


def test_snooze_is_remembered_per_repo(gh):
    calls, _ = gh
    assert issues.act("demo", 411, "snooze", "d0", T0) == "#411 7 天後再問"
    assert issues.snoozed_for(REPO) == {"411": T0 + issues.SNOOZE_S} and calls == []


# ---------------------------------------------------------------------------
# worker 沒報告就收掉 → 當下標 failed
# ---------------------------------------------------------------------------

def test_unreported_picks_recent_issue_workers_only():
    reg = {"stalled": _w("stalled", 408, state="stalled", ended_at=T0 - 60),
           "done": _w("done", 409, state="done", ended_at=T0 - 60),
           "synced": _w("synced", 410, state="timeout", ended_at=T0 - 60, label_synced=T0 - 60),
           "resumed-again": _w("resumed-again", 414, state="timeout", ended_at=T0 - 30, label_synced=T0 - 3600),
           "ancient": _w("ancient", 411, state="timeout", ended_at=T0 - 3 * DAY),
           "fb": _w("fb", 412, state="exited", ended_at=T0 - 60, mode="reply"),
           "again": _w("again", 413, state="exited", ended_at=T0 - 60),
           "again-now": _w("again-now", 413, state=workers.RUNNING, ended_at=None)}
    assert [w["name"] for w in issues.unreported(reg, T0)] == ["stalled", "resumed-again"]   # 接回再收掉＝新一輪
    reg["fix"] = _w("fix", 408, mode="fix", state="done", started_at=T0 - 30)       # 收掉之後才開的 worker
    assert "stalled" not in [w["name"] for w in issues.unreported(reg, T0)]


def _registry(monkeypatch, tmp_path, rows):
    monkeypatch.setattr(common, "WORKERS_FILE", tmp_path / "workers.json")
    monkeypatch.setattr(workers, "LOCK_FILE", tmp_path / "workers.lock")
    common.WORKERS_FILE.write_text(json.dumps(rows))


def test_stalled_worker_marks_github_failed_right_away(monkeypatch, tmp_path, proj):
    """11-28 #408：worker 停太久被收掉，GitHub 還是 running 兩小時、佇列卡住、留言說 session 掛了。"""
    _registry(monkeypatch, tmp_path, {"diag-408": _w("diag-408", 408, state="stalled", ended_at=T0 - 60)})
    calls = []
    monkeypatch.setattr(common, "gh_issue", lambda repo, n, **kw: {"state": "OPEN", "labels": [
        {"name": "autofix"}, {"name": common.LABEL_RUNNING}]})
    monkeypatch.setattr(common, "run", lambda argv, **kw: calls.append(argv) or "")
    logs = issues.mark_unreported_failed(T0)
    assert logs and "標成 failed" in logs[0]
    edit, comment = calls
    assert edit[:3] == ["gh", "issue", "edit"] and common.LABEL_FAILED in edit and common.LABEL_RUNNING in edit
    assert comment[:3] == ["gh", "issue", "comment"] and "停太久沒報告" in comment[-1]
    assert workers.load()["diag-408"]["label_synced"] == T0 - 60
    assert issues.mark_unreported_failed(T0 + 60) == [] and len(calls) == 2           # 只做一次


def test_labels_that_moved_on_are_left_alone(monkeypatch, tmp_path, proj):
    _registry(monkeypatch, tmp_path, {"w": _w("w", 408, state="timeout", ended_at=T0 - 60)})
    calls = []
    monkeypatch.setattr(common, "gh_issue", lambda repo, n, **kw: {"state": "OPEN", "labels": [{"name": common.LABEL_DONE}]})
    monkeypatch.setattr(common, "run", lambda argv, **kw: calls.append(argv) or "")
    assert issues.mark_unreported_failed(T0) == [] and calls == []
    assert workers.load()["w"]["label_synced"] == T0 - 60


def test_gh_failure_is_retried_next_minute(monkeypatch, tmp_path, proj):
    _registry(monkeypatch, tmp_path, {"w": _w("w", 408, state="exited", ended_at=T0 - 60)})

    def boom(repo, n, **kw):
        raise RuntimeError("gh issue view 失敗：HTTP 503")
    monkeypatch.setattr(common, "gh_issue", boom)
    logs = issues.mark_unreported_failed(T0)
    assert "下一分鐘再試" in logs[0] and not workers.load()["w"].get("label_synced")


def test_a_worker_registered_after_the_snapshot_is_left_alone(monkeypatch, tmp_path, proj):
    """資安審查第 1 輪 S2：owner 剛好 /fix，新 worker 在快照之後才登記：鎖裡重讀看得到它，不動 GitHub。"""
    _registry(monkeypatch, tmp_path, {"diag-408": _w("diag-408", 408, state="stalled", ended_at=T0 - 60)})
    calls = []
    real_load = workers.load
    snapshots = iter([real_load()])

    def load():
        try:
            return next(snapshots)
        except StopIteration:
            rows = real_load()
            rows["fix-408"] = _w("fix-408", 408, mode="fix", state=workers.RUNNING, started_at=T0 - 5)
            return rows
    monkeypatch.setattr(workers, "load", load)
    monkeypatch.setattr(common, "gh_issue", lambda repo, n, **kw: calls.append("view") or {
        "state": "OPEN", "labels": [{"name": common.LABEL_RUNNING}]})
    monkeypatch.setattr(common, "run", lambda argv, **kw: calls.append(argv) or "")
    assert issues.mark_unreported_failed(T0) == [] and calls == []


def test_claim_and_backfill_share_a_lock(monkeypatch, tmp_path, proj):
    """資安審查第 2 輪 S2：claim_issue 正在標 running 時，補標不能插進來。"""
    _registry(monkeypatch, tmp_path, {"diag-408": _w("diag-408", 408, state="stalled", ended_at=T0 - 60)})
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(issues, "LOCK_WAIT_S", 0)
    calls = []
    monkeypatch.setattr(common, "gh_issue", lambda repo, n, **kw: calls.append("view") or {
        "state": "OPEN", "labels": [{"name": common.LABEL_RUNNING}]})
    monkeypatch.setattr(common, "run", lambda argv, **kw: calls.append(argv) or "")
    with issues.issue_lock(REPO, 408, wait_s=0) as got:          # claim_issue 拿著
        assert got
        assert issues.mark_unreported_failed(T0) == [] and calls == []
    assert not workers.load()["diag-408"].get("label_synced")     # 下一分鐘再看
    assert issues.mark_unreported_failed(T0) and calls[0] == "view"


def test_claim_issue_takes_the_issue_lock(monkeypatch, tmp_path):
    from hub import event_channel
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(event_channel, "_check_repo", lambda repo: None)
    held = []

    def view(repo, n, **kw):
        with issues.issue_lock(repo, n, wait_s=0) as free:
            held.append(not free)
        return {"labels": [], "comments": []}
    monkeypatch.setattr(common, "gh_issue", view)
    monkeypatch.setattr(common, "gh_set_labels", lambda *a, **kw: None)
    event_channel.tool_claim_issue(REPO, 408)
    assert held == [True]


def test_round_changes_when_the_same_worker_reports_again():
    w = _w("a", 405, outcome="no_action", reported_at=T0 - 2 * DAY)
    before = issues.round_key({common.LABEL_DONE}, w)
    w.update(resumed_at=T0 - DAY, reported_at=T0 - DAY + 60)
    assert issues.round_key({common.LABEL_DONE}, w) != before
    assert issues.round_key(set(), w) == ""


def test_sync_mark_belongs_to_the_round_it_checked(monkeypatch, tmp_path, proj):
    """查 GitHub 的時候同一個 worker 被接回又收掉：記號不能蓋到新的一輪上。"""
    _registry(monkeypatch, tmp_path, {"w": _w("w", 408, state="timeout", ended_at=T0 - 60)})

    def view(repo, n, **kw):
        rows = json.loads(common.WORKERS_FILE.read_text())
        rows["w"].update(ended_at=T0 - 1)
        common.WORKERS_FILE.write_text(json.dumps(rows))
        return {"state": "OPEN", "labels": [{"name": common.LABEL_DONE}]}
    monkeypatch.setattr(common, "gh_issue", view)
    issues.mark_unreported_failed(T0)
    assert not workers.load()["w"].get("label_synced")


def test_panel_looks_up_only_a_few_threads_per_round(monkeypatch, proj):
    rows = [_row(n, common.LABEL_DONE) for n in range(1, 9)]
    reg = {str(n): _w(str(n), n, outcome="diagnosed", reported_at=T0 - 60, channel_id=f"{n}00") for n in range(1, 9)}
    monkeypatch.setattr(workers, "load", lambda: reg)
    monkeypatch.setattr(issues, "open_issues", lambda repo: rows)
    monkeypatch.setattr(status.time, "time", lambda: T0)
    status._issues_cache.clear()
    issues._thread_cache.clear()
    asked = []
    monkeypatch.setattr(common, "discord_api", lambda method, path, body=None: asked.append(path) or
                        {"thread_metadata": {"archived": False}})
    items = status.issues()[0]["items"]
    assert len(asked) == status.THREAD_LOOKUPS_PER_ROUND
    assert sum(1 for i in items if i["thread"]) == status.THREAD_LOOKUPS_PER_ROUND
    status.issues()                                                                  # 下一輪查剩下的
    assert len(asked) == 8


def test_claim_refuses_to_write_without_the_lock(monkeypatch, tmp_path):
    """資安審查第 3 輪：等不到鎖就不寫，不然補標那邊慢慢完成的 edit 會把新一輪的 running 蓋成 failed。"""
    from hub import event_channel
    monkeypatch.setattr(common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(issues, "CLAIM_LOCK_WAIT_S", 0)
    monkeypatch.setattr(event_channel, "_check_repo", lambda repo: None)
    wrote = []
    monkeypatch.setattr(common, "gh_set_labels", lambda *a, **kw: wrote.append(a))
    with issues.issue_lock(REPO, 408, wait_s=0):
        with pytest.raises(RuntimeError, match="再呼叫一次 claim_issue"):
            event_channel.tool_claim_issue(REPO, 408)
    assert wrote == []


def test_backfill_holds_the_lock_far_shorter_than_claim_waits(monkeypatch, tmp_path, proj):
    _registry(monkeypatch, tmp_path, {"w": _w("w", 408, state="stalled", ended_at=T0 - 60)})
    timeouts = []
    monkeypatch.setattr(common, "gh_issue", lambda repo, n, **kw: timeouts.append(kw.get("timeout")) or {
        "state": "OPEN", "labels": [{"name": common.LABEL_RUNNING}]})
    monkeypatch.setattr(common, "gh_set_labels", lambda *a, **kw: timeouts.append(kw.get("timeout")))
    monkeypatch.setattr(common, "run", lambda argv, **kw: "")
    issues.mark_unreported_failed(T0)
    assert timeouts == [issues.LOCKED_GH_TIMEOUT_S] * 2
    assert sum(timeouts) + 5 < issues.CLAIM_LOCK_WAIT_S
