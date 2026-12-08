"""從 Discord 對 Alex 自己的 Claude Code session 下指令：/compact、/context、/usage…

slash command 只有打在終端機輸入框才會執行；Discord 訊息是以對話內容送進 session 的，
Alex 自己按不到。所以 Alex 呼叫 alex_events 的 `session_command` 工具，這裡開一條背景
thread：等 Alex 這一輪結束、輸入框是空的，用 tmux 把指令打進去，把畫面結果貼回 Discord。

只放行 COMMANDS 與 KEYS（回答畫面上開著的選單）；只有 owner 開口才用（session/CLAUDE.md）。
2026-10-26 在 mini 上實測（Claude Code 2.1.310）：
- 打完 `/context` 按一次 Enter 就執行（自動完成選單會選中完全相符的那一項）
- `/usage` 是互動面板，要按 Esc 才關；面板上按 f 會「修」東西，所以抓完一定只按 Esc
- 輸入框裡的暗色字（SGR 2）是 Claude Code 自己的建議，不是有人打的字
- 清輸入框要用退格鍵；C-u 清不掉
"""
from __future__ import annotations

import fcntl
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass

from hub import common

TMUX = "/opt/homebrew/bin/tmux"


@dataclass(frozen=True)
class Command:
    text: str            # 打進輸入框的字
    panel: bool          # 會開互動面板：抓完要按 Esc 關
    timeout: int         # 等結果最多幾秒
    takes_args: bool = False
    max_args: int = 300


COMMANDS = {
    "compact": Command("/compact", panel=False, timeout=900, takes_args=True),
    "context": Command("/context", panel=False, timeout=60),
    "usage": Command("/usage", panel=True, timeout=60),
    "status": Command("/status", panel=True, timeout=30),
    "mcp": Command("/mcp", panel=True, timeout=30),
    "remote-control": Command("/remote-control", panel=False, timeout=60),
    # 帶參數直接設定；不帶會開選單。Claude Code 會把它存成 mini 上新 session 的預設
    "model": Command("/model", panel=False, timeout=30, takes_args=True),
    "effort": Command("/effort", panel=False, timeout=30, takes_args=True),
    # /goal <條件>：設好就馬上開始做，做到條件成立才停（Stop hook），所以只等確認那一行、不等它做完。
    # /goal clear 取消；只打 /goal 會開狀態面板（GOAL_STATUS，要按 Esc 關）。2026-11-17 在 2.1.326 實測
    "goal": Command("/goal", panel=False, timeout=12, takes_args=True, max_args=1000),
}
GOAL_STATUS = Command("/goal", panel=True, timeout=10)
ALIASES = {"ctx": "context", "rc": "remote-control", "cost": "usage"}
KEYS = {"esc": "Escape", "enter": "Enter", "up": "Up", "down": "Down", "tab": "Tab",
        **{str(i): str(i) for i in range(1, 10)}}

BUSY_MARKERS = ("esc to interrupt", "Compacting conversation")
# 2.1.310 的 spinner 不一定寫 esc to interrupt（10/26 實測）：跑的時候是
# 「✳ Fiddle-faddling… (1m 3s · ↓ 4.5k tokens · thinking with high effort)」，
# 跑完變成「✻ Baked for 6s · done 2:43 AM」。所以認「…（經過時間」這個形狀。
_SPINNER = re.compile(r"…\s*\((?:\d+h\s*)?(?:\d+m\s*)?\d+s\b")
WAIT_IDLE_S = 20 * 60
POLL_S = 3.0
_GRID = re.compile(r"[⛀⛁⛂⛃⛶⛝]\s?")
_BLOCKS_ONLY = re.compile(r"^[\s█▀▄▌▐░▒▓■▪]+$")
_CSI = re.compile(r"\x1b\[([0-9;:?]*)([ -/]*)([@-~])")
_lock = threading.Lock()


def usage_text() -> str:
    names = ["/" + n for n in COMMANDS] + [f"/{a}（＝/{t}）" for a, t in ALIASES.items()]
    return "、".join(names) + "、/key esc|enter|up|down|tab|1-9"


