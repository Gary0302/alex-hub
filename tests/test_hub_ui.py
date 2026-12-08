"""2026-12-03 第一批：favicon、遙控器開新的 session、首頁 worker 收合、安全重載按鈕、看門狗、3 天自動收、log 標時間。"""
from __future__ import annotations

import http.client
import json
import re
import threading
import time
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from hub import common, dashboard, named, remote, supervisor, threads, workers


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()


def _req(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body, {"Host": f"127.0.0.1:{port}", **(headers or {})})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data, resp


def _post(port, path, payload, **extra):
    hdrs = {"Origin": f"http://127.0.0.1:{port}", "X-Alex-Remote": "1", "Content-Type": "application/json", **extra}
    return _req(port, "POST", path, json.dumps(payload).encode(), hdrs)


@pytest.fixture
def let_me_in(monkeypatch):
    monkeypatch.setattr(remote, "authorize", lambda peer, local: None)


# ---------------------------------------------------------------------------
# favicon
# ---------------------------------------------------------------------------

def test_favicons_are_same_origin_static_files(server):
    status, data, resp = _req(server, "GET", "/favicon.png")
    assert status == 200 and resp.getheader("Content-Type") == "image/png" and data.startswith(b"\x89PNG")
    status, data, resp = _req(server, "GET", "/favicon.svg")
    assert status == 200 and resp.getheader("Content-Type") == "image/svg+xml" and b"<svg" in data
    assert b"<script" not in data and b"href" not in data                        # 純圖形
    assert _req(server, "GET", "/favicon.png", headers={"Host": "evil.example"})[0] == 403


def test_dashboard_pages_point_at_the_hub_icon(server, monkeypatch, let_me_in):
    monkeypatch.setattr(dashboard, "logs_page", lambda show_all=False: "<section>x</section>")
    page = _req(server, "GET", "/logs")[1].decode()
    assert "href='/favicon.png'" in page


def test_healthz(server):
    assert _req(server, "GET", "/healthz")[:2] == (200, b"ok")


def test_alex_pane_is_no_longer_served_without_identity(server, monkeypatch):
    """Alex 的畫面改走遙控器（有 Tailscale 身分檢查）；/api/pane 只給看在跑的 worker。"""
    assert _req(server, "GET", "/api/pane")[0] == 403                      # mini 自己的程式：連問都不行
    monkeypatch.setattr(remote, "authorize", lambda peer, local: None)
    assert _req(server, "GET", "/api/pane")[0] == 404


# ---------------------------------------------------------------------------
# 第三批：儀表板每一頁都要身分（跟遙控器同一套）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [("GET", "/"), ("GET", "/sessions"), ("GET", "/session?p=x&id=y"),
                                         ("GET", "/logs"), ("GET", "/worker?name=x"), ("GET", "/api/pane?s=x"),
                                         ("POST", "/send"), ("POST", "/restart")])
def test_programs_on_the_mini_cannot_use_the_dashboard(server, monkeypatch, method, path):
    """連線來源是 127.0.0.1＝Alex／worker／具名 session 會走的路：讀不到別人的對話紀錄、不能往 Alex 送話、不能重開它。"""
    monkeypatch.setattr(dashboard.supervisor, "send", lambda *a, **k: pytest.fail("不能送"))
    monkeypatch.setattr(dashboard.supervisor, "stop", lambda *a, **k: pytest.fail("不能重開"))
    body = b"text=hi" if method == "POST" else None
    hdrs = {"Origin": f"http://127.0.0.1:{server}", "Content-Type": "application/x-www-form-urlencoded"}
    status, data, resp = _req(server, method, path, body, hdrs if method == "POST" else None)
    assert status == 403 and "mini" in data.decode()


def test_spoofed_tailscale_header_does_not_get_past_the_allow_list(server, monkeypatch, let_me_in):
    monkeypatch.setattr(common, "config", lambda: {"dashboard_allowed_logins": ["owner@example.com"]})
    monkeypatch.setattr(remote, "whois", lambda ip: "someone@else.com")
    status, data, _ = _req(server, "GET", "/logs", headers={"Tailscale-User-Login": "owner@example.com"})
    assert status == 403 and "dashboard_allowed_logins" in data.decode()


