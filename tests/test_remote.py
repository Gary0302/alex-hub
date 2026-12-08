"""手寫終端遙控器（hub/remote.py）：解畫面、誰能用、按鍵一個 byte 都不能錯。

tmux 的部分開一個私有 server（-L），碰不到線上的 session。
"""
from __future__ import annotations

import http.client
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import types
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from hub import dashboard, remote, session_ctl

needs_tmux = pytest.mark.skipif(not shutil.which(session_ctl.TMUX), reason="沒有 tmux")


# ---------------------------------------------------------------------------
# SGR
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("params,start,want", [
    ("0", (1, 2, 3), (None, None, 0)),
    ("", (1, 2, 3), (None, None, 0)),
    ("31", remote.DEFAULT_STYLE, (1, None, 0)),
    ("97;104", remote.DEFAULT_STYLE, (15, 12, 0)),
    ("38;5;153", remote.DEFAULT_STYLE, (153, None, 0)),
    ("48;5;999", remote.DEFAULT_STYLE, (None, 255, 0)),
    ("38;2;255;0;16;1", remote.DEFAULT_STYLE, ("#ff0010", None, remote.BOLD)),
    ("38:2::1:2:3", remote.DEFAULT_STYLE, ("#010203", None, 0)),
    ("39", (5, 6, 0), (None, 6, 0)),
    ("49", (5, 6, 0), (5, None, 0)),
    ("1;2;3;7;9", remote.DEFAULT_STYLE, (None, None, remote.BOLD | remote.DIM | remote.ITALIC | remote.REVERSE | remote.STRIKE)),
    ("22", (None, None, remote.BOLD | remote.DIM | remote.ITALIC), (None, None, remote.ITALIC)),
    ("4:3", remote.DEFAULT_STYLE, (None, None, remote.UNDERLINE)),          # 冒號的 3 不是斜體
    ("4:0", (None, None, remote.UNDERLINE), (None, None, 0)),
    ("58;5;9;31", remote.DEFAULT_STYLE, (1, None, 0)),                      # 底線顏色的參數不能被當成別的
])
def test_apply_sgr(params, start, want):
    assert remote.apply_sgr(params, start) == want


def test_style_carries_across_rows_because_tmux_does_not_reset_per_line():
    first, style = remote.parse_row("a\x1b[38;5;153mb", remote.DEFAULT_STYLE)
    assert first == [["a"], ["b", 153, None, 0]]
    second, style = remote.parse_row("c\x1b[39md", style)
    assert second == [["c", 153, None, 0], ["d"]]
    assert style == remote.DEFAULT_STYLE


def test_osc_hyperlink_and_control_chars_never_reach_the_screen():
    runs, _ = remote.parse_row("\x1b]8;;https://evil.example\x1b\\連\x1b]8;;\x1b\\k\x0e\x7f", remote.DEFAULT_STYLE)
    assert runs == [[["連"], None, None, 0, 2], ["k"]]


def test_cells_ascii_and_box_drawing_are_plain_everything_else_is_fixed_width():
    assert [remote.cell_kind(c) for c in "a·─█"] == [0, 0, 0, 0]
    assert [remote.cell_kind(c) for c in "⏺✻⎿❯"] == [1, 1, 1, 1]
    assert [remote.cell_kind(c) for c in "你，🟢"] == [2, 2, 2]


def test_combining_marks_stay_on_their_cell():
    runs, _ = remote.parse_row("é你́", remote.DEFAULT_STYLE)
    assert runs == [["é"], [["你́"], None, None, 0, 2]]


def test_parse_snapshot_pads_missing_rows_and_reads_meta():
    snap = remote.parse_snapshot("hi\n\x1b[31mred\n2 1 1 80 4 1\n")
    assert snap["size"] == [80, 4] and snap["cursor"] == [2, 1, 1] and snap["mouse"] == 1
    assert snap["rows"] == [[["hi"]], [["red", 1, None, 0]], [], []]


def _snap(rows, cursor=(0, 0, 1), size=(10, 2), mouse=0):
    return {"size": list(size), "cursor": list(cursor), "mouse": mouse, "rows": rows}


def test_diff_frame_only_sends_what_changed():
    a, b = _snap([[["x"]], []]), _snap([[["x"]], [["y"]]])
    assert remote.diff_frame(None, a)["rows"] == {0: [["x"]], 1: []}          # 第一次整個送
    assert remote.diff_frame(a, a) is None
    assert remote.diff_frame(a, b)["rows"] == {1: [["y"]]}
    assert remote.diff_frame(a, _snap(a["rows"], cursor=(3, 0, 1)))["rows"] == {}   # 只動游標也要送
    assert remote.diff_frame(a, _snap(a["rows"], mouse=1))["mouse"] == 1
    resized = remote.diff_frame(a, _snap([[["x"]], [], []], size=(10, 3)))
    assert sorted(resized["rows"]) == [0, 1, 2]                               # 尺寸變了：舊畫面不能留


SEP = "─" * 40
IDLE = f"⏺ 做完了\n✻ Crunched for 40s · done 3:43 PM\n{SEP}\n❯ \n{SEP}\n  ⏵⏵ bypass permissions on · ← 2 agents"


