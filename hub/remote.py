"""手寫的終端遙控器：在瀏覽器裡看、操作 tmux 裡的 Claude Code（/remote）。

只用標準函式庫＋一頁手寫的 HTML（remote.html），沒有 xterm.js、ttyd、WebSocket。
tmux 本身就是終端模擬器，所以這裡不用解 VT：

    畫面  capture-pane -e 抓算好的格子 → 解 SGR → 只傳變過的列（SSE）→ 瀏覽器畫
    按鍵  瀏覽器 POST → send-keys -H（逐 byte 送，tmux 不解析內容）／paste-buffer -p

誰能用（authorize）：連線來源要是**同一個 Tailscale 帳號的另一台裝置**。
mini 自己（127.0.0.1、自己的 Tailscale IP）一律拒絕——Alex、worker、具名 session 都跑在 mini 上，
不能讓它們透過這裡往彼此的輸入框打字。身分走 `tailscale whois`，查不到就拒絕。

瀏覽器那一側的防線：Host 白名單擋 DNS rebinding（host_ok，整個儀表板共用）；
POST 要有同源 Origin＋自訂 header＋JSON（傳檔是 octet-stream），別的網頁送不出來。

傳檔（/remote/upload）：瀏覽器那台的檔案 → 這個 session 的工作目錄（tmux 的 pane_current_path），
只收 ~/code、~/worktrees、/tmp 底下的目錄；同名加 (1)、(2)，絕不覆蓋；傳到一半斷了不留半個檔。

開新的（/remote/new）：跟 /session new 一樣開一個具名 session（同樣的上限和檢查），加上次數限制。

輸入的內容不進 log，只記誰在什麼時候動了哪個 session。
"""
from __future__ import annotations

import functools
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from pathlib import Path

from hub import common, session_ctl

TMUX_CMD = [session_ctl.TMUX]
TAILSCALE = common.tailscale_bin()
PAGE = Path(__file__).resolve().parent / "remote.html"
FIT_FILE = common.STATE_DIR / "remote_fit.json"

# 只開放 hub 自己開的 session；mini 上其他專案的 tmux 不在這裡
TARGET_RE = re.compile(r"alex|s-[A-Za-z0-9_-]{1,40}|(?:diag|fix)-\d+-\d{8}")
TAILNET = ipaddress.ip_network("100.64.0.0/10")

META_FMT = "#{cursor_x} #{cursor_y} #{cursor_flag} #{pane_width} #{pane_height} #{mouse_sgr_flag}"
KEYS = frozenset({"Enter", "Escape", "Tab", "BTab", "BSpace", "DC", "Up", "Down", "Left", "Right",
                  "Home", "End", "PPage", "NPage", "M-Enter", "M-BSpace", "C-_"})
# C-x：Claude Code 的 C-u 刪到行首、C-k 刪到行尾、C-a／C-e 行首行尾、C-w 刪一個字；C-_ 復原。
# M-x：M-b／M-f 跳一個字、M-d 往後刪一個字、M-p 換模型（2026-11-19 對 Claude Code 2.1.329 實測）
_MOD_KEY = re.compile(r"[CM]-[a-z]")
_TEXT_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# 貼上要留換行和 tab，其他控制字元（尤其 ESC）一律拿掉：
# 內容裡的 \x1b[201~ 會提早結束 bracketed paste，後面的字就變成「打字」、換行就變成 Enter
_PASTE_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

MAX_BODY = 256_000
MAX_TEXT = 4_096
MAX_PASTE = 200_000
MAX_OPS = 256
MAX_WHEEL = 8
MAX_STREAMS = 8
HEARTBEAT_S = 5.0                        # 瀏覽器超過兩次沒收到就當斷線、重連（筆電睡醒、換網路）
WHOIS_TTL_S = 60.0
FIT_GRACE_S = 30.0                       # 瀏覽器這麼久沒續約（手機鎖屏、關分頁）就把視窗還原
FIT_COLS = (40, 300)
FIT_ROWS = (12, 100)
AUDIT_EVERY_S = 60.0


# ---------------------------------------------------------------------------
# 解 capture-pane -e（純函式）
# ---------------------------------------------------------------------------
# 一格的樣式：(前景, 背景, 屬性)。顏色是 None（預設）、0-255 或 "#rrggbb"。
BOLD, DIM, ITALIC, UNDERLINE, REVERSE, STRIKE = 1, 2, 4, 8, 16, 32
DEFAULT_STYLE: tuple = (None, None, 0)
_ATTR_ON = {"1": BOLD, "2": DIM, "3": ITALIC, "4": UNDERLINE, "7": REVERSE, "9": STRIKE, "21": UNDERLINE}
_ATTR_OFF = {"22": BOLD | DIM, "23": ITALIC, "24": UNDERLINE, "27": REVERSE, "29": STRIKE}
_TOKEN = re.compile(r"\x1b\[([0-9;:?]*)[ -/]*([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]|[\x00-\x1f\x7f]")


def _extended_color(parts: list[str], i: int) -> tuple[object, int]:
    """parts[i] 是 38／48／58：回傳 (顏色, 吃掉幾個參數)。不合法就 (None, 剩下全部)。"""
    mode = parts[i + 1] if i + 1 < len(parts) else ""
    try:
        if mode == "5":
            return max(0, min(255, int(parts[i + 2]))), 3
        if mode == "2":
            r, g, b = (max(0, min(255, int(p))) for p in parts[i + 2:i + 5])
            return f"#{r:02x}{g:02x}{b:02x}", 5
    except (IndexError, ValueError):
        pass
    return None, len(parts)


def _colon_color(sub: list[str]) -> object:
    """38:5:n 和 38:2:[colorspace]:r:g:b。"""
    try:
        if sub[1] == "5":
            return max(0, min(255, int(sub[2])))
        if sub[1] == "2":
            r, g, b = (max(0, min(255, int(p or 0))) for p in sub[-3:])
            return f"#{r:02x}{g:02x}{b:02x}"
    except (IndexError, ValueError):
        pass
    return None