def test_send_needs_a_same_origin_browser_post(server, monkeypatch, let_me_in):
    sent = []
    monkeypatch.setattr(dashboard.supervisor, "send", lambda text, **k: sent.append(text))
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    assert _req(server, "POST", "/send", b"text=hi", form)[0] == 403                      # 沒帶 Origin：不是瀏覽器表單
    assert _req(server, "POST", "/send", b"text=hi", {**form, "Origin": "http://evil.example"})[0] == 403
    assert _req(server, "POST", "/send", b"text=hi", {**form, "Origin": f"http://127.0.0.1:{server}"})[0] == 303
    assert sent and sent[0].endswith("hi")


def test_dashboard_html_has_a_csp(server, monkeypatch, let_me_in):
    monkeypatch.setattr(dashboard, "logs_page", lambda show_all=False: "<section>x</section>")
    _, _, resp = _req(server, "GET", "/logs")
    csp = resp.getheader("Content-Security-Policy")
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "form-action 'self'" in csp
    assert resp.getheader("X-Content-Type-Options") == "nosniff"


# ---------------------------------------------------------------------------
# 遙控器：開新的 session
# ---------------------------------------------------------------------------

def test_rate_gate_survives_a_restart(tmp_path):
    f = tmp_path / "rate.json"
    remote.rate_gate("k", 20, 3, now=1000, path=f)
    with pytest.raises(remote.RateLimited):
        remote.rate_gate("k", 20, 3, now=1010, path=f)
    remote.rate_gate("other", 20, 3, now=1010, path=f)                       # 各算各的
    remote.rate_gate("k", 20, 3, now=1030, path=f)
    remote.rate_gate("k", 20, 3, now=1060, path=f)
    with pytest.raises(remote.RateLimited, match="一小時"):                  # 記在檔案：重開（新行程）也還在
        remote.rate_gate("k", 20, 3, now=1100, path=f)
    remote.rate_gate("k", 20, 3, now=1000 + 3601, path=f)                    # 一小時前的不算
    f.write_text("{broken")
    remote.rate_gate("k", 20, 3, now=9000, path=f)                           # 壞掉的檔案不能讓它永遠擋住


@pytest.fixture
def fresh_limits(monkeypatch, tmp_path):
    monkeypatch.setattr(remote, "RATE_FILE", tmp_path / "remote_rate.json")


def test_new_session_goes_through_the_same_checks_as_session_new(server, let_me_in, fresh_limits, monkeypatch):
    calls = []
    monkeypatch.setattr(named, "precheck", lambda name, cwd=None, created=False: calls.append(("pre", name, cwd)))
    monkeypatch.setattr(named, "resolve_dir", lambda spec: (Path("/Users/x/code") / spec, True))

    def fake_open(name, *, cwd=None, wait=True, starter="", **kw):
        calls.append(("open", name, cwd, wait))
        return {"name": name, "channel_id": "123", "cwd": str(cwd) if cwd else None}, False, False

    monkeypatch.setattr(named, "open_thread", fake_open)
    monkeypatch.setattr(named, "wait_ready", lambda tmux, timeout=45, trust=False: calls.append(("wait", tmux, trust)))
    status, data, _ = _post(server, "/remote/new", {"name": "Demo", "folder": "proj"})
    assert status == 200, data
    out = json.loads(data)
    assert out["s"] == "s-demo" and out["cwd"].endswith("proj")
    time.sleep(0.1)
    assert ("pre", "demo", None) in calls and ("pre", "demo", Path("/Users/x/code/proj")) in calls
    assert ("open", "demo", Path("/Users/x/code/proj"), False) in calls
    assert ("wait", "s-demo", True) in calls                               # owner 指定的資料夾：信任框可以替他答
    # 連按：被次數限制擋
    status, data, _ = _post(server, "/remote/new", {"name": "demo2", "folder": ""})
    assert status == 429