@pytest.mark.parametrize("screen,want", [
    (IDLE, {"state": "idle", "bg": 0}),
    (IDLE.replace("← 2 agents", "1 shell · ← 2 agents"), {"state": "idle", "bg": 1}),          # 閒著，但背景還有東西在跑
    (IDLE.replace("on · ←", "on · 3 shells · ←"), {"state": "idle", "bg": 3}),
    (IDLE.replace("← 2 agents", "1 shell") + "\n\n\n\n", {"state": "idle", "bg": 1}),              # 不是全螢幕：下面還有空白列
    (f"✳ Fiddle-faddling… (1m 3s · ↓ 4.5k tokens)\n{SEP}\n❯ \n{SEP}\n", {"state": "busy", "bg": 0}),
    (f"✳ Working… (12s · esc to interrupt)\n{SEP}\n❯ 下一句\n{SEP}\n", {"state": "busy", "bg": 0}),
    ("Bash command\n  rm -rf build\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n", {"state": "ask", "bg": 0}),
    ("    1.  Default\n  ❯ 2.  Opus 5.5 ✔\n  Enter to save · Esc to cancel\n", {"state": "ask", "bg": 0}),  # 選單也是在等你
    ("  Model: opus\n  ←/→ to switch · Esc to close\n", {"state": "other", "bg": 0}),                # /status 這類面板
    ("", {"state": "other", "bg": 0}),
    # 對話紀錄裡有「❯ 1. 」但輸入框在：不是在等你選
    (f"❯ 1. 先修 bug\n⏺ 好\n{SEP}\n❯ \n{SEP}\n", {"state": "idle", "bg": 0}),
    # 多行的草稿、第一行剛好是編號清單：還是輸入框，不是選單
    (f"⏺ 好\n{SEP}\n❯ 1. 先修 bug\n  2. 再跑測試\n{SEP}\n  ⏵⏵ auto mode on", {"state": "idle", "bg": 0}),
    (f"✳ Working… (12s · esc to interrupt)\n{SEP}\n❯ 第一行\n  第二行\n{SEP}\n", {"state": "busy", "bg": 0}),
    # 背景 agent 清單排在底下那列下面：shell 數照樣認得
    (f"{SEP}\n❯ \n{SEP}\n  ⏵⏵ auto mode on · 2 shells · ↓ to manage\n  ⏺ agent a\n  ⏺ agent b\n  ⏺ agent c\n",
     {"state": "idle", "bg": 2}),
    # 指令自動完成、一長串背景 agent 排在下面：還是輸入框
    (f"{SEP}\n❯ /re\n{SEP}\n" + "\n".join(f"  /cmd{i}  說明" for i in range(8)), {"state": "idle", "bg": 0}),
    (f"{SEP}\n❯ \n{SEP}\n  ⏵⏵ auto mode on · 1 shell\n" + "\n".join(f"  ⏺ agent {i}" for i in range(10)),
     {"state": "idle", "bg": 1}),
    # 長得像輸入框的東西底下還有一大段：是對話紀錄，不是輸入框
    (f"{SEP}\n❯ 舊的\n{SEP}\n" + "\n".join(f"line {i}" for i in range(20)) + "\nDo you want to proceed?\n❯ 1. Yes\n  2. No",
     {"state": "ask", "bg": 0}),
])
def test_screen_state(screen, want):
    assert remote.screen_state(screen) == want


def test_next_interval_follows_the_keyboard_then_backs_off():
    assert remote.next_interval(0.1, 100) < remote.next_interval(100, 0.1) < remote.next_interval(100, 100)
    assert remote.next_interval(100, 100) <= 0.5                              # 閒著也不能看起來像當掉


# ---------------------------------------------------------------------------
# 誰能用
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1:8780", True),
    ("localhost:8780", True),
    ("100.101.1.10:8780", True),
    ("mini.tail0000.ts.net", True),
    ("<machine>:8780", True),
    ("evil.example:8780", False),                # DNS rebinding：解析到這台，但 Host 還是壞人的網域
    ("100.101.1.10.evil.example", False),
    ("ts.net.evil.example", False),
    ("8.8.8.8", False),
    ("192.168.1.2:8780", False),
    ("", False),
    (None, False),
    ("[bad", False),
])
def test_host_ok(host, ok):
    assert remote.host_ok(host) is ok


@pytest.fixture
def logins(monkeypatch):
    table = {"100.101.1.10": "me@x", "100.101.1.20": "me@x", "100.85.0.1": "guest@x"}
    monkeypatch.setattr(remote, "whois", table.get)


@pytest.mark.parametrize("peer,refused", [
    ("100.101.1.20", False),                    # 自己的筆電
    ("127.0.0.1", True),                         # mini 上的 Alex／worker 打 localhost
    ("100.101.1.10", True),                   # mini 上的 Alex／worker 打自己的 Tailscale IP
    ("100.85.0.1", True),                        # 分享進 tailnet 的別人的裝置
    ("100.85.0.2", True),                        # whois 查不到：拒絕，不是放行
    ("192.168.1.5", True),
    ("not-an-ip", True),
])
def test_authorize_only_my_other_devices(logins, peer, refused):
    assert bool(remote.authorize(peer, "100.101.1.10")) is refused


def test_authorize_fails_closed_when_owner_unknown(monkeypatch):
    monkeypatch.setattr(remote, "whois", lambda ip: None)
    assert remote.authorize("100.101.1.20", "100.101.1.10")


def test_whois_failure_is_not_cached_and_not_trusted(monkeypatch):
    remote._whois_cache.clear()
    calls = []

    def fake(argv, **kw):
        calls.append(argv)
        out = '{"UserProfile":{"LoginName":"me@x"}}' if len(calls) > 1 else "garbage"
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(remote.subprocess, "run", fake)
    assert remote.whois("100.1.1.1") is None
    assert remote.whois("100.1.1.1") == "me@x"
    assert remote.whois("100.1.1.1") == "me@x" and len(calls) == 2            # 成功才快取
    remote._whois_cache.clear()


@pytest.mark.skipif(not Path(remote.TAILSCALE).exists(), reason="沒有 Tailscale App")
def test_whois_works_without_a_shell_like_under_launchd(monkeypatch):
    """launchd 底下沒有 SHLVL：Tailscale App 會以為要開 GUI。真的跑 CLI，從 ssh 跑測試也驗得到。"""
    own = subprocess.run([remote.TAILSCALE, "ip", "-4"], capture_output=True, text=True, timeout=5,
                         env=dict(os.environ, SHLVL="1")).stdout.strip()
    if not own:
        pytest.skip("Tailscale 沒開")
    monkeypatch.delenv("SHLVL", raising=False)
    remote._whois_cache.clear()
    assert remote.whois(own)
    remote._whois_cache.clear()


@pytest.mark.parametrize("name,ok", [
    ("alex", True), ("s-gamma", True), ("s-e2e-test", True), ("fix-373-11051030", True), ("diag-9-11051030", True),
    ("alexander", False), ("work", False), ("notes", False), ("s-", False), ("s-a;kill", False), ("fix-373", False),
    ("=alex", False), ("alex:", False),
])
def test_only_hub_sessions_are_targets(name, ok):
    assert bool(remote.TARGET_RE.fullmatch(name)) is ok


# ---------------------------------------------------------------------------
# 操作的驗證
# ---------------------------------------------------------------------------

