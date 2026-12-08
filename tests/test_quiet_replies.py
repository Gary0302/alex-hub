"""owner 2026-11-22：省用量。回覆 session 請求不叫醒 Alex（plugin 補丁＋沒人收到的提醒）、Alex 自動壓縮、
壓縮完 context 要報壓縮後的數字。不碰 tmux、不碰 Discord。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB))

from hub import claude_state, common, hubd, notify_cli, plugin_patch, session_ctl, status  # noqa: E402

NOW = 1795400000.0
GATE_TAIL = plugin_patch.ANCHOR


def _server_ts(tail: str = GATE_TAIL) -> str:
    return ("import { type Message } from 'discord.js'\n"
            "async function gate(msg: Message): Promise<GateResult> {\n"
            "  const requireMention = policy.requireMention ?? true\n" + tail +
            "\nasync function isMentioned(msg: Message): Promise<boolean> {\n  return false\n}\n")


# ---------------------------------------------------------------------------
# plugin 補丁
# ---------------------------------------------------------------------------

def test_patch_adds_the_filter_once():
    src = _server_ts()
    once = plugin_patch.patch_text(src)
    assert once != src and plugin_patch.MARK in once
    assert "if (await isHubRequestReply(msg)) return { action: 'drop' }\n  return { action: 'deliver', access }" in once
    assert plugin_patch.patch_text(once) == once                     # 補過的不再補
    assert once.count("async function isHubRequestReply") == 1


def test_an_older_patch_is_replaced_with_this_version():
    """補過舊版的（regex 還沒加 u）：整段換成這一版，--check 才不會說已補（資安審查 2026-11-22）。"""
    old = (plugin_patch.GATE_HEAD + f"  // >>> {plugin_patch.MARK} v1：舊的\n"
           "  if (await isHubRequestReply(msg)) return { action: 'drop' }\n" + plugin_patch.GATE_TAIL +
           "\nconst HUB_REQUEST_HEAD = /^\\*\\*舊/\nasync function isHubRequestReply(msg) {\n  return false\n}\n"
           + plugin_patch.END)
    src = _server_ts().replace(plugin_patch.ANCHOR, old)
    new = plugin_patch.patch_text(src)
    assert new == plugin_patch.patch_text(_server_ts())
    assert "舊" not in new and new.count(plugin_patch.MARK) == 2 and "/u\n" in new
    tampered = src.replace(plugin_patch.END, "")                    # 尾巴被改掉：認不出，不要亂補
    assert plugin_patch.patch_text(tampered) is None


def test_patch_refuses_code_it_does_not_recognise():
    assert plugin_patch.patch_text(_server_ts(tail="  return { action: 'deliver', access }\n}\n")) is None
    assert plugin_patch.patch_text(_server_ts() + GATE_TAIL) is None    # 兩處一樣：不知道是哪個


def test_plugin_regex_matches_the_same_requests_as_the_hub():
    """plugin 的 TS regex 跟 notify_cli.REQUEST_HEAD 認的要一樣：不一樣的話不是漏擋就是擋錯。"""
    plugin = re.compile(plugin_patch.REQUEST_HEAD_TS)
    texts = ["**Merge 請求**｜來自 mbp｜PID 71368\n說明：好了",
             "**審稿請求**｜來自 mini｜PID 34254（背景 job 7f3653ea）\n說明：x",
             "Merge 請求｜來自 mbp｜PID 1",                                 # 沒粗體
             "**Merge 請求** 來自 mbp PID 1",
             "**Merge 請求**｜來自 mbp｜PID \n說明：PID 是空的",
             "**" + "😀" * 20 + "請求**｜來自 mbp｜PID 1",                 # 字元數，不是 UTF-16 單位
             "**" + "請" * 41 + "**｜來自 mbp｜PID 1",
             "隨便一句話",
             "> **Merge 請求**｜來自 mbp｜PID 1"]
    assert "/u\n" in plugin_patch.PATCHED
    for text in texts:
        assert bool(plugin.match(text)) == bool(notify_cli.REQUEST_HEAD.match(text)), text


def test_patch_main_patches_the_installed_copy(tmp_path, monkeypatch):
    ts = tmp_path / "0.0.6" / "server.ts"
    ts.parent.mkdir()
    ts.write_text(_server_ts(), encoding="utf-8")
    ts.chmod(0o644)
    installed = tmp_path / "installed_plugins.json"
    installed.write_text(json.dumps({"plugins": {plugin_patch.PLUGIN_KEY: [
        {"installPath": str(ts.parent), "version": "0.0.6"}]}}), encoding="utf-8")
    monkeypatch.setattr(plugin_patch, "INSTALLED", installed)
    assert plugin_patch.main(["--check"]) == 1
    assert plugin_patch.main([]) == 0
    assert plugin_patch.MARK in ts.read_text(encoding="utf-8") and ts.stat().st_mode & 0o777 == 0o644
    assert plugin_patch.main(["--check"]) == 0
    assert list(ts.parent.glob(".server.ts.*")) == []


def test_patch_main_warns_once_per_version_and_never_fails(tmp_path, monkeypatch):
    ts = tmp_path / "server.ts"
    ts.write_text("export {}\n", encoding="utf-8")
    monkeypatch.setattr(plugin_patch, "installed", lambda: [("0.0.7", ts)])
    posts, cfg = [], {}
    monkeypatch.setattr(common, "discord_post", lambda text, *a, **k: posts.append(text))
    monkeypatch.setattr(common, "config", lambda: cfg)
    monkeypatch.setattr(common, "set_config", lambda key, value: cfg.__setitem__(key, value))
    assert plugin_patch.main([]) == 0 and plugin_patch.main([]) == 0
    assert len(posts) == 1 and "0.0.7" in posts[0]
    assert ts.read_text(encoding="utf-8") == "export {}\n"


def test_real_plugin_source_is_recognised():
    """mini 上真的那份（有的話）：認得、補得上。plugin 改版認不出時這個先紅。"""
    found = plugin_patch.installed()
    if not found:
        pytest.skip("這台沒有 Discord plugin")
    for version, path in found:
        assert plugin_patch.patch_text(path.read_text(encoding="utf-8")) is not None, version


# ---------------------------------------------------------------------------
# hubd：回覆請求的那句
# ---------------------------------------------------------------------------

BOT = "777"
REQ = {"id": "1500000000000000001", "author": {"id": BOT, "bot": True},
       "content": "**Merge 請求**｜來自 mbp｜PID 71368\n說明：好了"}


def _api(messages: dict):
    def call(method, path, *a, **k):
        assert method == "GET"
        return messages.get(path.rsplit("/", 1)[-1])
    return call


def test_reply_to_a_request_is_recognised(monkeypatch):
    monkeypatch.setattr(notify_cli, "_bot_id", lambda: BOT)
    other = {**REQ, "id": "1500000000000000002", "content": "隨便說說"}
    monkeypatch.setattr(common, "discord_api", _api({REQ["id"]: REQ, other["id"]: other}))
    assert hubd.request_reply_target("9", REQ["id"])["kind"] == "Merge 請求"
    assert hubd.request_reply_target("9", other["id"]) is None
    assert hubd.request_reply_target("9", None) is None
    assert hubd.request_reply_target("9", "../x") is None


@pytest.mark.parametrize("reactions,expected", [
    ([{"emoji": {"name": "👀"}, "me": True, "count": 1}], True),
    ([{"emoji": {"name": "👀"}, "me": False, "count": 1}], False),      # owner 自己按的不算
    ([{"emoji": {"name": "✅"}, "me": True, "count": 1}], False),
    ([], False),
])
def test_heard_means_the_hub_put_eyes_on_it(monkeypatch, reactions, expected):
    monkeypatch.setattr(common, "discord_api", _api({"5": {"id": "5", "reactions": reactions}}))
    assert hubd.heard("9", "5") is expected


def test_heard_unknown_when_the_message_cannot_be_read(monkeypatch):
    monkeypatch.setattr(common, "discord_api", _api({}))
    assert hubd.heard("9", "5") is None


# ---------------------------------------------------------------------------
# 自動壓縮
# ---------------------------------------------------------------------------

HOUR = 3600.0


@pytest.mark.parametrize("context,cache_left,tried_at,new_turn,expected", [
    (120_000, 50 * 60, 0.0, True, "size"),           # 這輪做到超過 100k：做完就壓
    (99_000, 50 * 60, 0.0, True, None),              # 還沒到、cache 還久
    (99_000, 4 * 60, 0.0, True, "cold"),             # cache 快冷了、夠大：先壓小
    (59_000, 4 * 60, 0.0, True, None),               # 太小：壓了不划算
    (120_000, None, 0.0, True, None),                # cache 已經冷了：不壓（等下一輪做完）
    (80_000, None, 0.0, True, None),
    (99_000, 90, 0.0, True, None),                   # 剩一分半：來不及在冷之前打進去
    (120_000, 90, 0.0, True, None),
    (120_000, 50 * 60, NOW - 60, True, None),        # 剛試過沒壓成：等一下再試
    (120_000, 50 * 60, NOW - 11 * 60, True, "size"),
    (120_000, 50 * 60, 0.0, False, None),            # 壓完還沒有新的一輪：壓完還是很大也不再壓
    (None, 50 * 60, 0.0, True, None),
])
def test_auto_compact_why(context, cache_left, tried_at, new_turn, expected):
    assert hubd.auto_compact_why(context, 100, 60, cache_left, tried_at, NOW, new_turn) == expected


def test_auto_compact_rules_can_be_switched_off():
    assert hubd.auto_compact_why(500_000, 0, 60, 50 * 60, 0.0, NOW) is None
    assert hubd.auto_compact_why(500_000, 0, 60, 150, 0.0, NOW) == "cold"
    assert hubd.auto_compact_why(80_000, 100, 0, 150, 0.0, NOW) is None
    assert hubd.auto_compact_why(80_000, "壞掉", None, 150, 0.0, NOW) is None


def test_cache_left():
    snap = {"prompt_cache": {"warm": True, "expires_at": NOW + 240}}
    assert claude_state.cache_left_s(snap, NOW) == 240
    assert claude_state.cache_left_s(snap, NOW + 300) is None                 # 快照停在冷之前：照時間算
    assert claude_state.cache_left_s({"prompt_cache": {"warm": False, "expires_at": NOW + 240}}, NOW) is None
    assert claude_state.cache_left_s(None, NOW) is None


def _compact_env(monkeypatch, tmp_path, context=120_000, left=50 * 60, busy=False, result="✅ 壓縮完成：120k → 31k",
                 after=31_000):
    path = tmp_path / "0219849d-d171-433e-904e-3ebdb60a1794.jsonl"
    use = {"context": context, "total": {"calls": 7}}
    monkeypatch.setattr(common, "alex_transcript", lambda: path)
    monkeypatch.setattr(status, "_usage", lambda p: use)
    monkeypatch.setattr(common, "transcript_usage", lambda p: {"context": after, "total": {"calls": 7}})
    monkeypatch.setattr(claude_state, "snapshot", lambda sid: {"prompt_cache": {"warm": True, "expires_at": NOW + left}})
    monkeypatch.setattr(common, "setting", lambda key: {"alex_auto_compact_k": 100, "alex_compact_before_cold_k": 60}[key])
    monkeypatch.setattr(session_ctl, "busy", lambda target=None: busy)
    monkeypatch.setattr(hubd, "_auto_compact", {"tried_at": 0.0, "done": None})
    calls = []

    def compact(instructions, target=None, wait_s=None):
        calls.append((instructions, wait_s))
        return result
    monkeypatch.setattr(hubd, "compact_text", compact)
    return calls, use


def test_auto_compact_once_compacts_and_reports(monkeypatch, tmp_path):
    calls, _ = _compact_env(monkeypatch, tmp_path)
    line = hubd.auto_compact_once(NOW)
    assert calls == [("", hubd.AUTO_COMPACT_WAIT_S)] and "超過 100k" in line and "120k → 31k" in line
    assert hubd.auto_compact_once(NOW + 30) is None and len(calls) == 1      # 剛壓過不再壓


def test_auto_compact_does_not_loop_when_the_summary_is_still_big(monkeypatch, tmp_path):
    """壓完還是 ≥ 100k（對話紀錄只多一筆 compact_boundary）：cache 一直熱也不會每 10 分鐘壓一次（資安審查）。"""
    calls, use = _compact_env(monkeypatch, tmp_path, after=110_000)
    assert hubd.auto_compact_once(NOW)
    use["context"] = 110_000
    assert hubd.auto_compact_once(NOW + 11 * 60) is None and len(calls) == 1
    use["total"]["calls"] = 8                                                 # Alex 又做了一輪
    assert hubd.auto_compact_once(NOW + 12 * 60) and len(calls) == 2


def test_auto_compact_once_before_the_cache_goes_cold(monkeypatch, tmp_path):
    calls, _ = _compact_env(monkeypatch, tmp_path, context=80_000, left=4 * 60)
    assert "cache 快冷了" in hubd.auto_compact_once(NOW) and len(calls) == 1


def test_auto_compact_once_waits_for_alex_to_finish(monkeypatch, tmp_path):
    calls, _ = _compact_env(monkeypatch, tmp_path, busy=True)
    assert hubd.auto_compact_once(NOW) is None and calls == []
    assert hubd._auto_compact["tried_at"] == 0.0                              # 沒試：做完馬上可以壓


def test_auto_compact_once_failure_is_quiet(monkeypatch, tmp_path):
    calls, _ = _compact_env(monkeypatch, tmp_path, result="沒壓縮：輸入框裡有字（可能有人在終端機打字），這次不執行")
    assert hubd.auto_compact_once(NOW) is None and len(calls) == 1
    assert hubd._auto_compact["tried_at"] == NOW and hubd._auto_compact["done"] is None


def test_pane_lock_is_one_at_a_time(monkeypatch):
    """hubd 和 event_channel 兩個行程往同一個畫面打字：一次一個（flock，同一個行程開兩次也擋得住）。"""
    first = session_ctl._pane_lock("alex-test")
    assert first is not None
    assert session_ctl._pane_lock("alex-test") is None
    monkeypatch.setattr(session_ctl, "_wait_until_idle", lambda *a, **k: pytest.fail("拿不到鎖就不該等"))
    reason, finished, _ = session_ctl.execute("/context", session_ctl.COMMANDS["context"], target="alex-test")
    assert "另一個指令" in reason and not finished
    import os
    os.close(first)
    again = session_ctl._pane_lock("alex-test")
    assert again is not None
    os.close(again)


# ---------------------------------------------------------------------------
# 壓縮完的 context
# ---------------------------------------------------------------------------

def _assistant(ctx: int) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "usage": {
        "input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": ctx, "output_tokens": 10}}}


def _boundary(post) -> dict:
    return {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "manual", "postTokens": post}}


def test_context_after_compaction_is_the_post_compact_size(tmp_path):
    f = tmp_path / "s.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in [_assistant(425_008), _boundary(31_562)]) + "\n")
    use = common.transcript_usage(f)
    assert use["context"] == 31_562 and use["model"] == "claude-opus-5-5"
    assert use["total"]["calls"] == 1
    f.write_text(f.read_text() + json.dumps(_assistant(40_000)) + "\n")       # 下一輪做完：照 usage
    assert common.transcript_usage(f)["context"] == 40_000


def test_context_ignores_a_boundary_without_numbers(tmp_path):
    f = tmp_path / "s.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in [_assistant(200_000), _boundary(None),
                                                    {"type": "user", "message": {"content": "compact_boundary"}}]) + "\n")
    assert common.transcript_usage(f)["context"] == 200_000