def test_new_session_refusal_is_shown(server, let_me_in, fresh_limits, monkeypatch):
    def full(name, cwd=None, created=False):
        raise named.SessionError("同時最多 10 個 session，先 `/session end` 一個")
    monkeypatch.setattr(named, "precheck", full)
    monkeypatch.setattr(named, "open_thread", lambda *a, **k: pytest.fail("擋下來就不能開討論串"))
    status, data, _ = _post(server, "/remote/new", {"name": "x", "folder": ""})
    assert status == 400 and "10 個" in data.decode()


def test_new_session_blank_name_gets_a_suggestion(monkeypatch):
    monkeypatch.setattr(named, "precheck", lambda *a, **k: None)
    monkeypatch.setattr(named, "open_thread",
                        lambda name, **kw: ({"name": name, "channel_id": "1"}, False, False))
    monkeypatch.setattr(named, "wait_ready", lambda *a, **k: True)
    out = remote.open_new("", "")
    assert named.NAME_RE.match(out["name"]) and out["name"].startswith("t")


@pytest.mark.parametrize("hdrs", [{"X-Alex-Remote": None}, {"Origin": "http://evil.example"},
                                  {"Content-Type": "text/plain"}])
def test_new_session_and_reload_refuse_cross_site(server, let_me_in, fresh_limits, monkeypatch, hdrs):
    monkeypatch.setattr(named, "open_thread", lambda *a, **k: pytest.fail("不能開"))
    monkeypatch.setattr(dashboard.hub_reload, "start_detached", lambda *a: pytest.fail("不能重載"))
    base = {"Origin": f"http://127.0.0.1:{server}", "X-Alex-Remote": "1", "Content-Type": "application/json"}
    base.update(hdrs)
    base = {k: v for k, v in base.items() if v is not None}
    for path in ("/remote/new", "/api/reload"):
        assert _req(server, "POST", path, b'{"name":"x"}', base)[0] == 403


# ---------------------------------------------------------------------------
# 安全重載按鈕
# ---------------------------------------------------------------------------

def test_reload_button_runs_detached_and_is_rate_limited(server, let_me_in, fresh_limits, monkeypatch):
    ran = []
    monkeypatch.setattr(dashboard.hub_reload, "start_detached", lambda alex, ch: ran.append((alex, ch)) or "🔄 reload 開始")
    status, data, _ = _post(server, "/api/reload", {"alex": True})
    assert status == 200 and "reload 開始" in data.decode() and ran == [(True, "")]
    assert _post(server, "/api/reload", {"alex": False})[0] == 429
    assert ran == [(True, "")]


def test_start_detached_runs_in_its_own_tmux(monkeypatch):
    from hub import reload as hub_reload
    ran = []

    class R:
        def __init__(self, rc):
            self.returncode, self.stderr = rc, ""

    monkeypatch.setattr(hub_reload.subprocess, "run", lambda argv, **kw: ran.append(argv) or R(1 if "has-session" in argv else 0))
    assert "Alex 頻道" in hub_reload.start_detached(False, "")
    assert ran[-1][1:5] == ["new-session", "-d", "-s", "hub-reload"]
    monkeypatch.setattr(hub_reload.subprocess, "run", lambda argv, **kw: R(0))
    assert hub_reload.start_detached(False, "") == "上一個 reload 還在跑"


def test_home_has_remote_link_and_reload_button_but_no_live_pane(monkeypatch):
    monkeypatch.setattr(supervisor, "status", lambda: {"channel": {"ok": True}, "screen": "ok", "alive": True, "pid": 1,
                                                        "uptime_min": 1, "restarts_30m": 0, "pane": "SECRET-PANE"})
    monkeypatch.setattr(common, "projects", lambda: {})
    monkeypatch.setattr(common, "recent_events", lambda n: [])
    monkeypatch.setattr(dashboard, "agent_state", lambda label: "running")
    monkeypatch.setattr(workers, "load", lambda: {})
    html = dashboard.overview()
    assert "SECRET-PANE" not in html and "即時畫面" not in html
    assert "/remote?s=alex" in html and "id=reload" in html and "innerHTML" not in html