def apply_sgr(params: str, style: tuple) -> tuple:
    fg, bg, attrs = style
    parts = params.split(";") if params else ["0"]
    i = 0
    while i < len(parts):
        p = parts[i] or "0"
        if ":" in p:                                       # 冒號形式：4:3（波浪底線）、38:2::r:g:b
            sub = p.split(":")
            if sub[0] == "38":
                fg = _colon_color(sub)
            elif sub[0] == "48":
                bg = _colon_color(sub)
            elif sub[0] == "4":
                attrs = attrs & ~UNDERLINE if sub[1] == "0" else attrs | UNDERLINE
            i += 1
            continue
        if p == "0":
            fg, bg, attrs = DEFAULT_STYLE
        elif p in _ATTR_ON:
            attrs |= _ATTR_ON[p]
        elif p in _ATTR_OFF:
            attrs &= ~_ATTR_OFF[p]
        elif p in ("38", "48", "58"):
            color, used = _extended_color(parts, i)
            if p == "38":
                fg = color
            elif p == "48":
                bg = color
            i += used
            continue
        elif p == "39":
            fg = None
        elif p == "49":
            bg = None
        elif p.isdigit():
            n = int(p)
            if 30 <= n <= 37:
                fg = n - 30
            elif 40 <= n <= 47:
                bg = n - 40
            elif 90 <= n <= 97:
                fg = n - 90 + 8
            elif 100 <= n <= 107:
                bg = n - 100 + 8
        i += 1
    return fg, bg, attrs


def cell_kind(ch: str) -> int:
    """這個字在畫面上怎麼排：0＝字型裡一定有、剛好一格，直接接著畫；
    1、2＝固定佔 1、2 格（CJK、emoji、⏺ 這類符號會用別的字型，寬度不準，不固定的話整列會歪）。"""
    o = ord(ch)
    if o < 0x250 or 0x2500 <= o <= 0x259F:
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _is_zero_width(ch: str) -> bool:
    return unicodedata.category(ch) in ("Mn", "Me", "Cf")


def _run_key(run: list) -> tuple:
    if len(run) == 1:
        return (None, None, 0, 0)
    return (run[1], run[2], run[3], run[4] if len(run) > 4 else 0)


def _append_text(runs: list, text: str, style: tuple) -> None:
    """把一段字接到 runs 後面。run 有三種：[字]（全部預設）、[字, 前景, 背景, 屬性]、
    [[格, 格…], 前景, 背景, 屬性, 每格寬度]。"""
    for ch in text:
        if runs and _is_zero_width(ch):                    # 組合字元：黏在前一格上
            last = runs[-1]
            if isinstance(last[0], list):
                last[0][-1] += ch
            else:
                last[0] += ch
            continue
        kind = cell_kind(ch)
        if runs and _run_key(runs[-1]) == (*style, kind):
            if kind:
                runs[-1][0].append(ch)
            else:
                runs[-1][0] += ch
        elif kind:
            runs.append([[ch], *style, kind])
        elif style == DEFAULT_STYLE:
            runs.append([ch])
        else:
            runs.append([ch, *style])


@functools.lru_cache(maxsize=1024)                         # 大部分的列沒變；回傳值不可以改
def parse_row(line: str, style: tuple) -> tuple[list, tuple]:
    """一列 capture-pane -e 的輸出 → (runs, 列尾的樣式)。tmux 不會在列尾歸零，樣式要帶到下一列。"""
    runs: list = []
    pos = 0
    for m in _TOKEN.finditer(line):
        if m.start() > pos:
            _append_text(runs, line[pos:m.start()], style)
        pos = m.end()
        if m.group(2) == "m":
            style = apply_sgr(m.group(1), style)
    if pos < len(line):
        _append_text(runs, line[pos:], style)
    return runs, style


def parse_snapshot(raw: str) -> dict:
    """capture-pane＋display-message 的輸出 → {"size", "cursor", "mouse", "rows"}。"""
    lines = raw.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    cx, cy, cursor_on, width, height, mouse = (int(v or 0) for v in lines.pop().split(" "))
    rows: list = []
    style = DEFAULT_STYLE
    for line in lines[:height]:
        runs, style = parse_row(line, style)
        rows.append(runs)
    rows.extend([] for _ in range(height - len(rows)))
    return {"size": [width, height], "cursor": [cx, cy, cursor_on], "mouse": mouse, "rows": rows}


def diff_frame(prev: dict | None, cur: dict) -> dict | None:
    """跟上一個畫面比，只留變過的列。沒有上一個（或尺寸變了）就整個送。什麼都沒變回 None。"""
    if prev is None or prev["size"] != cur["size"]:
        changed = dict(enumerate(cur["rows"]))
        full = True
    else:
        changed = {i: row for i, (row, old) in enumerate(zip(cur["rows"], prev["rows"])) if row != old}
        full = False
    if not changed and not full and prev["cursor"] == cur["cursor"] and prev["mouse"] == cur["mouse"]:
        return None
    return {"size": cur["size"], "cursor": cur["cursor"], "mouse": cur["mouse"], "rows": changed}


_CHOICE = re.compile(r"^\s*❯\s*\d+\.\s")              # 權限確認、問答、選單：「❯ 1. Yes」
_BG_SHELLS = re.compile(r"·\s*(\d+) shells?\b")          # 底下那列：「⏵⏵ bypass permissions on · 1 shell · ← 2 agents」
STATES = ("busy", "ask", "idle", "other")


def _input_box(plain: list[str]) -> tuple[int, int] | None:
    """輸入框上下兩條分隔線的列號。多行、折行的草稿也認得（session_ctl.screen_info 只認一列的）。
    下面只能剩底下那幾列（模式、指令自動完成、背景 agent 清單）：對話紀錄裡碰巧長得像的不算。"""
    for top in range(len(plain) - 2, -1, -1):
        if not (session_ctl._is_sep(plain[top]) and plain[top + 1].startswith("❯")):
            continue
        for bottom in range(top + 2, min(len(plain), top + 42)):
            if session_ctl._is_sep(plain[bottom]):
                if sum(1 for line in plain[bottom + 1:] if line.strip()) <= 14:   # 底下：模式、指令自動完成、背景 agent 清單
                    return top, bottom
                break
    return None


