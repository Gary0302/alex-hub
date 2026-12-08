"""Claude Code 自己的狀態：prompt cache 熱不熱、方案用量、/goal。不花 token、不打任何指令進 session。

- cache、用量：Claude Code 每次畫 statusline 都會給一份 JSON（prompt_cache、rate_limits…；2026-11-17 在 2.1.326 實測），
  bin/statusline-tap 從 ~/.claude/statusline-command.sh 存一小份到 SNAP_DIR/<session id>.json。
  session 閒著就不會再畫，所以快照停在最後一次呼叫：cache 的 expires_at 照樣準（用現在的時間比）；
  用量是那時候的數字，過了 resets_at 就當作已經重置。
- goal：看對話紀錄最後一筆 goal_status（剛設好是 met=false 的 sentinel；達成或 /goal clear 是 met=true）。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

SNAP_DIR = Path.home() / ".cache" / "alex-hub" / "statusline"
KEEP_S = 7 * 86400
_SID = re.compile(r"^[0-9a-f-]{36}$")
_goal_cache: dict[str, tuple] = {}     # 路徑 → ((dev, inode), 讀到哪個 byte, mtime_ns, 當時的 goal)
_NO_STATUS = object()


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def snapshot(session_id: str | None) -> dict | None:
    if not session_id or not _SID.match(session_id):
        return None
    return _load(SNAP_DIR / f"{session_id}.json")


def context_window(session_id: str | None, default: int | None = None) -> int | None:
    """statusline 回報的 context 上限（模型換成 1M 之後還寫死 500k，% 會是兩倍，2026-11-20 審查）。"""
    size = (snapshot(session_id) or {}).get("context_size")
    return int(size) if isinstance(size, (int, float)) and size > 0 else default


def snapshots(now: float | None = None) -> list[dict]:
    """全部的快照（新的在前），順手刪掉一週沒更新的（session 早就不在了）。"""
    now = time.time() if now is None else now
    out = []
    for path in SNAP_DIR.glob("*.json") if SNAP_DIR.is_dir() else []:
        snap = _load(path)
        if not snap or now - float(snap.get("ts") or 0) > KEEP_S:
            try:
                path.unlink()
            except OSError:
                pass
            continue
        out.append(snap)
    return sorted(out, key=lambda s: -float(s.get("ts") or 0))


# ---------------------------------------------------------------------------
# 方案用量
# ---------------------------------------------------------------------------

def plan(snaps: list[dict]) -> dict | None:
    """{"five_hour": {...}, "seven_day": {...}, "ts": 最新那份的時間}。每個時間窗分開挑：重置時間最晚的那一窗裡
    用量最高的（同一窗裡用量只會往上）。不能挑 ts 最新的快照：ts 是 statusline 重畫的時間，閒著的 session
    重畫時帶的是它上次呼叫 API 時的舊數字（2026-11-20 審查：三份同一秒的快照寫 21%、21%、22%）。"""
    out: dict = {}
    ts = 0.0
    for key in ("five_hour", "seven_day"):
        best = None
        for snap in snaps:
            limits = snap.get("rate_limits")
            w = limits.get(key) if isinstance(limits, dict) else None
            if not isinstance(w, dict) or w.get("used_percentage") is None:
                continue
            rank = (float(w.get("resets_at") or 0), float(w["used_percentage"]))
            if best is None or rank > best[0]:
                best = (rank, w, float(snap.get("ts") or 0))
        if best:
            out[key] = best[1]
            ts = max(ts, best[2])
    return {**out, "ts": ts} if out else None


def _window(name: str, w: dict | None, now: float) -> str | None:
    if not isinstance(w, dict) or w.get("used_percentage") is None:
        return None
    resets = w.get("resets_at")
    if resets and float(resets) <= now:
        return f"{name} 已重置"
    when = f"，<t:{int(resets)}:R>重置" if resets else ""
    return f"{name} **{float(w['used_percentage']):.0f}%**{when}"


def plan_level(p: dict | None, now: float) -> str:
    worst = 0.0
    for key in ("five_hour", "seven_day"):
        w = (p or {}).get(key)
        if isinstance(w, dict) and w.get("used_percentage") is not None and float(w.get("resets_at") or now + 1) > now:
            worst = max(worst, float(w["used_percentage"]))
    return "bad" if worst >= 90 else "warn" if worst >= 75 else "ok"


def plan_text(p: dict | None, now: float) -> str | None:
    """「5 小時 30%，<t:…:R>重置 · 本週 43%，<t:…:R>重置」；沒有資料 None。"""
    if not p:
        return None
    parts = [t for t in (_window("5 小時", p.get("five_hour"), now), _window("本週", p.get("seven_day"), now)) if t]
    if not parts:
        return None
    age = now - p.get("ts", now)
    stale = f"（<t:{int(p['ts'])}:R>的數字，之後沒有 session 呼叫過）" if age > 15 * 60 else ""
    return " · ".join(parts) + stale


# ---------------------------------------------------------------------------
# prompt cache
# ---------------------------------------------------------------------------

def cache_left_s(snap: dict | None, now: float) -> float | None:
    """cache 還有幾秒變冷；已經冷了、或不知道（沒有快照）＝None。"""
    pc = (snap or {}).get("prompt_cache")
    if not isinstance(pc, dict) or not pc.get("warm") or not pc.get("expires_at"):
        return None
    left = float(pc["expires_at"]) - now
    return left if left > 0 else None


def cache_state(snap: dict | None, now: float) -> tuple[str, str] | None:
    """("warm"|"cold", 一句話)。cache 冷了，下一則訊息整段 context 要重新寫進 cache（比讀 cache 貴很多）。"""
    pc = (snap or {}).get("prompt_cache")
    if not isinstance(pc, dict) or not pc.get("expires_at"):
        return None
    left = float(pc["expires_at"]) - now
    if pc.get("warm") and left > 0:
        return "warm", f"cache 熱，<t:{int(pc['expires_at'])}:R>變冷"
    tokens = pc.get("recache_tokens_if_cold")
    redo = f"，下一則要重建 {tokens / 1000:.0f}k" if isinstance(tokens, (int, float)) and tokens else ""
    return "cold", f"cache 冷了{redo}"


# ---------------------------------------------------------------------------
# /goal
# ---------------------------------------------------------------------------

def goal_from_lines(lines: list[bytes], keep: bool = False):
    """純函式（有測試）：最後一筆 goal_status 是 met=false → 還在做的 goal {"condition"}；其他 → None。
    keep=True 時一筆 goal_status 都沒有回 _NO_STATUS（增量讀：沒有新消息＝維持原狀，不是沒有 goal）。"""
    for line in reversed(lines):
        if b'"goal_status"' not in line:
            continue
        try:
            att = (json.loads(line).get("attachment") or {})
        except (ValueError, AttributeError):
            continue
        if att.get("type") != "goal_status":
            continue
        if att.get("met"):
            return None
        return {"condition": " ".join(str(att.get("condition") or "").split())}
    return _NO_STATUS if keep else None


def goal(path: Path | None) -> dict | None:
    """這段對話現在的 goal（沒有就 None）。第一次整份找最後一筆 goal_status，之後只讀新長出來的部分：
    goal 設好之後可能很久都沒有新的 goal_status（一直在做），只看尾巴會以為它沒了。檔案變小（換檔）就重來。"""
    if not path:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    key, size, ident = str(path), st.st_size, (st.st_dev, st.st_ino)
    cached_ident, done, mtime, state = _goal_cache.get(key, (None, 0, None, None))
    if cached_ident != ident or size < done or (size == done and mtime != st.st_mtime_ns):
        done, state = 0, None                       # 換檔、被截短、同大小改寫：從頭來
    elif size == done:
        return state
    try:
        with open(path, "rb") as fh:
            fh.seek(done)
            chunk = fh.read(size - done)
    except OSError:
        return state
    end = chunk.rfind(b"\n") + 1                # 只吃完整的行：最後一行可能還在寫
    if end:
        newer = goal_from_lines(chunk[:end].splitlines(), keep=True)
        if newer is not _NO_STATUS:
            state = newer
        done += end
    _goal_cache[key] = (ident, done, st.st_mtime_ns, state)
    return state


def goal_text(g: dict | None, limit: int = 60) -> str | None:
    if not g:
        return None
    cond = g.get("condition") or "?"
    return "goal：" + (cond if len(cond) <= limit else cond[:limit - 1] + "…")