# ---------------------------------------------------------------------------
# Worker 收合
# ---------------------------------------------------------------------------

def _w(name, state, started):
    return {"name": name, "state": state, "started_at": started, "issue": "1", "mode": "diagnose",
            "model": "m", "effort": "e", "repo": "o/r"}


def test_ended_workers_fold_into_closed_details(monkeypatch):
    reg = {"a": _w("diag-1-20261201", "running", 3), "b": _w("fix-2-20261201", "done", 2),
           "c": _w("diag-3-20261130", "timeout", 1)}
    running, ended = dashboard.split_workers(reg)
    assert [w["name"] for w in running] == ["diag-1-20261201"]
    assert [w["name"] for w in ended] == ["fix-2-20261201", "diag-3-20261130"]
    monkeypatch.setattr(workers, "load", lambda: reg)
    monkeypatch.setattr(workers, "usage_line", lambda w: "")
    html = dashboard.workers_section()
    top, _, folded = html.partition("<details>")
    assert "diag-1-20261201" in top and "fix-2" not in top
    assert "已結束 2 個" in folded and "<details open" not in html


def test_ended_worker_threads_are_hidden_after_three_days(monkeypatch):
    w = _w("diag-3-20261130", "timeout", 1)
    w["channel_id"] = "77"
    monkeypatch.setattr(named, "by_channel", lambda cid: None)
    monkeypatch.setattr(workers, "by_channel", lambda cid: w)
    assert threads.finished_reason("77", 2 * 86400) is None                 # 🔴 還沒解決：一兩天內不收
    assert "3 天" in threads.finished_reason("77", 3 * 86400 + 1)
    w["state"] = workers.RUNNING
    assert threads.finished_reason("77", 30 * 86400) is None                # 在跑的永遠不收


# ---------------------------------------------------------------------------
# 看門狗
# ---------------------------------------------------------------------------

def test_dashboard_watchdog_kicks_after_three_misses_and_not_too_often(monkeypatch):
    calls = []
    monkeypatch.setattr(supervisor, "_launchctl", lambda *argv: calls.append(argv) or 0)
    state = {}
    assert supervisor.watch_dashboard(state, 1000, ok=False) is None
    assert supervisor.watch_dashboard(state, 1060, ok=False) is None
    assert "重開了" in supervisor.watch_dashboard(state, 1120, ok=False)
    assert calls[-1][:2] == ("kickstart", "-k")
    assert supervisor.watch_dashboard(state, 1180, ok=False) is None        # 10 分鐘內不再動
    assert supervisor.watch_dashboard(state, 1240, ok=True) is None and "dashboard_fails" not in state


def test_dashboard_watchdog_reloads_a_job_that_was_booted_out(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.Path, "home", lambda: tmp_path)
    plist = tmp_path / "Library" / "LaunchAgents" / f"{supervisor.DASHBOARD_LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("x")
    calls = []
    monkeypatch.setattr(supervisor, "_launchctl", lambda *argv: calls.append(argv) or (1 if argv[0] == "print" else 0))
    state = {"dashboard_fails": 2}
    assert "載回去了" in supervisor.watch_dashboard(state, 5000, ok=False)
    assert calls[-1][0] == "bootstrap"


# ---------------------------------------------------------------------------
# 3 天沒動的具名 session 自動收
# ---------------------------------------------------------------------------