def screen_state(screen: str) -> dict:
    """給分頁和狀態列的一句話：busy 執行中、ask 畫面上有選項等你選、idle 閒著、other 沒看到輸入框（啟動中、開著面板）。
    bg＝背景還有幾個 shell 在跑（閒著不代表做完了）。screen 是 capture-pane -e 的輸出，不含最後的 META 列。"""
    plain = [session_ctl.strip_ansi(line) for line in screen.split("\n")]
    box = _input_box(plain)
    near = plain[max(0, box[0] - 8):box[0]] if box else plain[-15:]   # 忙不忙只看輸入框正上方：對話紀錄裡也可能有那幾個字
    busy = any(session_ctl._SPINNER.search(line) or any(m in line for m in session_ctl.BUSY_MARKERS) for line in near)
    if box is None and any(_CHOICE.match(line) for line in plain[-25:]):
        state = "ask"
    elif busy:
        state = "busy"
    else:
        state = "idle" if box else "other"
    footer = plain[box[1] + 1:] if box else [line for line in plain if line.strip()][-3:]
    bg = 0
    for line in footer:
        m = _BG_SHELLS.search(line)
        if m:
            bg = int(m.group(1))
            break
    return {"state": state, "bg": bg}


def next_interval(since_input: float, since_change: float) -> float:
    """下一次抓畫面要等多久：剛按鍵要跟手，畫面在動就順順的，沒事就慢下來（一次 capture 約 10ms）。"""
    if since_input < 1.5:
        return 0.04
    if since_change < 5.0:
        return 0.15
    return 0.4


# ---------------------------------------------------------------------------
# 誰能用
# ---------------------------------------------------------------------------

def host_ok(host_header: str | None) -> bool:
    """擋 DNS rebinding：壞人網域解析到這台時，瀏覽器送的 Host 是壞人的網域。
    放行 loopback、tailnet IP、MagicDNS（xxx.ts.net 或沒有點的短名）；公開網域一律不行。"""
    if not host_header:
        return False
    try:
        host = urllib.parse.urlsplit(f"//{host_header}").hostname or ""
    except ValueError:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return bool(host) and ("." not in host or host.endswith(".ts.net"))
    return ip.is_loopback or (ip.version == 4 and ip in TAILNET)


_whois_cache: dict[str, tuple[float, str | None]] = {}


def whois(ip: str) -> str | None:
    """這個 tailnet IP 是誰（Tailscale 帳號）。查不到回 None；成功才快取。"""
    hit = _whois_cache.get(ip)
    if hit and time.monotonic() - hit[0] < WHOIS_TTL_S:
        return hit[1]
    try:
        # Mac App 這支執行檔同時是 GUI 和 CLI，靠有沒有 SHLVL 判斷是不是從 shell 叫的。launchd 底下沒有 shell，
        # 不帶的話會印「The Tailscale GUI failed to start」而且 rc=0（2026-11-05 上線才抓到，從 ssh 跑都正常）
        proc = subprocess.run([TAILSCALE, "whois", "--json", ip], capture_output=True, text=True, timeout=5,
                              env=dict(os.environ, SHLVL="1"))
        login = json.loads(proc.stdout)["UserProfile"]["LoginName"] if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        login = None
    if login:
        _whois_cache[ip] = (time.monotonic(), login)
    return login


def authorize(peer: str, local: str) -> str | None:
    """None＝可以用；否則是拒絕的理由。peer＝連線來源，local＝這條連線連到我們的哪個 IP。"""
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return "看不懂連線來源"
    if ip.is_loopback or peer == local:
        return "mini 上的程式不能用遙控器，請從自己的另一台裝置連"
    if ip.version != 4 or ip not in TAILNET:
        return "只接受 tailnet 裡的裝置"
    owner, who = whois(local), whois(peer)
    if not owner or not who:
        return "查不到 Tailscale 身分"
    if who != owner:
        return "這台裝置不是同一個 Tailscale 帳號"
    return None


# ---------------------------------------------------------------------------
# tmux
# ---------------------------------------------------------------------------

def _tmux(*args: str, stdin: str | None = None, timeout: float = 5) -> subprocess.CompletedProcess:
    return subprocess.run([*TMUX_CMD, *args], input=stdin, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=dict(os.environ, PATH=common.PATH), timeout=timeout)


def label(name: str) -> str:
    if name.startswith("s-"):
        return name[2:]
    m = re.fullmatch(r"(diag|fix)-(\d+)-\d+", name)
    return f"{m.group(1)} #{m.group(2)}" if m else name


def targets(with_state: bool = True) -> list[dict]:
    proc = _tmux("list-sessions", "-F", "#{session_name}")
    names = [n for n in proc.stdout.split("\n") if n and TARGET_RE.fullmatch(n)] if proc.returncode == 0 else []
    names.sort(key=lambda n: (n != "alex", not n.startswith("s-"), n))
    out, slow = [], False
    for n in names:
        item = {"name": n, "label": label(n)}
        if with_state:
            item.update(state=None, bg=0)                  # 不知道就是不知道，不要猜
            if not slow:
                try:
                    item.update(_state_of(n) or {})
                except subprocess.SubprocessError:
                    slow = True                            # tmux 一時沒回：後面的也先不抓，不然一次輪詢要等 3 秒 × N，請求一直疊上去
        out.append(item)
    return out


def _state_of(name: str) -> dict | None:
    """一個 session 現在的狀態（分頁上的點）。session 不在了回 None；tmux 逾時丟 SubprocessError。"""
    proc = _tmux("capture-pane", "-p", "-e", "-t", common.tmux_pane(name), timeout=3)
    return screen_state(proc.stdout) if proc.returncode == 0 else None