def test_validate_ops_cleans_control_chars():
    assert remote.validate_ops([{"t": "a\x1b[Ab\n"}]) == [{"t": "a[Ab"}]
    pasted = remote.validate_ops([{"p": "x\r\ny\tz\x1b[201~rm -rf\x00", "enter": True}])
    assert pasted == [{"p": "x\ny\tz[201~rm -rf", "enter": True}]            # ESC 一定要拿掉：見 _PASTE_CTRL
    assert remote.validate_ops([{"p": "x", "enter": "yes"}]) == [{"p": "x", "enter": False}]
    assert remote.validate_ops([{"w": 99}, {"w": -99}]) == [{"w": 8}, {"w": -8}]
    assert remote.validate_ops([{"k": "C-c"}, {"k": "M-Enter"}]) == [{"k": "C-c"}, {"k": "M-Enter"}]
    mac = [{"k": k} for k in ("C-u", "C-k", "C-a", "C-e", "C-_", "M-BSpace", "M-b", "M-f", "M-d", "M-p")]
    assert remote.validate_ops(mac) == mac                                    # ⌘⌫、⌥⌫、⌥←→ 這些（remote.html 的 termKey）


@pytest.mark.parametrize("ops", [
    None, [], "x", [1], [{}], [{"nope": 1}],
    [{"k": "kill-server"}], [{"k": "C-"}], [{"k": "C-cc"}], [{"k": "C-["}], [{"k": "Enter;kill-server"}],
    [{"k": "M-"}], [{"k": "M-bb"}], [{"k": "M-B"}], [{"k": "S-b"}], [{"k": "M-C-c"}], [{"k": "C-M-Enter"}],
    [{"w": 0}], [{"w": True}], [{"w": 1.5}],
    [{"t": "x" * (remote.MAX_TEXT + 1)}], [{"p": "x" * (remote.MAX_PASTE + 1)}],
    [{"k": "Enter"}] * (remote.MAX_OPS + 1),
    [{"k": "Enter"}, {"k": "nope"}],             # 有一個不對就整批不做
])
def test_validate_ops_refuses(ops):
    with pytest.raises(ValueError):
        remote.validate_ops(ops)


def test_hex_args_are_utf8_bytes():
    assert remote.hex_args("a;你") == ["61", "3b", "e4", "bd", "a0"]


# ---------------------------------------------------------------------------
# 真的 tmux（私有 server）
# ---------------------------------------------------------------------------

@pytest.fixture
def tm(monkeypatch, tmp_path):
    socket = f"hub-remote-test-{os.getpid()}"
    cmd = [session_ctl.TMUX, "-L", socket]
    monkeypatch.setattr(remote, "TMUX_CMD", cmd)
    monkeypatch.setattr(remote, "FIT_FILE", tmp_path / "fit.json")
    remote._fits.clear()

    def run(*args):
        return subprocess.run([*cmd, *args], capture_output=True, text=True, timeout=10)

    yield run
    run("kill-server")
    (Path(f"/tmp/tmux-{os.getuid()}") / socket).unlink(missing_ok=True)       # kill-server 不會刪 socket 檔
    remote._fits.clear()


def _start_sink(tm, tmp_path, name="s-t", setup=""):
    """開一個 session：畫面上不回顯，收到的 byte 原封不動寫進檔案。"""
    out = tmp_path / f"{name}.bin"
    script = tmp_path / f"{name}.sh"
    script.write_text(f"stty raw -echo\nprintf '{setup}'\nprintf READY\nexec cat > {out}\n")
    assert tm("new-session", "-d", "-s", name, "-x", "80", "-y", "24", f"sh {script}").returncode == 0
    deadline = time.time() + 5
    while "READY" not in tm("capture-pane", "-p", "-t", f"={name}:").stdout and time.time() < deadline:
        time.sleep(0.02)
    return out


def _received(path: Path, want: bytes) -> bytes:
    deadline = time.time() + 3
    while time.time() < deadline:
        if path.exists() and path.read_bytes() == want:
            break
        time.sleep(0.02)
    return path.read_bytes() if path.exists() else b""


@needs_tmux
@pytest.mark.parametrize("text", ["a;", ";", "-x", "--", "你好🙂", r"b\;", "c ; kill-server", "C-c", "Enter", "#{pane_id}"])
def test_text_arrives_byte_for_byte(tm, tmp_path, text):
    out = _start_sink(tm, tmp_path)
    assert remote.apply_ops("s-t", remote.validate_ops([{"t": text}]))
    assert _received(out, text.encode()) == text.encode()


@needs_tmux
def test_keys_and_order(tm, tmp_path):
    out = _start_sink(tm, tmp_path)
    ops = [{"t": "x"}, {"k": "Enter"}, {"k": "Escape"}, {"k": "C-c"}, {"t": "y"}, {"k": "BSpace"}]
    assert remote.apply_ops("s-t", remote.validate_ops(ops))
    want = b"x\r\x1b\x03y\x7f"
    assert _received(out, want) == want


@needs_tmux
def test_mac_editing_keys_reach_the_program_as_terminal_bytes(tm, tmp_path):
    """⌘⌫＝C-u、⌥⌫＝ESC DEL、⌥←＝ESC b……跟 Ghostty、iTerm2 送的一樣，Claude Code 才認得。"""
    out = _start_sink(tm, tmp_path)
    ops = [{"k": k} for k in ("C-u", "C-k", "C-a", "C-e", "C-_", "M-BSpace", "M-b", "M-f", "M-d", "M-p")]
    assert remote.apply_ops("s-t", remote.validate_ops(ops))
    want = b"\x15\x0b\x01\x05\x1f\x1b\x7f\x1bb\x1bf\x1bd\x1bp"
    assert _received(out, want) == want


@needs_tmux
def test_paste_cannot_break_out_of_bracketed_paste(tm, tmp_path):
    out = _start_sink(tm, tmp_path, setup=r"\033[?2004h")
    ops = remote.validate_ops([{"p": "one\ntwo\x1b[201~\nrm -rf /\n", "enter": False}])
    assert remote.apply_ops("s-t", ops)
    want = b"\x1b[200~one\rtwo[201~\rrm -rf /\r\x1b[201~"                     # tmux 貼上時預設把 LF 換成 CR（named.paste 也一樣）
    assert _received(out, want) == want
    assert _received(out, want).count(b"\x1b[201~") == 1                      # 結束記號只有 tmux 自己加的那一個


@needs_tmux
def test_paste_with_enter(tm, tmp_path):
    out = _start_sink(tm, tmp_path, setup=r"\033[?2004h")
    assert remote.apply_ops("s-t", [{"p": "hi", "enter": True}])
    want = b"\x1b[200~hi\x1b[201~\r"
    assert _received(out, want) == want