@pytest.fixture
def reg(monkeypatch, tmp_path):
    monkeypatch.setattr(named, "REGISTRY", tmp_path / "sessions.json")
    monkeypatch.setattr(named, "LOCK_FILE", tmp_path / "sessions.lock")
    monkeypatch.setattr(named.subprocess, "run", lambda *a, **k: type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    hidden = []
    monkeypatch.setattr(threads, "hide_ended", lambda name, channel_id=None: hidden.append(name))
    monkeypatch.setattr(threads, "waiting_on_owner", lambda tid: None)
    monkeypatch.setattr(supervisor, "pane_info", lambda name: None)
    monkeypatch.setattr(supervisor, "last_activity", lambda path: 0)
    return hidden


def _put(entries):
    with named._registry() as data:
        data.update(entries)


def test_stale_sessions_are_closed_but_kept_and_recent_ones_stay(reg, monkeypatch):
    now = 10 * 86400
    old = now - 4 * 86400
    _put({"old": {"name": "old", "state": "active", "session_id": "1", "channel_id": "11", "started_at": old},
          "kept": {"name": "kept", "state": "active", "session_id": "2", "channel_id": "12", "started_at": old, "keep": True},
          "new": {"name": "new", "state": "active", "session_id": "3", "channel_id": "13", "started_at": now - 3600}})
    state = {}
    assert supervisor.close_stale_sessions(state, now) == ["old"]
    data = named.load()
    assert data["old"]["state"] == named.ENDED and data["old"]["session_id"] == "1"   # 對話 id 留著：同名接回
    assert data["kept"]["state"] == "active" and data["new"]["state"] == "active"
    assert reg == ["old"]
    assert supervisor.close_stale_sessions(state, now + 60) == []           # 一小時一次


def test_stale_session_waiting_on_owner_is_not_closed(reg, monkeypatch):
    now = 10 * 86400
    _put({"old": {"name": "old", "state": "active", "session_id": "1", "channel_id": "11", "started_at": 0}})
    monkeypatch.setattr(threads, "waiting_on_owner", lambda tid: "審稿卡還沒按")
    assert supervisor.close_stale_sessions({}, now) == []
    assert named.load()["old"]["state"] == "active"


def test_stale_session_with_live_screen_activity_is_not_closed(reg, monkeypatch):
    now = 10 * 86400
    _put({"old": {"name": "old", "state": "active", "session_id": "1", "channel_id": "11", "started_at": 0}})
    monkeypatch.setattr(supervisor, "pane_info", lambda name: (123, now - 600))   # 畫面 10 分鐘前還在動
    assert supervisor.close_stale_sessions({}, now) == []


# ---------------------------------------------------------------------------
# log 標時間、只看最近
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=common.TZ_TAIPEI).timestamp()


@pytest.mark.parametrize("line,want", [
    ("[2026-12-03T06:22:48+08:00] remote 輸入", datetime(2026, 12, 3, 6, 22, 48, tzinfo=common.TZ_TAIPEI)),
    ("[hubd 2026-12-03T06:20:06+08:00] Discord 連上了", datetime(2026, 12, 3, 6, 20, 6, tzinfo=common.TZ_TAIPEI)),
    ("[11-24 17:26:00 台北] tick 失敗", datetime(2026, 11, 24, 17, 26, tzinfo=common.TZ_TAIPEI)),
    ("[12-31 23:00:00 台北] 去年的", datetime(2025, 12, 31, 23, 0, tzinfo=common.TZ_TAIPEI)),
    ("  File \"x.py\", line 3", None),
])
def test_line_time(line, want):
    got = dashboard.line_time(line, NOW)
    assert got == (want.timestamp() if want else None)


def test_old_errors_are_hidden_and_recent_ones_marked(tmp_path):
    f = tmp_path / "demo-autofix.log"
    f.write_text("\n".join([
        "  leftover from earlier",
        "[11-24 17:26:00 台北] tick 失敗：ConnectionTimeout",
        "Traceback (most recent call last):",
        "psycopg.errors.ConnectionTimeout: x",
        "[12-03 11:00:00 台北] tick ok",
        "[12-03 11:30:00 台北] tick 失敗：RuntimeError: gh 503",
        "Traceback (most recent call last):",
    ]), encoding="utf-8")
    html, n_err, last = dashboard.log_section(f, NOW, show_all=False)
    assert "ConnectionTimeout" not in html and "leftover" not in html       # 11-24 的舊錯誤不再掛著
    assert "tick ok" in html and n_err == 1
    assert "<span class=err>[12-03 11:30:00 台北] tick 失敗" in html
    assert "更早的 2 筆沒顯示" in html
    full, _, _ = dashboard.log_section(f, NOW, show_all=True)
    assert "ConnectionTimeout" in full and "<span class=err>[11-24" in full