def parse(raw: str) -> tuple[str, str, Command | None]:
    """("command", 要打的字, Command) 或 ("key", tmux 鍵名, None)；不認得就 ValueError。"""
    text = " ".join((raw or "").split())                 # 換行收成空白：不能借參數多按一次 Enter
    head, _, rest = text.lstrip("/!").partition(" ")
    name = head.lower()
    if name == "key":
        key = KEYS.get(rest.strip().lower())
        if not key:
            raise ValueError(f"/key 只能按：{'、'.join(KEYS)}")
        return "key", key, None
    cmd = COMMANDS.get(ALIASES.get(name, name))
    if not cmd:
        raise ValueError(f"不支援「{head}」。可用：{usage_text()}")
    rest = "".join(ch for ch in rest if ch.isprintable()).strip()
    if rest and not cmd.takes_args:
        raise ValueError(f"{cmd.text} 不吃參數")
    if len(rest) > cmd.max_args:
        raise ValueError(f"參數太長（上限 {cmd.max_args} 字）")
    if cmd is COMMANDS["goal"] and not rest:
        cmd = GOAL_STATUS
    return "command", f"{cmd.text} {rest}" if rest else cmd.text, cmd


# ---------------------------------------------------------------------------
# 讀畫面（純函式，有測試）
# ---------------------------------------------------------------------------

def strip_ansi(text: str) -> str:
    return _CSI.sub("", text)


def typed_input(raw_line: str) -> str:
    """輸入框那一行裡真的有人打的字。暗色（SGR 2）是 Claude Code 的建議文字，不算。"""
    out: list[str] = []
    dim, pos = False, 0
    for m in _CSI.finditer(raw_line):
        if not dim:
            out.append(raw_line[pos:m.start()])
        pos = m.end()
        if m.group(3) != "m":
            continue
        params = re.split("[;:]", m.group(1)) if m.group(1) else ["0"]
        i = 0
        while i < len(params):
            p = params[i] or "0"
            if p in ("38", "48", "58"):                    # 顏色：後面的 5;n／2;r;g;b 不是屬性
                nxt = params[i + 1] if i + 1 < len(params) else ""
                i += 3 if nxt == "5" else 5 if nxt == "2" else 1
                continue
            if p == "2":
                dim = True
            elif p in ("0", "22"):
                dim = False
            i += 1
    if not dim:
        out.append(raw_line[pos:])
    text = "".join(out).strip()
    return text[1:].strip() if text.startswith("❯") else text


def _is_sep(line: str) -> bool:
    """分隔線。用 `-n` 取名的 session（worker、具名 session）會把名字畫在上面那條：`──── s-demo ─`。"""
    s = line.strip()
    return s.count("─") >= 20 and s.startswith("─") and s.endswith("─")


def screen_info(raw: str) -> dict:
    """{"input_box": 輸入框在不在, "typed": 框裡有人打的字, "busy": Alex 正在跑}。

    輸入框＝上下各一條分隔線夾著、以 ❯ 開頭的那一行（自動完成選單裡的 ❯ 有縮排）。
    忙不忙只看輸入框正上方幾行：對話紀錄裡也可能出現 "esc to interrupt" 這幾個字。"""
    raw_lines = raw.splitlines()
    plain = [strip_ansi(line) for line in raw_lines]
    idx = None
    for i in range(len(plain) - 2, 0, -1):
        if plain[i].startswith("❯") and _is_sep(plain[i - 1]) and _is_sep(plain[i + 1]):
            idx = i
            break
    near = plain[max(0, idx - 8):idx] if idx is not None else plain[-15:]
    return {
        "input_box": idx is not None,
        "typed": typed_input(raw_lines[idx]) if idx is not None else None,
        "busy": any(_SPINNER.search(line) or any(m in line for m in BUSY_MARKERS) for line in near),
    }