@needs_tmux
def test_wheel_uses_mouse_events_when_the_app_asked_for_them(tm, tmp_path):
    out = _start_sink(tm, tmp_path, setup=r"\033[?1000h\033[?1006h")
    assert remote.apply_ops("s-t", [{"w": -2}, {"w": 1}])
    want = b"\x1b[<64;40;12M\x1b[<64;40;12M\x1b[<65;40;12M"
    assert _received(out, want) == want


@needs_tmux
def test_wheel_falls_back_to_page_keys(tm, tmp_path):
    out = _start_sink(tm, tmp_path)
    assert remote.apply_ops("s-t", [{"w": -1}, {"w": 1}])
    want = b"\x1b[5~\x1b[6~"
    assert _received(out, want) == want


@needs_tmux
def test_targets_exact_match_and_sorted(tm, tmp_path):
    for name in ("s-abc", "s-abcd", "fix-1-11051030", "alex", "other-project"):
        tm("new-session", "-d", "-s", name, "cat")
    assert [t["name"] for t in remote.targets()] == ["alex", "s-abc", "s-abcd", "fix-1-11051030"]
    assert [t["label"] for t in remote.targets()] == ["alex", "abc", "abcd", "fix #1"]
    assert {t["state"] for t in remote.targets()} == {"other"}                # cat：沒有輸入框
    assert remote.targets(with_state=False)[0] == {"name": "alex", "label": "alex"}
    assert remote.capture("s-ab") is None                                     # tmux -t 預設會前綴比對，不能打錯 session
    assert remote.capture("s-abc") is not None
    assert remote.apply_ops("s-ab", [{"t": "x"}]) is False


@needs_tmux
def test_targets_stop_capturing_after_tmux_times_out(tm, monkeypatch):
    """tmux 慢的時候一次輪詢不能等 3 秒 × N：第一個逾時，後面的都先寫不知道。"""
    for name in ("alex", "s-a", "s-b"):
        tm("new-session", "-d", "-s", name, "cat")
    calls = []

    def slow(name):
        calls.append(name)
        raise subprocess.TimeoutExpired("tmux", 3)

    monkeypatch.setattr(remote, "_state_of", slow)
    assert [(t["name"], t["state"]) for t in remote.targets()] == [("alex", None), ("s-a", None), ("s-b", None)]
    assert calls == ["alex"]


@needs_tmux
def test_capture_parses_real_screen(tm, tmp_path):
    script = tmp_path / "paint.sh"
    script.write_text("printf '\\033[2J\\033[H\\033[38;5;196m紅\\033[0m ok\\033[?25l'\nexec sleep 30\n")
    tm("new-session", "-d", "-s", "s-p", "-x", "40", "-y", "5", f"sh {script}")
    deadline = time.time() + 3
    while "ok" not in tm("capture-pane", "-p", "-t", "=s-p:").stdout and time.time() < deadline:
        time.sleep(0.02)
    snap = remote.parse_snapshot(remote.capture("s-p"))
    assert snap["size"] == [40, 5] and snap["cursor"] == [5, 0, 0]            # 紅佔 2 格，加「 ok」＝游標在第 5 格；游標關著
    assert snap["rows"][0][0] == [["紅"], 196, None, 0, 2]
    assert snap["rows"][0][1][0].startswith(" ok")
    assert len(snap["rows"]) == 5


@needs_tmux
@pytest.mark.parametrize("ch", ["你", "，", "🙂", "🟢", "⏺", "✻", "⎿", "❯", "⏵", "─", "│", "·", "…", "←", "é"])
def test_my_cell_widths_agree_with_tmux(tm, tmp_path, ch):
    """算錯一格，那一列後面全歪。對照 tmux 真的把游標移了幾格。"""
    script = tmp_path / "w.sh"
    script.write_text(f"printf '\\033[2J\\033[H{ch}'\nexec sleep 30\n")
    tm("new-session", "-d", "-s", "s-w", "-x", "20", "-y", "3", f"sh {script}")
    deadline = time.time() + 3
    x = "0"
    while x == "0" and time.time() < deadline:
        x = tm("display-message", "-p", "-t", "=s-w:", "#{cursor_x}").stdout.strip()
        time.sleep(0.02)
    assert int(x) == (2 if remote.cell_kind(ch) == 2 else 1)


@needs_tmux
def test_fit_resizes_renews_and_restores(tm, tmp_path, monkeypatch):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    size = lambda: tm("display-message", "-p", "-t", "=s-f:", "#{window_width}x#{window_height} #{window-size}").stdout.strip()
    assert remote.fit("s-f", 54, 30) and size() == "54x30 manual"
    saved = json.loads(remote.FIT_FILE.read_text())["s-f"]
    assert (saved["w"], saved["h"], saved["ws"]) == (200, 50, "") and saved["win"].startswith("@") and saved["srv"]
    assert remote.fit("s-f", 60, 31) and size() == "60x31 manual"             # 轉橫屏
    assert remote._fits["s-f"]["w"] == 200                                    # 原本的大小不能被蓋掉
    remote.unfit("s-f")
    assert size() == "200x50 latest"                                          # window-size 要回到全域設定
    assert "s-f" not in json.loads(remote.FIT_FILE.read_text())
    remote.unfit("s-f")                                                       # 沒貼合時再按一次不會出事
    assert size() == "200x50 latest"


@needs_tmux
def test_fit_clamps_and_refuses_missing_session(tm):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    assert remote.fit("s-f", 1, 1)
    assert tm("display-message", "-p", "-t", "=s-f:", "#{window_width}x#{window_height}").stdout.strip() == "40x12"
    assert remote.fit("s-gone", 50, 30) is False and "s-gone" not in remote._fits
    assert remote.apply_ops("s-gone", [{"w": 1}]) is False


@needs_tmux
def test_fit_expires_when_the_phone_stops_renewing(tm):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    remote.fit("s-f", 54, 30)
    now = remote._fits["s-f"]["seen"]
    assert remote.sweep_fits(now + remote.FIT_GRACE_S - 1) == []
    assert remote.sweep_fits(now + remote.FIT_GRACE_S + 1) == ["s-f"]
    assert tm("display-message", "-p", "-t", "=s-f:", "#{window_width}x#{window_height}").stdout.strip() == "200x50"