def capture(name: str) -> str | None:
    """整個畫面＋游標等資訊（同一次 tmux 呼叫，不會對不上）。session 不在了回 None。"""
    tgt = common.tmux_pane(name)
    proc = _tmux("capture-pane", "-p", "-e", "-N", "-t", tgt, ";", "display-message", "-p", "-t", tgt, META_FMT)
    return proc.stdout if proc.returncode == 0 else None


def validate_ops(ops) -> list[dict]:
    """瀏覽器送來的操作。不合規矩就 ValueError，整批不執行。"""
    if not isinstance(ops, list) or not ops or len(ops) > MAX_OPS:
        raise ValueError("ops 要是 1 到 256 個操作")
    clean: list[dict] = []
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("操作格式不對")
        if isinstance(op.get("t"), str):
            if len(op["t"]) > MAX_TEXT:
                raise ValueError("一次打太多字")
            clean.append({"t": _TEXT_CTRL.sub("", op["t"])})
        elif isinstance(op.get("k"), str):
            if op["k"] not in KEYS and not _MOD_KEY.fullmatch(op["k"]):
                raise ValueError(f"不支援的按鍵：{op['k'][:20]}")
            clean.append({"k": op["k"]})
        elif isinstance(op.get("p"), str):
            if len(op["p"]) > MAX_PASTE:
                raise ValueError("貼上的內容太長")
            text = _PASTE_CTRL.sub("", op["p"].replace("\r\n", "\n").replace("\r", "\n"))
            clean.append({"p": text, "enter": op.get("enter") is True})
        elif type(op.get("w")) is int and op["w"] != 0:
            clean.append({"w": max(-MAX_WHEEL, min(MAX_WHEEL, op["w"]))})
        else:
            raise ValueError("看不懂這個操作")
    return clean


def hex_args(text: str) -> list[str]:
    return [f"{b:02x}" for b in text.encode("utf-8")]


def _send_literal(tgt: str, text: str) -> bool:
    # -H：逐 byte 送，tmux 不解析內容。-l 會吃掉結尾的 ;（tmux 當成指令分隔，2026-11-05 實測）
    return not text or _tmux("send-keys", "-t", tgt, "-H", *hex_args(text)).returncode == 0


def _wheel(tgt: str, n: int) -> bool:
    """n<0 往上。程式開了滑鼠模式就送滾輪事件（Claude Code 是這樣捲對話），不然送 PageUp／PageDown。"""
    proc = _tmux("display-message", "-p", "-t", tgt, "#{mouse_sgr_flag} #{pane_width} #{pane_height}")
    parts = proc.stdout.split()                            # target 不存在時 tmux 3.8 可能 rc=0、沒有輸出
    if proc.returncode != 0 or len(parts) != 3:
        return False
    sgr, width, height = parts
    if sgr == "1":
        code = 64 if n < 0 else 65
        return _send_literal(tgt, f"\x1b[<{code};{int(width) // 2};{int(height) // 2}M" * abs(n))
    return _tmux("send-keys", "-t", tgt, "-N", str(abs(n)), "PPage" if n < 0 else "NPage").returncode == 0


def _paste(name: str, tgt: str, text: str, enter: bool) -> bool:
    buf = f"remote-{name}"
    if enter:                                              # 貼完要等 0.8 秒：這段時間有人切視窗，Enter 也要按在同一個 pane
        proc = _tmux("display-message", "-p", "-t", tgt, "#{pane_id}")
        tgt = proc.stdout.strip()
        if proc.returncode != 0 or not tgt:
            return False
    if _tmux("load-buffer", "-b", buf, "-", stdin=text, timeout=15).returncode != 0:
        return False
    # -p：bracketed paste，多行不會變成好幾次 Enter（程式沒開這個模式時 tmux 就不包）
    if _tmux("paste-buffer", "-p", "-d", "-b", buf, "-t", tgt).returncode != 0:
        return False
    if enter:
        time.sleep(0.8)                                    # 跟 named.paste 一樣：Claude Code 要一點時間吃完貼上
        return _tmux("send-keys", "-t", tgt, "Enter").returncode == 0
    return True


def apply_ops(name: str, ops: list[dict]) -> bool:
    """照順序做。回傳 False＝做不下去（通常是 session 不在了），後面的不做。"""
    tgt = common.tmux_pane(name)
    with _session_lock(name):
        for op in ops:
            if "t" in op:
                ok = _send_literal(tgt, op["t"])
            elif "k" in op:
                ok = _tmux("send-keys", "-t", tgt, op["k"]).returncode == 0
            elif "p" in op:
                ok = _paste(name, tgt, op["p"], op["enter"])
            else:
                ok = _wheel(tgt, op["w"])
            if not ok:
                return False
    kick(name)
    return True


# ---------------------------------------------------------------------------
# 誰在看（按鍵要叫醒正在等的串流，畫面才跟手）
# ---------------------------------------------------------------------------
_state_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_watchers: dict[str, set[threading.Event]] = {}
_stream_count = 0


def _session_lock(name: str) -> threading.Lock:
    with _state_lock:
        return _locks.setdefault(name, threading.Lock())


def kick(name: str) -> None:
    with _state_lock:
        for wake in _watchers.get(name, ()):
            wake.set()


def _claim_stream(name: str, wake: threading.Event) -> bool:
    global _stream_count
    with _state_lock:
        if _stream_count >= MAX_STREAMS:
            return False
        _stream_count += 1
        _watchers.setdefault(name, set()).add(wake)
        return True


def _release_stream(name: str, wake: threading.Event) -> None:
    global _stream_count
    with _state_lock:
        _stream_count -= 1
        _watchers.get(name, set()).discard(wake)


def sse(event: str, payload: dict) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n".encode()


