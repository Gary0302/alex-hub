"""全部測試共用：不看這台機器的真實狀況、不碰真的 Discord 和 ~/.config（要測的測試自己再蓋掉）。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

# 狀態檔一律放暫存資料夾：有些路徑（named.REGISTRY…）是 import 時就算好的，個別測試只換 common.STATE_DIR
# 擋不住，以前 bin/reload 每次跑測試都會讀改寫真的 ~/.config/alex-hub/sessions.json（2026-11-20 審查）。
# 一定要在 import hub 之前設。
os.environ.setdefault("ALEX_HUB_STATE", tempfile.mkdtemp(prefix="alex-hub-test-"))
# 專案清單一律用 repo 裡的範例（你自己的 projects.json 是 gitignore 的，測試不能依賴它）。
# 範例的 guard_hooks 指到 /Users/you/…（不存在，hub/setup.py 會拒絕產生設定），所以用一份副本、hook 換成真的暫存檔
def _example_projects_for_tests() -> str:
    import json
    import sys
    example = json.loads((Path(__file__).resolve().parent.parent / "projects.example.json").read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="alex-hub-projects-"))
    (tmp / "guard_sql.py").write_text("import sys; sys.exit(0)\n")
    for proj in example.values():
        for hook in proj.get("guard_hooks", []):
            hook["command"] = f"{sys.executable} {tmp / 'guard_sql.py'}"
    (tmp / "projects.json").write_text(json.dumps(example, ensure_ascii=False))
    return str(tmp / "projects.json")


os.environ.setdefault("ALEX_HUB_PROJECTS", _example_projects_for_tests())

from hub import named  # noqa: E402

REAL_STRIKE_DIGEST = named.strike_digest
REAL_REMEMBER_DIGEST = named.remember_digest


@pytest.fixture(autouse=True)
def _plenty_of_room(monkeypatch):
    monkeypatch.setattr(named, "_free_mem_pct", lambda: 80)
    monkeypatch.setattr(named, "_free_disk_gb", lambda: 100.0)


@pytest.fixture(autouse=True)
def _no_real_discord(monkeypatch):
    """沒有 bot token＝common.discord_api 一律回 None：測試漏 patch 也打不到真的 Discord。"""
    from hub import common
    monkeypatch.setattr(common, "_discord_token", lambda: "")


@pytest.fixture(autouse=True)
def _no_quiet_hours_or_kills(monkeypatch):
    """安靜時段看真的時鐘：不擋的話 04:30–09:30 跑測試，handle_event 的測試全會變 503（2026-11-22）。
    supervisor 收 Discord plugin 用 SIGTERM：測試裡的假 pid 可能剛好是這台的真行程，一律不送。
    plan_kick.run 會真的跑 claude。要測的測試自己再蓋掉（test_quiet_hours.py 在 import 時先拿了真的 quiet_until）。"""
    from hub import common, plan_kick, supervisor
    monkeypatch.setattr(common, "quiet_until", lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "_terminate", lambda pid: True)
    monkeypatch.setattr(supervisor, "_lsof", lambda: "")                 # 對外監聽巡檢不看這台真的 port
    monkeypatch.setattr(supervisor, "dashboard_ok", lambda: True)         # 看門狗不打真的儀表板
    monkeypatch.setattr(plan_kick, "run", lambda: pytest.fail("測試不能真的跑 claude 開額度窗"))


@pytest.fixture(autouse=True)
def _no_real_digest(monkeypatch):
    monkeypatch.setattr(named, "strike_digest", lambda name, note: False)
    monkeypatch.setattr(named, "remember_digest", lambda channel_id, message_id: None)


# 出貨的預設值把三個「會自己動手」的功能關掉（自動 merge、自動開額度窗、安靜時段），要用的人在 config.json 打開。
# 測試要驗的是這些功能**開著時**的行為，所以一律照原作者實際在用的數值跑；關掉的路徑各自有測試（config 明確給 0／False）。
FEATURES_ON = {"auto_merge_after_min": 10, "plan_window_kick": True, "plan_window_anchor": "09:30"}


@pytest.fixture(autouse=True)
def _features_on_in_tests(monkeypatch):
    from hub import common
    for key, value in FEATURES_ON.items():
        monkeypatch.setitem(common.DEFAULTS, key, value)


@pytest.fixture(autouse=True)
def _settings_go_to_tmp(monkeypatch, tmp_path):
    """named.launch／workers.launch 會先產生 Claude Code 設定（hub/setup.py）：測試不能寫進 repo 的資料夾。"""
    from hub import setup
    monkeypatch.setattr(setup, "settings_path", lambda name: tmp_path / f"{name}-settings.json")