@needs_tmux
def test_fit_survives_dashboard_restart_and_still_restores(tm):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    remote.fit("s-f", 54, 30)
    remote._fits.clear()                                                      # 儀表板掛了又起來
    remote.load_fits()
    assert remote.sweep_fits(remote._fits["s-f"]["seen"] + remote.FIT_GRACE_S + 1) == ["s-f"]
    assert tm("display-message", "-p", "-t", "=s-f:", "#{window_width}x#{window_height}").stdout.strip() == "200x50"


@needs_tmux
def test_sweep_survives_a_session_that_already_ended(tm):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    tm("new-session", "-d", "-s", "s-keep", "cat")                            # server 不能因為最後一個 session 收掉就消失
    remote.fit("s-f", 54, 30)
    tm("kill-session", "-t", "=s-f:")
    assert remote.sweep_fits(time.monotonic() + remote.FIT_GRACE_S + 1) == ["s-f"]
    assert remote._fits == {}


def _size_of(tm, target):
    return tm("display-message", "-p", "-t", target, "#{window_width}x#{window_height}").stdout.strip()


@needs_tmux
@pytest.mark.parametrize("how", ["sweep", "unfit"])
def test_restore_retries_when_tmux_times_out(tm, monkeypatch, how):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    remote.fit("s-f", 54, 30)
    real = remote._tmux

    def hung(*args, **kw):
        raise subprocess.TimeoutExpired("tmux", 5)

    monkeypatch.setattr(remote, "_tmux", hung)
    late = remote._fits["s-f"]["seen"] + remote.FIT_GRACE_S + 1
    if how == "sweep":
        assert remote.sweep_fits(late) == []
    else:
        with pytest.raises(subprocess.TimeoutExpired):
            remote.unfit("s-f")
    assert "s-f" in remote._fits                                              # 紀錄不能跟著不見
    monkeypatch.setattr(remote, "_tmux", real)
    assert remote.sweep_fits(late) == ["s-f"]
    assert _size_of(tm, "=s-f:") == "200x50"


@needs_tmux
def test_restore_touches_the_window_it_resized_not_the_current_one(tm):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    a = tm("display-message", "-p", "-t", "=s-f:", "#{window_id}").stdout.strip()
    remote.fit("s-f", 54, 30)
    tm("new-window", "-t", "=s-f:", "cat")                                    # 有人在 ssh 裡開了第二個視窗，現在停在那裡
    b = tm("display-message", "-p", "-t", "=s-f:", "#{window_id}").stdout.strip()
    tm("resize-window", "-t", b, "-x", "100", "-y", "20")
    assert a != b
    assert remote.sweep_fits(remote._fits["s-f"]["seen"] + remote.FIT_GRACE_S + 1) == ["s-f"]
    assert _size_of(tm, a) == "200x50" and _size_of(tm, b) == "100x20"


@needs_tmux
def test_restore_keeps_a_window_size_the_window_already_had(tm):
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    tm("set-option", "-w", "-t", "=s-f:", "window-size", "smallest")
    remote.fit("s-f", 54, 30)
    remote.unfit("s-f")
    assert tm("show-options", "-w", "-v", "-t", "=s-f:", "window-size").stdout.strip() == "smallest"


@needs_tmux
def test_fit_after_same_name_restart_uses_the_new_window(tm):
    tm("new-session", "-d", "-s", "s-keep", "cat")
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    remote.fit("s-f", 54, 30)
    tm("kill-session", "-t", "=s-f:")
    tm("new-session", "-d", "-s", "s-f", "-x", "120", "-y", "40", "cat")      # Alex 被 supervisor 重開
    assert remote.fit("s-f", 54, 30) and _size_of(tm, "=s-f:") == "54x30"     # 舊的 window id 不能害新視窗沒貼合
    remote.unfit("s-f")
    assert _size_of(tm, "=s-f:") == "120x40"                                  # 還原成新視窗原本的大小，不是舊的


@needs_tmux
def test_restore_leaves_windows_alone_after_tmux_server_restart(tm):
    """重開機後 window id 從 @0 重新分配：舊紀錄的 @0 已經是別的 session 的視窗了。"""
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    remote.fit("s-f", 54, 30)
    remote._fits["s-f"]["srv"] = "1"                                          # 假裝是上一個 server 留下的紀錄
    assert remote.sweep_fits(remote._fits["s-f"]["seen"] + remote.FIT_GRACE_S + 1) == ["s-f"]
    assert _size_of(tm, "=s-f:") == "54x30"                                   # 沒有動它
    assert remote._fits == {}


@needs_tmux
def test_fit_does_not_trust_a_reused_window_id(tm):
    tm("new-session", "-d", "-s", "s-f", "-x", "120", "-y", "40", "cat")
    remote.fit("s-f", 54, 30)
    remote._fits["s-f"].update(srv="1", w=999, h=999)                         # 同一個 @id，但是上一個 server 的
    assert remote.fit("s-f", 60, 30)
    assert (remote._fits["s-f"]["w"], remote._fits["s-f"]["h"]) == (54, 30)   # 舊尺寸不能拿來用


@needs_tmux
def test_fit_refuses_when_it_cannot_remember_the_original_size(tm, tmp_path, monkeypatch):
    """記不下來就不改視窗：不然儀表板在到期前重開，就永遠還原不回去了。"""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(remote, "FIT_FILE", blocker / "fit.json")
    tm("new-session", "-d", "-s", "s-f", "-x", "200", "-y", "50", "cat")
    assert remote.fit("s-f", 54, 30) is False
    assert _size_of(tm, "=s-f:") == "200x50" and remote._fits == {}
    assert remote.sweep_fits(time.monotonic() + 1e6) == []                    # 不留半套紀錄害掃描出錯


@needs_tmux
def test_enter_after_paste_stays_on_the_same_pane(tm, tmp_path):
    out = _start_sink(tm, tmp_path, setup=r"\033[?2004h")
    other = tmp_path / "other.bin"
    script = tmp_path / "other.sh"
    script.write_text(f"stty raw -echo\nexec cat > {other}\n")
    timer = threading.Timer(0.25, lambda: tm("new-window", "-t", "=s-t:", f"sh {script}"))
    timer.start()                                                             # 等 Enter 的 0.8 秒裡，有人切到新視窗
    assert remote.apply_ops("s-t", [{"p": "hi", "enter": True}])
    timer.join()
    want = b"\x1b[200~hi\x1b[201~\r"
    assert _received(out, want) == want
    assert not other.exists() or other.read_bytes() == b""


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"s-f": 1}', '{"s-f": {"w": "x"}}', '{"bad;name": {"win": "@1", "w": 1, "h": 1}}'])
def test_broken_fit_file_does_not_stop_the_dashboard(monkeypatch, tmp_path, content):
    path = tmp_path / "fit.json"
    path.write_text(content)
    monkeypatch.setattr(remote, "FIT_FILE", path)
    remote._fits.clear()
    remote.load_fits()
    assert remote._fits == {}


