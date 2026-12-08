"""hub/setup.py：Claude Code 設定從範本產生。hook 起不來＝放行，所以路徑一定要對、產生不了就不能開 session。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hub import common, setup


@pytest.mark.parametrize("name", setup.TARGETS)
def test_rendered_settings_point_every_guard_at_this_hub(name):
    data = setup.render(name)
    text = json.dumps(data, ensure_ascii=False)
    assert "{{HUB}}" not in text and "{{HOME}}" not in text
    commands = [h["command"] for b in data["hooks"]["PreToolUse"] for h in b["hooks"]]
    assert any(str(common.HUB_DIR / "hub" / "guard_secrets.py") in c for c in commands)
    if name == "session":
        assert any(str(common.HUB_DIR / "hub" / "guard_outbound.py") in c for c in commands)
    home_rules = [r for r in data["permissions"]["deny"] if ".config" in r]
    assert home_rules and all(r.startswith("Read(//") and str(Path.home()) in r for r in home_rules)   # 絕對路徑寫法


@pytest.mark.parametrize("name", setup.TARGETS)
def test_templates_carry_no_machine_specific_paths(name):
    raw = setup.template_path(name).read_text(encoding="utf-8")
    assert "/Users/" not in raw and "{{HUB}}" in raw


def test_project_guard_hooks_are_added_to_every_settings_file():
    # conftest 讓測試讀 projects.example.json，裡面宣告了一個 guard_hooks
    for name in setup.TARGETS:
        commands = [h["command"] for b in setup.render(name)["hooks"]["PreToolUse"] for h in b["hooks"]]
        assert any("guard_sql.py" in c for c in commands), name


def test_hub_path_with_spaces_is_quoted_in_hook_commands(monkeypatch, tmp_path):
    hub = tmp_path / "my hub"
    (hub / "session" / ".claude").mkdir(parents=True)
    (hub / "session" / ".claude" / "settings.template.json").write_text(
        setup.template_path("session").read_text(encoding="utf-8"))
    monkeypatch.setattr(common, "HUB_DIR", hub)
    data = setup.render("session")
    cmd = next(h["command"] for b in data["hooks"]["PreToolUse"] for h in b["hooks"] if "guard_secrets" in h["command"])
    import shlex
    assert shlex.split(cmd) == [f"{hub}/.venv/bin/python", f"{hub}/hub/guard_secrets.py"]   # shell 拆出來是完整路徑


def test_ensure_settings_writes_once_and_then_leaves_the_file_alone(monkeypatch, tmp_path):
    out = tmp_path / "settings.json"
    monkeypatch.setattr(setup, "settings_path", lambda name: out)
    assert setup.ensure_settings(("worker",)) == [out]
    assert setup.ensure_settings(("worker",)) == []                     # 內容一樣就不寫
    assert json.loads(out.read_text())["hooks"]["PreToolUse"]


def test_ensure_settings_fails_closed_without_a_usable_file(monkeypatch, tmp_path):
    monkeypatch.setattr(setup, "template_path", lambda name: tmp_path / "missing.json")
    monkeypatch.setattr(setup, "settings_path", lambda name: tmp_path / "settings.json")
    with pytest.raises(setup.SetupError):
        setup.ensure_settings(("worker",))
    (tmp_path / "settings.json").write_text(json.dumps({"hooks": {}}))   # 有檔案但沒有 guard：一樣不准
    with pytest.raises(setup.SetupError):
        setup.ensure_settings(("worker",))


def test_ensure_settings_keeps_a_good_existing_file_when_the_template_breaks(monkeypatch, tmp_path):
    good = tmp_path / "settings.json"
    monkeypatch.setattr(setup, "settings_path", lambda name: good)
    setup.ensure_settings(("worker",))
    monkeypatch.setattr(setup, "template_path", lambda name: tmp_path / "missing.json")
    assert setup.ensure_settings(("worker",)) == []                     # 沿用舊的，不擋


def test_a_project_guard_hook_that_cannot_run_blocks_sessions(monkeypatch, tmp_path):
    """範例照抄（/Users/you/… 不存在）＝hook 起不來＝放行：寧可不產生設定、不開 session，而且不能退回舊檔。"""
    real_example = common.HUB_DIR / "projects.example.json"
    assert json.loads(real_example.read_text())["example"]["guard_hooks"]
    good = tmp_path / "settings.json"
    monkeypatch.setattr(setup, "settings_path", lambda name: good)
    setup.ensure_settings(("worker",))                                   # 先有一份好的舊檔
    monkeypatch.setattr(common, "PROJECTS_FILE", real_example)
    assert setup.missing_paths(json.loads(real_example.read_text())["example"]["guard_hooks"][0]["command"])
    with pytest.raises(setup.ProjectHookError):
        setup.ensure_settings(("worker",))