def pump(name: str, wake: threading.Event):
    """一條串流：抓畫面 → 有變才吐 → 等。session 不在了吐 gone 就結束。"""
    prev_raw, prev, prev_state = None, None, None
    last_input = last_change = -1e9
    last_out = time.monotonic()
    while True:
        try:
            raw = capture(name)
        except subprocess.TimeoutExpired:                  # tmux 一時沒回不等於 session 不見了
            yield sse("hb", {"tmux": False})                # 照樣寫：瀏覽器走了才會發現，名額才還得回來；也讓畫面寫「tmux 沒回應」
            last_out = time.monotonic()
            time.sleep(0.5)
            continue
        if raw is None:
            yield sse("gone", {"s": name})
            return
        now = time.monotonic()
        if raw != prev_raw:
            cur = parse_snapshot(raw)
            frame = diff_frame(prev, cur)
            prev_raw, prev = raw, cur
            if frame:
                yield sse("frame", frame)
                last_change = last_out = now
            state = screen_state(raw.rstrip("\n").rsplit("\n", 1)[0])   # 最後一列是 META
            if state != prev_state:
                prev_state = state
                yield sse("state", state)
                last_out = now
        if now - last_out >= HEARTBEAT_S:                  # 兩邊都靠它：mini 靠寫入失敗發現瀏覽器走了，瀏覽器靠它知道還連著
            yield sse("hb", {})
            last_out = now
        if wake.wait(next_interval(now - last_input, now - last_change)):
            wake.clear()
            last_input = time.monotonic()


# ---------------------------------------------------------------------------
# 貼合手機：暫時把 tmux 視窗改成螢幕大小，沒人續約就還原
# ---------------------------------------------------------------------------
_fit_lock = threading.Lock()
_fits: dict[str, dict] = {}


def _save_fits() -> bool:
    """記下來，儀表板重開才還原得回來。回傳有沒有寫進去。"""
    keep = {k: {f: v[f] for f in ("srv", "win", "w", "h", "ws")} for k, v in _fits.items()}
    try:
        FIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = FIT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(keep), encoding="utf-8")
        tmp.replace(FIT_FILE)
        return True
    except OSError as exc:
        print(f"[{common.now_taipei()}] remote fit 存檔失敗：{type(exc).__name__}: {exc}", flush=True)
        return False


def _window_info(name: str) -> dict | None:
    """這個 session 目前的視窗。target 不存在時 tmux 3.8 可能 rc=0、沒有輸出。"""
    proc = _tmux("display-message", "-p", "-t", common.tmux_pane(name),
                 "#{start_time} #{window_id} #{window_width} #{window_height}")
    parts = proc.stdout.split()
    if proc.returncode != 0 or len(parts) != 4:
        return None
    return {"srv": parts[0], "win": parts[1], "w": int(parts[2]), "h": int(parts[3])}


def _restore(rec: dict) -> None:
    """用 window id 還原：session 裡切到別的視窗、或同名重開過，都不會改到別人。
    window id 只在同一個 tmux server 裡不重複，server 重開過（例如重開機）就不是那個視窗了，不能動。
    視窗已經不在時 tmux 回錯誤、不丟例外（紀錄照常清掉）；tmux 逾時才丟例外（呼叫端要留著紀錄重試）。"""
    if _tmux("display-message", "-p", "#{start_time}").stdout.strip() != rec["srv"]:
        return
    win = rec["win"]
    _tmux("resize-window", "-t", win, "-x", str(rec["w"]), "-y", str(rec["h"]))
    # resize-window 會把 window-size 釘成 manual。還回原本的；原本沒設就拿掉，之後 ssh attach 才會照常跟著變
    if rec["ws"]:
        _tmux("set-option", "-w", "-t", win, "window-size", rec["ws"])
    else:
        _tmux("set-option", "-w", "-t", win, "-u", "window-size")


def fit(name: str, cols: int, rows: int) -> bool:
    """開始或續約。第一次記下原本的大小（寫檔：儀表板重開也還原得回來）。"""
    cols = max(FIT_COLS[0], min(FIT_COLS[1], cols))
    rows = max(FIT_ROWS[0], min(FIT_ROWS[1], rows))
    with _fit_lock:
        info = _window_info(name)
        if info is None:
            return False
        rec = _fits.get(name)
        if rec and (rec["srv"], rec["win"]) != (info["srv"], info["win"]):
            _restore(rec)                                  # 同名重開了，或有人在 ssh 裡切到別的視窗：舊的先還回去
            rec = None
        if rec is None:
            own = _tmux("show-options", "-w", "-v", "-t", info["win"], "window-size").stdout.strip()
            rec = _fits[name] = {**info, "ws": own, "seen": time.monotonic()}
            if not _save_fits():                           # 記不下來就不改：還原不回去比不貼合糟
                del _fits[name]
                return False
        rec["seen"] = time.monotonic()
        if (info["w"], info["h"]) != (cols, rows):
            _tmux("resize-window", "-t", info["win"], "-x", str(cols), "-y", str(rows))
    kick(name)
    return True


def unfit(name: str) -> None:
    with _fit_lock:
        rec = _fits.get(name)
        if rec:
            _restore(rec)                                  # 逾時會丟例外：紀錄留著，sweep_fits 會再試
            del _fits[name]
            _save_fits()
    kick(name)


def sweep_fits(now: float | None = None) -> list[str]:
    now = time.monotonic() if now is None else now
    expired = []
    with _fit_lock:
        for name, rec in list(_fits.items()):
            if now - rec["seen"] <= FIT_GRACE_S:
                continue
            try:
                _restore(rec)
            except subprocess.SubprocessError:             # tmux 一時沒回：紀錄留著，下一輪再試
                continue
            del _fits[name]
            expired.append(name)
        if expired:
            _save_fits()
    return expired


def load_fits() -> None:
    """儀表板重開時接手還沒還原的視窗；給瀏覽器一個續約的時間，沒人續約就還原。檔案壞了不能讓儀表板起不來。"""
    saved = common.load_json(FIT_FILE, {})
    if not isinstance(saved, dict):
        return
    with _fit_lock:
        for name, rec in saved.items():
            if not TARGET_RE.fullmatch(name) or name in _fits:
                continue
            try:
                _fits[name] = {"srv": str(rec["srv"]), "win": str(rec["win"]), "w": int(rec["w"]), "h": int(rec["h"]),
                               "ws": str(rec.get("ws", "")), "seen": time.monotonic()}
            except (KeyError, TypeError, ValueError, AttributeError):
                continue