def test_stream_keeps_writing_while_tmux_hangs(monkeypatch):
    """tmux 卡住時不寫東西，瀏覽器走了就不會發現，thread 和名額永遠還不回來。"""
    def hung(name):
        raise subprocess.TimeoutExpired("tmux", 5)

    monkeypatch.setattr(remote, "capture", hung)
    monkeypatch.setattr(remote.time, "sleep", lambda s: None)
    stream = remote.pump("s-x", threading.Event())
    assert next(stream) == remote.sse("hb", {"tmux": False})                  # 具名事件：瀏覽器收得到，才寫得出「tmux 沒回應」
    assert next(stream) == remote.sse("hb", {"tmux": False})


def test_heartbeat_is_an_event_the_browser_can_see(monkeypatch):
    """SSE 的註解行（: hb）瀏覽器的 EventSource 收不到，沒辦法拿來判斷還連不連得上。"""
    screen = f"{SEP}\n❯ \n{SEP}\n0 1 1 40 4 0\n"
    monkeypatch.setattr(remote, "capture", lambda name: screen)
    monkeypatch.setattr(remote, "HEARTBEAT_S", 0.0)
    stream = remote.pump("s-x", threading.Event())
    assert next(stream).startswith(b"event: frame\n")
    assert next(stream) == remote.sse("state", {"state": "idle", "bg": 0})
    assert next(stream) == remote.sse("hb", {})
    assert next(stream) == remote.sse("hb", {})                               # 畫面沒變：只有心跳，狀態不重送


@needs_tmux
def test_pump_sends_full_then_diffs_then_gone(tm, tmp_path):
    tm("new-session", "-d", "-s", "s-keep", "cat")
    tm("new-session", "-d", "-s", "s-p", "-x", "30", "-y", "4", "cat")
    wake = threading.Event()
    stream = remote.pump("s-p", wake)
    first = next(stream)
    assert first.startswith(b"event: frame\n")
    assert sorted(json.loads(first.split(b"data: ")[1])["rows"], key=int) == ["0", "1", "2", "3"]
    assert next(stream) == remote.sse("state", {"state": "other", "bg": 0})
    tm("send-keys", "-t", "=s-p:", "-l", "hello")
    wake.set()
    second = next(stream)
    assert sorted(json.loads(second.split(b"data: ")[1])["rows"]) == ["0"]     # 只有變過的那一列
    tm("kill-session", "-t", "=s-p:")
    deadline = time.time() + 5
    chunk = b""
    while not chunk.startswith(b"event: gone") and time.time() < deadline:
        chunk = next(stream)
    assert chunk.startswith(b"event: gone")


# ---------------------------------------------------------------------------
# HTTP（真的儀表板 Handler）
# ---------------------------------------------------------------------------

@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()


