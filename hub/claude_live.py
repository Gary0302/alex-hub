"""Claude Code 這一端的 session 實況：跑著的程式現在用哪個 session id、對話續寫到哪一份去了。

為什麼要有（2026-11-18～19，s-app-exp、Alex 都中過）：
- Claude Code 結束時（tmux 被關、mini 重開）手上還有背景工作（monitor、背景 shell），會把對話
  「轉到背景」用**新的 session id** 接著跑，舊檔最後留一行 `{"type":"continued-in","continuedInSessionId":…}`。
  hub 的登記還記著舊 id，下次 `--resume` 舊 id 就回到舊狀態、又分出一份——owner 看到的「重開就回溯、fork」。
- 防法有三層：開的時候設 CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1（不轉背景）；接回之前順著 continued-in
  找最新那份（latest_leaf）；開著的時候照 ~/.claude/sessions/<pid>.json 跟著程式實際用的 id 走（live_session_id）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

SESSIONS_META = Path.home() / ".claude" / "sessions"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
NO_HANDOFF_ENV = "CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF"

_CONTINUED = b'"continued-in"'
_TS_RE = re.compile(rb'"timestamp"\s*:\s*"([0-9T:.\-]+Z?)"')
_TURN_RE = re.compile(rb'"type"\s*:\s*"(?:user|assistant)"')
_TAIL_BYTES = 4 * 1024 * 1024
_MAX_DEPTH = 20


def live_session(pid: int | None, meta_dir: Path | None = None) -> dict | None:
    """跑著的 claude（pid）的實況：{"sessionId", "cwd", "name"}。Claude Code 自己維護 ~/.claude/sessions/<pid>.json
    （程式結束就刪）。sessionId 不像 uuid 就當沒有。"""
    if not pid:
        return None
    try:
        data = json.loads(((meta_dir or SESSIONS_META) / f"{int(pid)}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    sid = data.get("sessionId")
    if not (isinstance(sid, str) and UUID_RE.match(sid)):
        return None
    return {"sessionId": sid, "cwd": str(data.get("cwd") or ""), "name": str(data.get("name") or "")}


def live_session_id(pid: int | None, cwd: Path | str | None = None, meta_dir: Path | None = None) -> str | None:
    """跑著的 claude（pid）現在寫哪個 session。給了 cwd 就要對得上（pid 被別的程式重用時不會認錯）。"""
    info = live_session(pid, meta_dir)
    if not info:
        return None
    if cwd is not None and info["cwd"] and Path(info["cwd"]) != Path(cwd):
        return None
    return info["sessionId"]


def continuations(path: Path) -> list[str]:
    """這份對話被續寫到哪些 id（依出現順序，不重複）。整份掃：只看含 continued-in 的行。"""
    out: list[str] = []
    try:
        with open(path, "rb") as fh:
            for line in fh:
                if _CONTINUED not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                sid = row.get("continuedInSessionId") if row.get("type") == "continued-in" else None
                if isinstance(sid, str) and UUID_RE.match(sid) and sid not in out:
                    out.append(sid)
    except OSError:
        return []
    return out


def last_turn(path: Path) -> str:
    """最後一則真的對話（user／assistant）的時間戳（ISO 字串，可以直接比大小）；沒有就 ""。
    只讀尾巴：分出去的那份會把舊對話整段抄過去，時間戳照舊，所以「抄過去但沒再講話」的會跟原本一樣新、不會贏。"""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return ""
    for line in reversed(tail.splitlines()):
        if not _TURN_RE.search(line):
            continue
        m = _TS_RE.search(line)
        if m:
            return m.group(1).decode()
    return ""


def latest_leaf(project_dir: Path, sid: str) -> str:
    """從 sid 順著 continued-in 往下找，回傳最後真的有人講話的那一份（自己最新就是自己）。
    續寫的檔不在了、繞圈、太深都停在目前找到最好的。"""
    best, best_ts = sid, last_turn(project_dir / f"{sid}.jsonl")
    seen = {sid}
    frontier = [sid]
    for _ in range(_MAX_DEPTH):
        nxt: list[str] = []
        for cur in frontier:
            for child in continuations(project_dir / f"{cur}.jsonl"):
                if child in seen or not (project_dir / f"{child}.jsonl").exists():
                    continue
                seen.add(child)
                nxt.append(child)
                ts = last_turn(project_dir / f"{child}.jsonl")
                if ts > best_ts:            # 嚴格大於：一樣新（只是抄過去）就留在原本那份
                    best, best_ts = child, ts
        if not nxt:
            break
        frontier = nxt
    return best


def max_ts(path: Path) -> str:
    """這份對話尾巴裡最大的時間戳（任何一行都算：最後一則回答前常有晚 1ms 寫的附件行）。"""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return ""
    return max((m.group(1).decode() for m in _TS_RE.finditer(tail)), default="")


def iso_utc(ts: float) -> str:
    """跟 Claude Code 對話紀錄一樣的格式（UTC、毫秒、Z），可以直接拿來比大小。"""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def offset_after(path: Path, cutoff: str) -> int:
    """換到新的一份對話時，relay 從哪個 byte 開始：第一行時間戳比 cutoff 新的地方（前面是抄過去的舊對話）。
    /clear 開的新檔整份都比較新，就從頭；全部都不比較新就從結尾。"""
    pos = 0
    try:
        with open(path, "rb") as fh:
            for line in fh:
                m = _TS_RE.search(line)
                if m and m.group(1).decode() > cutoff:
                    return pos
                pos += len(line)
    except OSError:
        return 0
    return pos


def session_in_use(sid: str, meta_dir: Path | None = None) -> bool:
    """有沒有活著的 claude 正在用這段對話（~/.claude/sessions/*.json，pid 還活著、而且是 claude 才算）。"""
    folder = meta_dir or SESSIONS_META
    for f in folder.glob("*.json"):
        if not f.stem.isdigit():
            continue
        info = live_session(int(f.stem), folder)
        if not info or info["sessionId"] != sid:
            continue
        if _is_claude(int(f.stem)):
            return True
    return False


def _is_claude(pid: int) -> bool:
    """pid 活著而且真的是 claude（停電後殘留的 <pid>.json，pid 被別的程式拿去用時不算）。"""
    import subprocess
    out = subprocess.run(["/bin/ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True).stdout
    return "claude" in out.lower()