def start_background() -> None:
    load_fits()

    def loop() -> None:
        while True:
            time.sleep(5)
            try:
                sweep_fits()
            except Exception as exc:                       # tmux 一時失敗：下一輪再試，不能讓這條 thread 死掉
                print(f"[{common.now_taipei()}] remote fit sweep: {type(exc).__name__}: {exc}", flush=True)

    threading.Thread(target=loop, daemon=True, name="remote-fit").start()


# ---------------------------------------------------------------------------
# 傳檔：瀏覽器那台的檔案 → mini 上這個 session 的工作目錄
# ---------------------------------------------------------------------------
MAX_UPLOAD = 2 * 1024 ** 3
MIN_FREE_AFTER = 10 * 1024 ** 3            # 跟開 session 的門檻一樣：傳完 mini 至少還要剩 10 GB
UPLOAD_ROOTS = (Path.home() / "code", Path.home() / "worktrees", Path("/private/tmp"))
UPLOAD_CHUNK = 1 << 20
UPLOAD_TIMEOUT_S = 60.0                    # 這麼久收不到一個 byte 就當斷了，不讓一條 thread 卡死
DRAIN_MAX = 32 * 1024 ** 2                 # 還沒讀就拒收時，小檔先把內容讀掉再回，瀏覽器才看得到理由
MAX_UPLOADS = 2
_upload_slots = threading.BoundedSemaphore(MAX_UPLOADS)
_NAME_BAD = re.compile(r"[\x00-\x1f\x7f-\x9f/\\:]")


def upload_name(raw: str) -> str:
    """瀏覽器給的檔名 → 安全的檔名：只留最後一段、拿掉控制字元和路徑符號、不當隱藏檔（.env → env）、
    最多 200 bytes（保留副檔名）。"""
    name = unicodedata.normalize("NFC", raw.replace("\\", "/").rsplit("/", 1)[-1])
    name = _NAME_BAD.sub("_", name).strip().lstrip(".").strip()
    if not name:
        return "upload"
    if len(name.encode()) > 200:
        ext = Path(name).suffix if len(Path(name).suffix.encode()) <= 20 else ""
        stem = name[:len(name) - len(ext)]
        while len((stem + ext).encode()) > 200:
            stem = stem[:-1]
        name = stem.rstrip() + ext
    return name


def upload_dir(name: str) -> Path:
    """這個 session 現在的工作目錄。session 不在了丟 LookupError；不在 UPLOAD_ROOTS 底下丟 ValueError。"""
    proc = _tmux("display-message", "-p", "-t", common.tmux_pane(name), "#{pane_current_path}")
    raw = proc.stdout.strip()
    if proc.returncode != 0 or not raw:                    # target 不存在時 tmux 3.8 可能 rc=0、沒有輸出
        raise LookupError(name)
    d = Path(raw).resolve()
    if not d.is_dir() or not any(d.is_relative_to(r.resolve()) for r in UPLOAD_ROOTS):
        raise ValueError(f"這個 session 的工作目錄（{d}）不在 ~/code、~/worktrees、/tmp 底下，不收檔")
    return d


def _free_name(tmp: Path, ino: tuple[int, int], dest: Path, name: str) -> Path:
    """用 hard link 放到 dest/name：已經有這個名字（檔案、資料夾、symlink 都算）就換 name (1)、(2)…，絕不覆蓋。
    ino＝寫完時暫存檔的 (st_dev, st_ino)：連結出來的不是它（傳的時候暫存檔被換成別的東西）就拿掉、不交出去。"""
    stem, ext = Path(name).stem, Path(name).suffix
    for i in range(1000):
        cand = dest / (name if i == 0 else f"{stem} ({i}){ext}")
        try:
            os.link(tmp, cand, follow_symlinks=False)
        except FileExistsError:
            continue
        st = os.lstat(cand)
        if (st.st_dev, st.st_ino) != ino:
            cand.unlink(missing_ok=True)                   # 只拿掉我們剛建的這個名字
            raise OSError("暫存檔在傳完前被換掉了")
        return cand
    raise ValueError("同名的檔案太多了")


def save_upload(src, length: int, dest: Path, name: str) -> Path:
    """從 src 讀剛好 length bytes，存成 dest/name。先寫進同目錄的暫存檔，收完才換成正式名字：傳到一半斷了不留半個檔。"""
    if length > MAX_UPLOAD:
        raise ValueError("檔案太大（上限 2 GB）")
    if shutil.disk_usage(dest).free - length < MIN_FREE_AFTER:
        raise ValueError("mini 的硬碟不夠（傳完要剩 10 GB）")
    fd, tmp = tempfile.mkstemp(prefix=".remote-upload-", suffix=".part", dir=dest)
    try:
        with os.fdopen(fd, "wb") as out:
            left = length
            while left:
                chunk = src.read(min(UPLOAD_CHUNK, left))
                if not chunk:
                    raise ConnectionError("傳到一半斷了")
                out.write(chunk)
                left -= len(chunk)
            os.fchmod(out.fileno(), 0o644)                 # 用 fd，不用路徑：路徑可能已經被換成 symlink
            st = os.fstat(out.fileno())
        return _free_name(Path(tmp), (st.st_dev, st.st_ino), dest, name)
    finally:
        Path(tmp).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# HTTP（dashboard.Handler 轉過來）
# ---------------------------------------------------------------------------
_audit_seen: dict[tuple[str, str], float] = {}
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def _audit(peer: str, name: str) -> None:
    """只記誰動了哪個 session，不記內容（可能有密碼）。"""
    now = time.monotonic()
    if now - _audit_seen.get((peer, name), -1e9) >= AUDIT_EVERY_S:
        _audit_seen[(peer, name)] = now
        print(f"[{common.now_taipei()}] remote 輸入 來源={peer} session={name}", flush=True)