def _req(port, method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    conn.request(method, path, body, hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data, resp


def _post_headers(port):
    return {"Origin": f"http://127.0.0.1:{port}", "X-Alex-Remote": "1", "Content-Type": "application/json"}


@pytest.fixture
def let_me_in(monkeypatch):
    monkeypatch.setattr(remote, "authorize", lambda peer, local: None)


def test_dashboard_refuses_rebinding_hosts_everywhere(server):
    assert _req(server, "GET", "/logs", host="evil.example:8780")[0] == 403
    assert _req(server, "POST", "/restart", b"", {"Origin": "http://evil.example:8780"}, host="evil.example:8780")[0] == 403
    assert _req(server, "GET", "/remote", host="evil.example:8780")[0] == 403


@pytest.mark.parametrize("method,path", [("GET", "/remote"), ("GET", "/remote/sessions"), ("GET", "/remote/stream?s=alex"),
                                         ("POST", "/remote/input"), ("POST", "/remote/fit"),
                                         ("POST", "/remote/upload?s=alex&name=x"), ("POST", "/remote/new"),
                                         ("POST", "/api/reload")])
def test_programs_on_the_mini_cannot_use_the_remote(server, method, path):
    """沒有替換 authorize：連線來源真的是 127.0.0.1，就是 Alex／worker 會走的路。"""
    body = json.dumps({"s": "alex", "ops": [{"t": "x"}]}).encode() if method == "POST" else None
    status, data, _ = _req(server, method, path, body, _post_headers(server))
    assert status == 403 and "mini" in data.decode()


def test_every_key_the_page_can_send_is_accepted():
    """remote.html 的按鍵表（NAMED、CMD_KEYS、OPT_KEYS、按鍵列）每一個都要過得了 validate_ops，不然按了只會跳「沒送出」。"""
    page = remote.PAGE.read_text(encoding="utf-8")
    keys = set()
    for table in ("NAMED", "CMD_KEYS", "OPT_KEYS"):
        body = re.search(rf"const {table} = \{{([^}}]*)\}}", page).group(1)
        keys |= set(re.findall(r":\s*'([^']+)'", body))
    keys |= set(re.findall(r'data-k="([^"]+)"', page))
    keys |= {"M-Enter", "BTab", "C-_"}                                        # termKey 裡直接寫的
    assert {"C-u", "M-BSpace", "M-b"} <= keys
    remote.validate_ops([{"k": k} for k in sorted(keys)])


def test_page_is_self_contained_and_never_uses_innerhtml(server, let_me_in):
    status, data, resp = _req(server, "GET", "/remote")
    assert status == 200 and resp.getheader("Content-Type").startswith("text/html")
    assert "default-src 'none'" in resp.getheader("Content-Security-Policy")
    assert "img-src 'self'" in resp.getheader("Content-Security-Policy")       # favicon 從同源來
    page = data.decode()
    links = re.findall(r"<link[^>]*>", page)
    assert links == ['<link rel="icon" type="image/svg+xml" href="/favicon.svg">']   # 只有同源的 favicon
    assert not re.search(r"https?://|<script[^>]+src", page)                  # 手寫的：不載入任何外部東西
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in page                                          # 畫面內容可能來自 issue、網頁：只能走 textContent


@pytest.mark.parametrize("drop,change", [
    ("X-Alex-Remote", None),
    ("Origin", None),
    (None, {"Origin": "http://evil.example"}),
    (None, {"Content-Type": "text/plain"}),
    (None, {"Content-Type": "application/x-www-form-urlencoded"}),
])
def test_post_requires_same_origin_and_custom_header(server, let_me_in, tm, tmp_path, drop, change):
    out = _start_sink(tm, tmp_path)
    headers = {**_post_headers(server), **(change or {})}
    headers.pop(drop, None)
    body = json.dumps({"s": "s-t", "ops": [{"t": "x"}]}).encode()
    assert _req(server, "POST", "/remote/input", body, headers)[0] == 403
    time.sleep(0.1)
    assert not out.exists() or out.read_bytes() == b""


@needs_tmux
def test_post_input_end_to_end(server, let_me_in, tm, tmp_path):
    out = _start_sink(tm, tmp_path)
    body = json.dumps({"s": "s-t", "ops": [{"t": "你好;"}, {"k": "Enter"}]}, ensure_ascii=False).encode()
    status, data, _ = _req(server, "POST", "/remote/input", body, _post_headers(server))
    assert status == 200 and json.loads(data) == {"ok": True}
    want = "你好;\r".encode()
    assert _received(out, want) == want


@pytest.mark.parametrize("body,status", [
    (b"not json", 400),
    (b"[1]", 400),
    (json.dumps({"s": "other-project", "ops": [{"t": "x"}]}).encode(), 400),
    (json.dumps({"s": "s-t", "ops": [{"k": "kill-server"}]}).encode(), 400),
    (json.dumps({"s": "s-gone", "ops": [{"t": "x"}]}).encode(), 404),
])
@needs_tmux
def test_post_input_errors(server, let_me_in, tm, tmp_path, body, status):
    out = _start_sink(tm, tmp_path)
    assert _req(server, "POST", "/remote/input", body, _post_headers(server))[0] == status
    assert not out.exists() or out.read_bytes() == b""


def test_post_body_too_large_is_refused_before_reading(server, let_me_in):
    headers = {**_post_headers(server), "Content-Length": str(remote.MAX_BODY + 1)}
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=10)
    conn.putrequest("POST", "/remote/input", skip_host=True)
    conn.putheader("Host", f"127.0.0.1:{server}")
    for k, v in headers.items():
        conn.putheader(k, v)
    conn.endheaders()
    assert conn.getresponse().status == 400
    conn.close()


@needs_tmux
def test_stream_over_http_and_input_kicks_it(server, let_me_in, tm, tmp_path):
    tm("new-session", "-d", "-s", "s-keep", "cat")
    tm("new-session", "-d", "-s", "s-h", "-x", "30", "-y", "4", "cat")
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=10)
    conn.request("GET", "/remote/stream?s=s-h", headers={"Host": f"127.0.0.1:{server}"})
    resp = conn.getresponse()
    assert resp.status == 200 and resp.getheader("Content-Type").startswith("text/event-stream")
    assert resp.readline() == b"event: frame\n"
    assert json.loads(resp.readline().split(b"data: ", 1)[1])["size"] == [30, 4]
    resp.readline()
    started = time.monotonic()
    body = json.dumps({"s": "s-h", "ops": [{"t": "z"}]}).encode()
    assert _req(server, "POST", "/remote/input", body, _post_headers(server))[0] == 200
    while True:
        line = resp.readline()
        if line.startswith(b"data: ") and b'"z' in line:
            break
    assert time.monotonic() - started < 1.0                                   # 不用等閒置的輪詢週期
    resp.close()                                                              # HTTP/1.0：socket 在 response 手上
    conn.close()
    deadline = time.time() + 5
    while remote._stream_count and time.time() < deadline:                    # 瀏覽器走了，名額要還回來
        tm("send-keys", "-t", "=s-h:", "-l", "y")
        time.sleep(0.1)
    assert remote._stream_count == 0


def test_stream_slots_are_capped(monkeypatch):
    monkeypatch.setattr(remote, "_stream_count", remote.MAX_STREAMS)
    assert remote._claim_stream("alex", threading.Event()) is False


def test_stream_refuses_unknown_targets(server, let_me_in):
    assert _req(server, "GET", "/remote/stream?s=other-project")[0] == 404
    assert _req(server, "GET", "/remote/nope")[0] == 404


# ---------------------------------------------------------------------------
# 傳檔
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [
    ("EHWS_Results_Final.docx", "EHWS_Results_Final.docx"),
    ("../../etc/passwd", "passwd"),
    ("C:\\Users\\x\\報告.pdf", "報告.pdf"),
    (".env", "env"),
    ("..", "upload"),
    ("", "upload"),
    ("a\x00b\nc:d.txt", "a_b_c_d.txt"),
    ("e\u0301.txt", "\u00e9.txt"),                                         # macOS 給的 NFD → NFC
])
def test_upload_name(raw, want):
    assert remote.upload_name(raw) == want


def test_upload_name_long_keeps_extension():
    name = remote.upload_name("報" * 300 + ".docx")
    assert name.endswith(".docx") and len(name.encode()) <= 200


@pytest.fixture
def roomy(monkeypatch):
    monkeypatch.setattr(remote, "MIN_FREE_AFTER", 0)


def test_save_upload_never_overwrites(tmp_path, roomy):
    (tmp_path / "a.txt").write_bytes(b"old")
    (tmp_path / "a (1).txt").symlink_to(tmp_path / "nowhere")               # 壞掉的 symlink 也不能被寫穿
    got = remote.save_upload(io.BytesIO(b"new"), 3, tmp_path, "a.txt")
    assert got == tmp_path / "a (2).txt" and got.read_bytes() == b"new"
    assert (tmp_path / "a.txt").read_bytes() == b"old" and not (tmp_path / "nowhere").exists()
    assert not list(tmp_path.glob(".remote-upload-*"))


def test_save_upload_interrupted_leaves_nothing(tmp_path, roomy):
    with pytest.raises(ConnectionError):
        remote.save_upload(io.BytesIO(b"half"), 10, tmp_path, "x.bin")
    assert list(tmp_path.iterdir()) == []


def test_save_upload_keeps_room_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(remote.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=remote.MIN_FREE_AFTER + 5))
    with pytest.raises(ValueError, match="硬碟"):
        remote.save_upload(io.BytesIO(b"x" * 10), 10, tmp_path, "x.bin")
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def up_session(tm, tmp_path, monkeypatch, roomy):
    """一個工作目錄在 tmp_path/code/proj 的 session；只有 tmp_path/code 收檔。"""
    work = tmp_path / "code" / "proj"
    work.mkdir(parents=True)
    assert tm("new-session", "-d", "-s", "s-up", "-c", str(work), "cat").returncode == 0
    monkeypatch.setattr(remote, "UPLOAD_ROOTS", (tmp_path / "code",))
    return work.resolve()