def extract_result(history: str, typed: str, panel: bool) -> str:
    """從畫面紀錄裡拿出指令的輸出：最後一次出現「❯ <指令>」之後，到輸入框（或畫面底）為止。"""
    plain = [strip_ansi(line).rstrip() for line in history.splitlines()]
    start = None
    for i in range(len(plain) - 1, -1, -1):
        if typed and plain[i].startswith("❯") and plain[i][1:].strip() == typed:
            start = i + 1
            break
    # 找不到那一行（/compact 完會清畫面、按鍵沒有回顯）：拿畫面最後一段
    body = plain[start:] if start is not None else plain[-60:]
    if not panel:
        for j, line in enumerate(body):
            if _is_sep(line):
                body = body[:j]
                break
    keep = []
    for line in body:
        line, grid = _GRID.subn("", line)
        line = "  " + line.strip() if grid else line.rstrip()   # /context 的格子圖拿掉，只留文字
        if not line.strip() or _BLOCKS_ONLY.match(line) or _is_sep(line):
            continue
        if "bypass permissions" in line or line.strip().startswith("owner@"):
            continue                                       # 底下的狀態列
        keep.append(line)
    return "\n".join(keep if start is not None else keep[-20:])


def format_post(typed: str, body: str, note: str = "") -> str:
    body = body or "（畫面上沒有抓到輸出）"
    if len(body) > 1800:
        body = body[:1800].rsplit("\n", 1)[0] + "\n…（截斷）"
    return f"🖥️ `{typed}`{note}\n```\n{body}\n```"


# ---------------------------------------------------------------------------
# tmux
# ---------------------------------------------------------------------------

def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([TMUX, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=dict(os.environ, PATH=common.PATH), timeout=15)


def _capture(escapes: bool = False, history: int = 0, target: str | None = None) -> str:
    args = ["capture-pane", "-p", "-J", "-t", common.tmux_pane(target or common.TMUX_SESSION)]
    if escapes:
        args.append("-e")
    if history:
        args += ["-S", f"-{history}"]
    proc = _tmux(*args)
    return proc.stdout if proc.returncode == 0 else ""


def _wait_until_idle(deadline: float, target: str | None = None) -> str | None:
    """等到連續兩次看到「輸入框在、沒在跑」。回傳 None＝可以打；否則是不打的理由。"""
    calm, began = 0, time.time()
    while time.time() < deadline:
        info = screen_info(_capture(escapes=True, target=target))
        if info["input_box"] and not info["busy"]:
            if info["typed"]:
                return "輸入框裡有字（可能有人在終端機打字），這次不執行"
            calm += 1
            if calm >= 2:
                return None
        else:
            calm = 0
        time.sleep(POLL_S)
    who = "Alex" if not target or target == common.TMUX_SESSION else f"`{target}`"
    waited = max(1, round((time.time() - began) / 60))
    return f"等了 {waited} 分鐘，{who} 還在忙（或畫面上開著選單），沒有執行"


def _wait_for_result(cmd: Command, target: str | None = None) -> bool:
    """等輸出停下來：不在跑、畫面連續兩次一樣。逾時回 False。"""
    time.sleep(2)
    deadline = time.time() + cmd.timeout
    last, same = None, 0
    while time.time() < deadline:
        raw = _capture(escapes=True, target=target)
        info = screen_info(raw)
        settled = not info["busy"] and (info["input_box"] or cmd.panel)
        plain = strip_ansi(raw)
        same = same + 1 if (settled and plain == last) else 0
        if same >= 2:
            return True
        last = plain
        time.sleep(2)
    return False


def busy(target: str | None = None) -> bool:
    return screen_info(_capture(escapes=True, target=target))["busy"]


def _pane_lock(session: str) -> int | None:
    """跨行程的鎖（拿到回 fd，關掉就放開；別人拿著回 None）。hubd（/compact、自動壓縮）和 event_channel
    （Alex 的 session_command）是兩個行程，各自的 threading.Lock 擋不到對方：兩邊同時看到閒著，
    字會打在一起、Enter 按進別人的畫面（資安審查 2026-11-22）。"""
    path = common.STATE_DIR / f"pane-{re.sub(r'[^A-Za-z0-9_-]', '_', session)}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def execute(typed: str, cmd: Command, target: str | None = None,
            wait_idle_s: float = WAIT_IDLE_S) -> tuple[str | None, bool, str]:
    """等 idle → 打進去 → 等輸出停 → 抓結果。回傳 (不執行的理由, 跑完了沒, 輸出)。
    同一個 session 一次只有一個在打（_pane_lock，跨行程）。"""
    session = target or common.TMUX_SESSION
    fd = _pane_lock(session)
    if fd is None:
        return "另一個指令正在打進這個 session，這個先不執行", False, ""
    try:
        reason = _wait_until_idle(time.time() + wait_idle_s, target)
        if reason:
            return reason, False, ""
        _tmux("send-keys", "-t", common.tmux_pane(session), "-l", typed)
        time.sleep(1.0)
        _tmux("send-keys", "-t", common.tmux_pane(session), "Enter")
        finished = _wait_for_result(cmd, target)
        body = extract_result(_capture(history=300, target=target), typed, cmd.panel)
        if cmd.panel:
            _tmux("send-keys", "-t", common.tmux_pane(session), "Escape")
        return None, finished, body
    finally:
        os.close(fd)