def test_log_without_timestamps_is_shown_as_is(tmp_path):
    f = tmp_path / "x.log"
    f.write_text("hello\nworld\n", encoding="utf-8")
    html, n, _ = dashboard.log_section(f, NOW, show_all=False)
    assert "hello" in html and "沒有時間戳" in html and n == 0


def test_log_lines_are_escaped(tmp_path):
    f = tmp_path / "x.log"
    f.write_text("[2026-12-03T11:00:00+08:00] <script>alert(1)</script>\n", encoding="utf-8")
    html, _, _ = dashboard.log_section(f, NOW, show_all=False)
    assert "<script>" not in html and "&lt;script&gt;" in html


# ---------------------------------------------------------------------------
# projects.json（第二批：通用 hub 只透過 hub/projects.py 認專案）
# ---------------------------------------------------------------------------
from hub import projects as hub_projects  # noqa: E402

NEW_STYLE = {
    "shop": {"name": "店", "repo": "o/shop", "path": "/x/shop",
             "watcher": {"label": "app.shop.w", "state": "/tmp/shop-state.json", "log": "/tmp/shop.log"},
             "issues": {"label": "bug", "branch_prefix": "bot/"}, "merge": {"deploy_status": "Netlify"},
             "check": {"python": "/usr/bin/python3", "script": "projects/shop/check.py"}, "protected": True},
    "notes": {"name": "筆記", "path": "/x/notes", "guide": "projects/notes/GUIDE.md"},
}


@pytest.fixture
def new_style(monkeypatch):
    monkeypatch.setattr(common, "projects", lambda: {k: hub_projects.normalize(k, v) for k, v in NEW_STYLE.items()})


def test_new_style_capabilities(new_style):
    assert hub_projects.issue_repos() == {"o/shop"}                        # 只登記指引的專案沒有 issue 流程
    assert common.allowed_repos() == {"o/shop"}
    assert hub_projects.issue_label("o/shop") == "bug" and hub_projects.branch_prefix("o/shop") == "bot/"
    assert hub_projects.deploy_status("o/shop") == "Netlify"
    assert hub_projects.watcher_labels() == ["app.shop.w"]
    assert hub_projects.watcher_logs() == [Path("/tmp/shop.log")]
    assert hub_projects.checks() == {"shop": ("/usr/bin/python3", str(common.HUB_DIR / "projects/shop/check.py"))}
    assert hub_projects.protected_paths() == [Path("/x/shop")]             # notes 可以直接當 session 的工作目錄
    assert hub_projects.guide("notes") == common.HUB_DIR / "projects/notes/GUIDE.md"


def test_unknown_repo_still_gets_the_safe_defaults(new_style):
    assert hub_projects.branch_prefix("o/other") == "autofix/"
    assert hub_projects.deploy_status("o/other") is None
    assert hub_projects.feedback_plugin("o/other") is None


def test_empty_branch_prefix_never_means_every_branch(monkeypatch):
    monkeypatch.setattr(common, "projects", lambda: {"x": {"repo": "o/x", "issues": {"branch_prefix": "/"}}})
    assert hub_projects.branch_prefix("o/x") == "autofix/"


def test_legacy_flat_entries_keep_their_old_meaning(monkeypatch):
    monkeypatch.setattr(common, "projects", lambda: {"s": {"repo": "o/r", "path": "/x/s", "watcher_state": "/tmp/s.json"}})
    assert hub_projects.issue_repos() == {"o/r"} and hub_projects.protected_paths() == [Path("/x/s")]
    assert hub_projects.watcher_state_path(common.projects()["s"]) == Path("/tmp/s.json")