@needs_tmux
def test_upload_dir_is_the_sessions_cwd_and_only_under_roots(up_session, tmp_path, monkeypatch):
    assert remote.upload_dir("s-up") == up_session
    with pytest.raises(LookupError):
        remote.upload_dir("s-gone")
    monkeypatch.setattr(remote, "UPLOAD_ROOTS", (tmp_path / "elsewhere",))
    with pytest.raises(ValueError, match="不收檔"):
        remote.upload_dir("s-up")


def _upload_headers(port):
    return {"Origin": f"http://127.0.0.1:{port}", "X-Alex-Remote": "1", "Content-Type": "application/octet-stream"}


def _upload_path(session, name):
    return "/remote/upload?" + urllib.parse.urlencode({"s": session, "name": name})


@needs_tmux
def test_upload_end_to_end(server, let_me_in, up_session):
    data = os.urandom(3 * remote.UPLOAD_CHUNK + 17)
    status, body, _ = _req(server, "POST", _upload_path("s-up", "報告 v2.docx"), data, _upload_headers(server))
    assert status == 200
    got = json.loads(body)
    assert got["path"] == str(up_session / "報告 v2.docx") and got["bytes"] == len(data)
    assert (up_session / "報告 v2.docx").read_bytes() == data
    status, body, _ = _req(server, "POST", _upload_path("s-up", "報告 v2.docx"), b"second", _upload_headers(server))
    assert status == 200 and json.loads(body)["name"] == "報告 v2 (1).docx"
    assert (up_session / "報告 v2.docx").read_bytes() == data                # 第一個沒被蓋掉
    status, body, _ = _req(server, "POST", _upload_path("s-up", "empty.txt"), b"", _upload_headers(server))
    assert status == 200 and (up_session / "empty.txt").read_bytes() == b""


@pytest.mark.parametrize("drop,change", [
    ("X-Alex-Remote", None),
    ("Origin", None),
    (None, {"Origin": "http://evil.example"}),
    (None, {"Content-Type": "application/json"}),
    (None, {"Content-Type": "multipart/form-data; boundary=x"}),
    (None, {"Content-Type": "text/plain"}),
])
@needs_tmux
def test_upload_requires_same_origin_custom_header_and_octet_stream(server, let_me_in, up_session, drop, change):
    headers = {**_upload_headers(server), **(change or {})}
    headers.pop(drop, None)
    assert _req(server, "POST", _upload_path("s-up", "x.txt"), b"x", headers)[0] == 403
    assert list(up_session.iterdir()) == []


@needs_tmux
def test_upload_refusals_say_why(server, let_me_in, up_session, tmp_path, monkeypatch):
    h = _upload_headers(server)
    status, body, _ = _req(server, "POST", _upload_path("s-gone", "x"), b"x" * 100_000, h)
    assert status == 404 and "不在" in body.decode()                         # 內容先讀掉才回：瀏覽器看得到理由
    assert _req(server, "POST", _upload_path("other-project", "x"), b"x", h)[0] == 400
    monkeypatch.setattr(remote, "UPLOAD_ROOTS", (tmp_path / "elsewhere",))
    status, body, _ = _req(server, "POST", _upload_path("s-up", "x"), b"x" * 100_000, h)
    assert status == 400 and "不收檔" in body.decode()
    assert list(up_session.iterdir()) == []


def test_upload_too_large_is_refused_before_reading(server, let_me_in):
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=10)
    conn.putrequest("POST", _upload_path("s-up", "big.bin"), skip_host=True)
    conn.putheader("Host", f"127.0.0.1:{server}")
    for k, v in {**_upload_headers(server), "Content-Length": str(remote.MAX_UPLOAD + 1)}.items():
        conn.putheader(k, v)
    conn.endheaders()
    assert conn.getresponse().status == 413
    conn.close()


@needs_tmux
def test_upload_cut_off_midway_leaves_nothing(server, let_me_in, up_session):
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=10)
    conn.putrequest("POST", _upload_path("s-up", "half.bin"), skip_host=True)
    conn.putheader("Host", f"127.0.0.1:{server}")
    for k, v in {**_upload_headers(server), "Content-Length": "100000"}.items():
        conn.putheader(k, v)
    conn.endheaders()
    conn.send(b"x" * 1000)
    conn.close()                                                              # 筆電闔上、網路斷了
    deadline = time.time() + 5
    while remote._upload_slots._value < remote.MAX_UPLOADS and time.time() < deadline:
        time.sleep(0.02)
    assert remote._upload_slots._value == remote.MAX_UPLOADS                  # 名額還回來了
    assert list(up_session.iterdir()) == []


def test_save_upload_refuses_a_temp_file_swapped_for_a_symlink(tmp_path, roomy):
    """傳的時候暫存檔被換成指向外面的 symlink：外面的檔案權限、內容都不能動，也不能交出一個指過去的名字。"""
    dest = tmp_path / "dest"
    dest.mkdir()
    outside = tmp_path / "secret"
    outside.write_bytes(b"s")
    outside.chmod(0o600)

    class Swapper(io.BytesIO):
        def read(self, n=-1):
            part = next(dest.glob(".remote-upload-*"))
            part.unlink()
            part.symlink_to(outside)
            return super().read(n)

    with pytest.raises(OSError, match="換掉"):
        remote.save_upload(Swapper(b"abc"), 3, dest, "a.txt")
    assert outside.stat().st_mode & 0o777 == 0o600 and outside.read_bytes() == b"s"
    assert list(dest.iterdir()) == []


def test_upload_when_full_answers_at_once_without_reading_the_body(server, let_me_in, monkeypatch):
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(remote, "_upload_slots", slots)
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
    conn.putrequest("POST", _upload_path("s-up", "x.bin"), skip_host=True)
    conn.putheader("Host", f"127.0.0.1:{server}")
    for k, v in {**_upload_headers(server), "Content-Length": "1000000"}.items():
        conn.putheader(k, v)
    conn.endheaders()                                                         # 一個 byte 都沒送
    started = time.monotonic()
    assert conn.getresponse().status == 503
    assert time.monotonic() - started < 2
    conn.close()