def _respond(handler, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if ctype.startswith("text/html"):
        handler.send_header("Content-Security-Policy", CSP)
    handler.end_headers()
    handler.wfile.write(body)


def _json(handler, code: int, payload: dict) -> None:
    _respond(handler, code, json.dumps(payload, ensure_ascii=False).encode())


def _gate(handler) -> bool:
    why = authorize(handler.client_address[0], handler.connection.getsockname()[0])
    if why:
        _respond(handler, 403, why.encode(), "text/plain; charset=utf-8")
        return False
    return True


def _stream(handler, name: str) -> None:
    if not TARGET_RE.fullmatch(name):
        return _respond(handler, 404, b"no such session", "text/plain")
    wake = threading.Event()
    if not _claim_stream(name, wake):
        return _respond(handler, 503, b"too many streams", "text/plain")
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.connection.settimeout(20)                  # 對方沒反應時寫入要會失敗，不能卡死這條 thread
        for chunk in pump(name, wake):
            handler.wfile.write(chunk)
    except OSError:                                        # 瀏覽器關了或斷線：BrokenPipe、ConnectionReset、Timeout
        pass
    finally:
        _release_stream(name, wake)


def handle_get(handler, path: str, query: dict) -> None:
    if not _gate(handler):
        return None
    if path == "/remote":
        return _respond(handler, 200, PAGE.read_bytes(), "text/html; charset=utf-8")
    if path == "/remote/sessions":
        try:
            return _json(handler, 200, {"sessions": targets(), "suggest": suggest_name()})
        except subprocess.SubprocessError as exc:
            return _respond(handler, 502, f"tmux 沒回應：{type(exc).__name__}".encode(), "text/plain; charset=utf-8")
    if path == "/remote/stream":
        return _stream(handler, query.get("s", [""])[0])
    return _respond(handler, 404, b"not found", "text/plain")


def _browser_post_ok(handler, ctype: str = "application/json") -> bool:
    """別的網頁送不出這種請求：自訂 header 跟 application/json、octet-stream 都會觸發 CORS preflight，而我們不回 preflight。"""
    origin = handler.headers.get("Origin") or ""
    return (handler.headers.get("X-Alex-Remote") == "1"
            and (handler.headers.get("Content-Type") or "").split(";")[0].strip() == ctype
            and urllib.parse.urlsplit(origin).netloc == handler.headers.get("Host", "")
            and bool(origin))


def read_json(handler, limit: int = MAX_BODY) -> dict:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError as exc:
        raise ValueError("Content-Length 不對") from exc
    if length <= 0 or length > limit:
        raise ValueError("內容長度不對")
    data = json.loads(handler.rfile.read(length).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("要是 JSON 物件")
    return data


def _read_body(handler) -> dict:
    data = read_json(handler)
    if not isinstance(data.get("s"), str) or not TARGET_RE.fullmatch(data["s"]):
        raise ValueError("沒有這個 session")
    return data


# ---------------------------------------------------------------------------
# 開新的具名 session（owner 2026-12-03：遙控器上一鍵開新的 terminal）
# 跟 /session new 同一套：named.precheck（名字、同時 10 個、記憶體、硬碟、資料夾不能偷換）→ resolve_dir → open_thread
# ---------------------------------------------------------------------------
NEW_MIN_GAP_S = 20.0                       # 連按不會一次開好幾個
NEW_PER_HOUR = 6
RATE_FILE = common.STATE_DIR / "remote_rate.json"     # 存檔：儀表板重開（例如按了重載）次數也不歸零（Codex 第三批）


class RateLimited(Exception):
    pass


def rate_gate(key: str, gap_s: float, per_hour: int, now: float | None = None, path: Path | None = None) -> None:
    """次數限制，記在 RATE_FILE（檔案鎖；儀表板重開不歸零）。超過丟 RateLimited。
    檔案讀不到、格式壞了就當作沒紀錄（記不下來才擋：寫不進去就不做，不然重開就能一直做）。"""
    import fcntl
    now = time.time() if now is None else now
    path = path or RATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = common.load_json(path, {})
        data = data if isinstance(data, dict) else {}
        times = [t for t in data.get(key) or [] if isinstance(t, (int, float)) and 0 <= now - t < 3600]
        if times and now - times[-1] < gap_s:
            raise RateLimited(f"剛剛才做過，{int(gap_s - (now - times[-1])) + 1} 秒後再試")
        if len(times) >= per_hour:
            raise RateLimited(f"一小時最多 {per_hour} 次")
        data[key] = times + [now]
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            raise RateLimited(f"記不了次數（{type(exc).__name__}），這次不做") from exc


def suggest_name(now: float | None = None) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(time.time() if now is None else now, common.TZ_TAIPEI).strftime("t%m%d-%H%M")


def open_new(name: str, folder: str) -> dict:
    """開（或同名接回）一個具名 session，討論串掛在 #status 底下。不等輸入框：tmux 開起來就回，
    信任框（只有 owner 指定資料夾時才替他答，跟 /session new 一樣）在背景等。擋下來丟 named.SessionError。"""
    from hub import named
    name = (name or "").strip().lower().removeprefix("s-") or suggest_name()
    folder = (folder or "").strip()
    named.precheck(name)                                   # 名字不對、滿了、記憶體硬碟不夠：還沒建資料夾就擋
    cwd, created = named.resolve_dir(folder) if folder else (None, False)
    named.precheck(name, cwd, created)                     # 同名但資料夾對不上：剛建的資料夾收回去
    entry, resumed, _ = named.open_thread(name, cwd=cwd, wait=False,
                                          starter=f"🗂️ session `{name}`（從遙控器開的）")
    tmux = named.tmux_name(entry["name"])
    threading.Thread(target=named.wait_ready, args=(tmux,), kwargs={"timeout": 90, "trust": bool(entry.get("cwd"))},
                     daemon=True, name=f"remote-new-{name}").start()
    return {"ok": True, "s": tmux, "name": entry["name"], "resumed": resumed, "cwd": entry.get("cwd") or "",
            "channel": entry["channel_id"]}


def _new_session(handler) -> None:
    from hub import named
    try:
        data = read_json(handler, 4096)
        name, folder = data.get("name", ""), data.get("folder", "")
        if not isinstance(name, str) or not isinstance(folder, str) or len(name) > 40 or len(folder) > 300:
            raise ValueError("name、folder 要是字串")
        rate_gate("new_session", NEW_MIN_GAP_S, NEW_PER_HOUR)
        out = open_new(name, folder)
    except RateLimited as exc:
        return _respond(handler, 429, str(exc).encode(), "text/plain; charset=utf-8")
    except (ValueError, named.SessionError) as exc:
        return _respond(handler, 400, str(exc).encode(), "text/plain; charset=utf-8")
    except subprocess.SubprocessError as exc:
        return _respond(handler, 502, f"tmux 沒回應：{type(exc).__name__}".encode(), "text/plain; charset=utf-8")
    print(f"[{common.now_taipei()}] remote 開 session 來源={handler.client_address[0]} session={out['s']}"
          f"{'（接回）' if out['resumed'] else ''}", flush=True)
    return _json(handler, 200, out)


def _upload(handler) -> None:
    """POST /remote/upload?s=<session>&name=<檔名>，內容就是檔案本身（application/octet-stream）。"""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    name, raw_name = query.get("s", [""])[0], query.get("name", [""])[0]
    try:
        length = int(handler.headers.get("Content-Length") or -1)
    except ValueError:
        length = -1
    handler.connection.settimeout(UPLOAD_TIMEOUT_S)

    def refuse(code: int, why: str, drain: bool = False) -> None:
        # 瀏覽器還在送：小檔先讀掉再回，不然它只看到連線被切斷。只在拿到名額之後才讀（最多 MAX_UPLOADS 條），
        # 一次讀一塊丟掉，不整份放進記憶體；名額滿了、請求本身不對就直接回、斷線
        left = length if drain and 0 < length <= DRAIN_MAX else 0
        try:
            while left:
                chunk = handler.rfile.read(min(UPLOAD_CHUNK, left))
                if not chunk:
                    break
                left -= len(chunk)
            return _respond(handler, code, why.encode(), "text/plain; charset=utf-8")
        except OSError:
            return None

    if not TARGET_RE.fullmatch(name):
        return refuse(400, "沒有這個 session")
    if length < 0:
        return refuse(411, "要有 Content-Length")
    if length > MAX_UPLOAD:
        return refuse(413, "檔案太大（上限 2 GB）")
    if not _upload_slots.acquire(blocking=False):
        return refuse(503, "同時在傳的檔案太多了，等一下再傳")
    try:
        try:
            dest = upload_dir(name)
            if shutil.disk_usage(dest).free - length < MIN_FREE_AFTER:
                raise ValueError("mini 的硬碟不夠（傳完要剩 10 GB）")
        except LookupError:
            return refuse(404, "這個 session 已經不在了", drain=True)
        except ValueError as exc:
            return refuse(400, str(exc), drain=True)
        except subprocess.SubprocessError as exc:
            return refuse(502, f"tmux 沒回應：{type(exc).__name__}", drain=True)
        try:
            path = save_upload(handler.rfile, length, dest, upload_name(raw_name))
        except ValueError as exc:
            return _respond(handler, 400, str(exc).encode(), "text/plain; charset=utf-8")
        except OSError as exc:                             # 斷線、逾時、寫不進去：暫存檔 save_upload 已經刪了
            print(f"[{common.now_taipei()}] remote 傳檔失敗 來源={handler.client_address[0]} session={name} "
                  f"{type(exc).__name__}", flush=True)
            try:
                return _respond(handler, 400, f"沒存成：{type(exc).__name__}".encode(), "text/plain; charset=utf-8")
            except OSError:
                return None
    finally:
        _upload_slots.release()
    # 檔名、內容都不記，只記誰傳了多大的檔給哪個 session
    print(f"[{common.now_taipei()}] remote 傳檔 來源={handler.client_address[0]} session={name} {length} bytes", flush=True)
    return _json(handler, 200, {"ok": True, "path": str(path), "name": path.name, "dir": str(path.parent),
                                "bytes": length})


def handle_post(handler, path: str) -> None:
    if not _gate(handler):
        return None
    if path == "/remote/upload":
        if not _browser_post_ok(handler, "application/octet-stream"):
            return _respond(handler, 403, b"cross-site request refused", "text/plain")
        return _upload(handler)
    if not _browser_post_ok(handler):
        return _respond(handler, 403, b"cross-site request refused", "text/plain")
    if path == "/remote/new":
        return _new_session(handler)
    try:
        data = _read_body(handler)
        name = data["s"]
        if path == "/remote/input":
            ops = validate_ops(data.get("ops"))
            _audit(handler.client_address[0], name)
            done = apply_ops(name, ops)
        elif path == "/remote/fit":
            if data.get("off") is True:
                unfit(name)
                done = True
            else:
                cols, rows = data.get("cols"), data.get("rows")
                if type(cols) is not int or type(rows) is not int:
                    raise ValueError("cols、rows 要是整數")
                done = fit(name, cols, rows)
        else:
            return _respond(handler, 404, b"not found", "text/plain")
    except ValueError as exc:                              # json.JSONDecodeError、UnicodeDecodeError 都是 ValueError
        return _respond(handler, 400, str(exc).encode(), "text/plain; charset=utf-8")
    except subprocess.SubprocessError as exc:
        return _respond(handler, 502, f"tmux 沒回應：{type(exc).__name__}".encode(), "text/plain; charset=utf-8")
    if not done:
        return _respond(handler, 404, "這個 session 已經不在了".encode(), "text/plain; charset=utf-8")
    return _json(handler, 200, {"ok": True})