def test_feedback_plugin_only_loads_from_the_projects_package(monkeypatch):
    for bad in ("os", "subprocess", "projects..x", "projects.x;import os", "hub.common"):
        monkeypatch.setattr(common, "projects", lambda bad=bad: {"x": {"repo": "o/x", "feedback": {"plugin": bad}}})
        assert hub_projects.feedback_plugin("o/x") is None


def test_example_projects_json_describes_every_capability():
    """測試一律讀 projects.example.json（conftest 設 ALEX_HUB_PROJECTS）：範例要真的能載入。"""
    real = hub_projects.load()
    s = real["example"]
    assert s["repo"] == "your-org/your-app" and s["protected"]
    assert s["issues"] == {"label": "autofix", "branch_prefix": "autofix/"} and s["merge"]["deploy_status"] == "Vercel"
    assert s["watcher"]["label"] == "app.your-app.watcher"
    python, script = hub_projects.checks()["example"]
    assert Path(script).exists()


def test_merge_waits_for_the_projects_own_deploy_status(new_style, monkeypatch):
    from hub import merge
    seen = []
    monkeypatch.setattr(merge, "vercel_status", lambda repo, sha, context="Vercel": seen.append(context) or ("success", ""))
    assert merge.wait_deploy("o/shop", "abc") == "success" and seen == ["Netlify"]
    assert merge.wait_deploy("o/notes-has-no-repo", "abc") == "none"         # 沒登記部署：不等