def press(key: str, target: str | None = None) -> None:
    _tmux("send-keys", "-t", common.tmux_pane(target or common.TMUX_SESSION), key)


_SPINNER_NOISE = re.compile(r"\s*·?\s*esc to interrupt\s*", re.I)


def peek(target: str | None = None, lines: int = 8) -> tuple[bool, str]:
    """(在不在跑, 輸入框上面最後幾行)。給 Discord 的 /peek：Alex 忙的時候它自己回不了話。"""
    raw = _capture(escapes=True, target=target)
    info = screen_info(raw)
    plain = [strip_ansi(line).rstrip() for line in raw.splitlines()]
    end = len(plain)
    for i in range(len(plain) - 2, 0, -1):
        if plain[i].startswith("❯") and _is_sep(plain[i - 1]) and _is_sep(plain[i + 1]):
            end = i - 1
            break
    keep = []
    for line in plain[:end]:
        if not line.strip() or _is_sep(line) or _BLOCKS_ONLY.match(line):
            continue
        line = _SPINNER_NOISE.sub(" ", line).rstrip()
        keep.append(line if len(line) <= 140 else line[:139] + "…")
    return info["busy"], "\n".join(keep[-lines:])


def run(kind: str, typed: str, cmd: Command | None, chat_id: str | None,
        post=common.discord_post) -> None:
    """背景執行一個指令，結果貼回 Discord。一次只跑一個。"""
    if not _lock.acquire(blocking=False):
        post("上一個 session 指令還沒跑完，這個先不執行。", chat_id)
        return
    try:
        if kind == "key":
            if screen_info(_capture(escapes=True))["input_box"]:
                post(f"畫面上沒有開著的選單，不按 {typed}。", chat_id)
                return
            _tmux("send-keys", "-t", common.TMUX_SESSION, typed)
            time.sleep(2)
            post(format_post(f"按 {typed}", extract_result(_capture(), "", panel=False)), chat_id)
            return
        reason, finished, body = execute(typed, cmd)
        if reason:
            post(f"🖥️ `{typed}`：{reason}。", chat_id)
            return
        post(format_post(typed, body, "" if finished else "（還沒跑完，先貼目前畫面）"), chat_id)
    except Exception as exc:
        post(f"🖥️ `{typed}` 執行失敗：{type(exc).__name__}: {exc}", chat_id)
    finally:
        _lock.release()


def start(raw: str, chat_id: str | None) -> str:
    """給 alex_events 工具用：檢查指令、丟到背景、馬上回覆。"""
    kind, typed, cmd = parse(raw)
    chat = chat_id if (chat_id or "").isdigit() else None
    threading.Thread(target=run, args=(kind, typed, cmd, chat), daemon=True).start()
    if kind == "key":
        return f"已排入：按 {typed}。結果會直接貼到 Discord。"
    return (f"已排入：{typed}。會等你這一輪結束才打進輸入框，結果直接貼到 Discord——"
            "你看不到結果，回 owner 一句「這輪結束後執行」就結束這一輪。")