def test_check_text_picks_the_only_project_and_refuses_unknown(new_style, monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    ran = []
    monkeypatch.setattr(hubd.subprocess, "run", lambda argv, **kw: ran.append(argv) or type("P", (), {"stdout": "OK", "stderr": ""})())
    assert hubd.check_text("") == "OK" and ran[-1][1].endswith("projects/shop/check.py")
    assert "沒有登記 check" in hubd.check_text("notes")


def test_example_feedback_plugin_is_declared_and_loads():
    plugin = hub_projects.feedback_plugin("your-org/your-app")
    assert plugin is not None and plugin.__name__ == "projects.example.feedback"
    assert "recent" in plugin.CONTEXT_KINDS and "reply_push" in plugin.PUSH_SCRIPT
    assert "feedback.id=7" in plugin.reply_brief({"issue": 7, "code": "abc123"})
    assert hub_projects.feedback_repos() == {"your-org/your-app"}


def test_event_channel_tool_list_comes_from_the_plugin():
    from hub import event_channel
    from projects.example import feedback as plugin
    assert event_channel.CONTEXT_KINDS == plugin.CONTEXT_KINDS
    tool = next(t for t in event_channel.REPLY_TOOLS if t["name"] == "user_context")
    assert tool["inputSchema"]["properties"]["kind"]["enum"] == list(plugin.CONTEXT_KINDS)


def test_feedback_for_a_project_without_the_plugin_is_refused(monkeypatch):
    hubd = pytest.importorskip("hub.hubd")
    monkeypatch.setattr(workers, "spawn", lambda *a, **k: pytest.fail("不能開 reply worker"))
    code, body = hubd.handle_feedback({"repo": "o/no-feedback", "feedback_id": 3, "code": "abc123",
                                       "identity": "Uxxxxabc123"})
    assert code == 400 and "回饋功能" in body["error"]


def test_guard_secrets_adds_project_secrets_and_ignores_a_broken_file(tmp_path):
    from hub import guard_secrets
    pj = tmp_path / "projects.json"
    pj.write_text(json.dumps({"x": {"secrets": ["~/.config/xproj/env", "", "a", "noslash"]}}))
    assert guard_secrets.project_fragments(pj) == (".config/xproj/env",)
    pj.write_text("{broken")
    assert guard_secrets.project_fragments(pj) == ()


def test_projects_cli_lists_guide_and_capabilities(capsys):
    assert hub_projects.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "example" in out and "GUIDE.md" in out and "watcher、issues、check、feedback" in out
    assert hub_projects.main(["check", "nope"]) == 2


def test_issue_workers_are_told_where_the_project_guide_is():
    entry = {"name": "diag-1-20261203", "repo": "your-org/your-app", "issue": 1, "mode": "diagnose"}
    assert "projects/example/GUIDE.md" in workers.prompt_for(entry)


def test_instruction_files_point_to_project_guides_and_carry_no_personal_setup():
    """專案細節只寫在各自的指引；開源版的說明不能有寫死的帳號、IP、家目錄。"""
    for rel in ("session/CLAUDE.md", "sessions/CLAUDE.md", "worker/CLAUDE.md", "worker/REPLY.md"):
        text = (common.HUB_DIR / rel).read_text(encoding="utf-8")
        if rel != "worker/REPLY.md":
            assert "projects.py list" in text or "GUIDE.md" in text, rel
        assert not re.search(r"<@\d{15,}>|/Users/[a-z]|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+", text), rel


def test_broken_feedback_plugin_is_disabled_not_raised(monkeypatch):
    import importlib
    monkeypatch.setattr(common, "projects", lambda: {"x": {"repo": "o/x", "feedback": {"plugin": "projects.x.feedback"}}})

    def boom(name):
        raise SyntaxError("bad plugin")
    monkeypatch.setattr(importlib, "import_module", boom)
    assert hub_projects.feedback_plugin("o/x") is None
    assert hub_projects.feedback_repos() == set()


# ---------------------------------------------------------------------------
# 第三批：對外監聽巡檢
# ---------------------------------------------------------------------------
LSOF = "\n".join(["p94074", "cPython", "n*:8000", "p841", "cPython", "n127.0.0.1:8877", "p2466", "cPython",
                  "n100.101.1.10:8877", "p430", "cControlCe", "n*:5000", "p77", "cnode", "n[::]:3000",
                  "p78", "cnode", "n[::1]:3001", "p79", "cnode", "n192.168.1.5:3002"])


def test_parse_and_flag_exposed_listeners():
    found = supervisor.exposed(supervisor.parse_listeners(LSOF), {"100.101.1.10"})
    assert [(x["pid"], x["addr"], x["port"]) for x in found] == [(94074, "*", "8000"), (77, "::", "3000"),
                                                                  (79, "192.168.1.5", "3002")]


def test_listener_audit_speaks_once_per_pid_and_port(monkeypatch):
    state = {}
    first = supervisor.watch_listeners(state, 0, lsof_out=LSOF, ts_ips={"100.101.1.10"})
    assert "pid 94074" in first and "`*:8000`" in first and "pid 841" not in first
    assert supervisor.watch_listeners(state, 1, lsof_out=LSOF, ts_ips={"100.101.1.10"}) is None
    gone = "\n".join(LSOF.splitlines()[:3])                               # 其他的關了
    assert supervisor.watch_listeners(state, 2, lsof_out=gone, ts_ips=set()) is None
    assert "pid 77" in supervisor.watch_listeners(state, 3, lsof_out=LSOF, ts_ips={"100.101.1.10"})


def test_instructions_tell_agents_to_bind_previews_locally():
    for rel in ("session/CLAUDE.md", "sessions/CLAUDE.md", "worker/CLAUDE.md"):
        assert "只能綁 127.0.0.1 或 Tailscale IP" in (common.HUB_DIR / rel).read_text(encoding="utf-8"), rel


def test_shipped_defaults_never_act_on_their_own():
    """開源版裝起來不會自己 merge、不會自己花用量開額度窗：要 owner 在 config.json 明確打開。
    conftest 為了測功能把 DEFAULTS 蓋成開著，所以這裡直接讀原始碼裡的字面值。"""
    import ast
    tree = ast.parse((common.HUB_DIR / "hub" / "common.py").read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "DEFAULTS")
    shipped = ast.literal_eval(node.value)
    assert shipped["auto_merge_after_min"] == 0
    assert shipped["plan_window_kick"] is False
    assert shipped["plan_window_anchor"] == ""
    assert shipped["auto_user_reply"] is False
