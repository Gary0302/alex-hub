"""hubd 回到 Discord 的文字：都是純函式（有測試），把 Claude Code 的畫面濃縮成一兩行。

owner 2026-10-26：「不要那麼複雜，只要 300K／uncached 這樣」——/context、/usage 的完整面板太長，
這裡只留他要看的數字。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from hub import common

MODELS = ("opus", "sonnet", "haiku", "fable")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

_CTX = re.compile(r"([\d.]+k)\s*/\s*([\d.]+k)\s*tokens\s*\((\d+)%\)")
_URL = re.compile(r"https://claude\.ai/code/\S+")
_PCT = re.compile(r"(\d+)%\s*used")
_RESET = re.compile(r"Resets\s+(.+?)\s*\(([\w/]+)\)")


def ctx_line(use: dict | None, window: int | None, effort: str, label: str = "Alex") -> str:
    if not use:
        return f"🧠 {label}：還沒有對話紀錄"
    size = common.fmt_k(use["context"])
    if window:
        size += f" / {common.fmt_k(window)}（{use['context'] / window:.0%}）"
    name, *ver = re.sub(r"^claude-", "", use.get("model", "") or "?").split("-")
    model = f"{name.capitalize()} {'.'.join(ver)}".strip()          # claude-opus-5-5 → Opus 5.5
    return f"🧠 {label} {size} · 未快取 {common.fmt_k(use['uncached'])} · {model} {effort}"


def context_from_panel(body: str) -> str | None:
    m = _CTX.search(body)
    return f"{m.group(1)} / {m.group(2)}（{m.group(3)}%）" if m else None


def rc_url(body: str) -> str | None:
    m = _URL.search(body)
    return m.group(0).rstrip(").,") if m else None


def _reset_taipei(text: str, now: datetime) -> str:
    """'3:39am' 或 'Oct 28 at 2:59pm'（美西）→ 台北時間。看不懂就原樣。"""
    m = _RESET.search(text)
    if not m:
        return ""
    when, tz = m.group(1).strip(), m.group(2)
    try:
        zone = ZoneInfo(tz)
        local_now = now.astimezone(zone)
        if " at " in when:
            day, clock = when.split(" at ")
            parsed = datetime.strptime(f"{day} {local_now.year} {clock}", "%b %d %Y %I:%M%p")
            dt = parsed.replace(tzinfo=zone)
        else:
            clock = datetime.strptime(when, "%I:%M%p" if ":" in when else "%I%p")
            dt = local_now.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
            if dt <= local_now:
                dt += timedelta(days=1)
        return dt.astimezone(common.TZ_TAIPEI).strftime("%m/%d %H:%M")
    except (ValueError, KeyError):
        return when


def usage_summary(body: str, now: datetime | None = None) -> str:
    """/usage 面板 → 「這段 43%（台北 10/26 18:39 重置）· 本週 56% · Fable 本週 69%」。"""
    now = now or datetime.now(common.TZ_TAIPEI)
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    labels = {"Current session": "這段", "Current week (all models)": "本週"}
    parts = []
    for i, line in enumerate(lines):
        label = labels.get(line)
        if label is None and line.startswith("Current week (") and line.endswith(")"):
            label = f"{line[len('Current week ('):-1]} 本週"
        if label is None:
            continue
        pct = next((_PCT.search(x) for x in lines[i + 1:i + 3] if _PCT.search(x)), None)
        reset = next((_reset_taipei(x, now) for x in lines[i + 1:i + 4] if x.startswith("Resets")), "")
        if pct:
            parts.append(f"{label} {pct.group(1)}%" + (f"（{reset} 重置）" if reset and label == "這段" else ""))
    return "📊 " + " · ".join(parts) if parts else ""


def set_line(body: str) -> str | None:
    """/model、/effort 的回覆裡那一行 Set … to …。"""
    for line in body.splitlines():
        line = line.strip().lstrip("⎿").strip()
        if line.startswith("Set "):
            return line
    return None


_GOAL_HEADS = ("Goal set", "Goal cleared", "No goal set", "Goal active")   # 達成那行由 relay 從對話紀錄貼


def goal_panel(body: str) -> str | None:
    """只打 /goal 開的狀態面板：頂邊那條 ▔▔▔ 以下（上面的畫面紀錄可能還留著舊 goal 的字）。
    三種（2.1.326 實測）：◎ Goal active／✔ Goal achieved／No goal set，各帶 Goal: 條件、用了多久。"""
    lines = body.splitlines()
    tops = [i for i, line in enumerate(lines) if line.strip() and set(line.strip()) <= {"▔"}]
    if not tops:
        return None
    out = []
    for line in lines[tops[-1] + 1:]:
        line = line.strip()
        if not line or line == "Goal" or line.startswith(("Esc to close", "/goal")):
            continue
        out.append(line)
    return "\n".join(out)[:900] or None


def goal_lines(body: str) -> str | None:
    """/goal 的確認（Goal set: …／Goal cleared: …／No goal set）或狀態面板（Goal active、Goal: …、running …）。
    從最後一次確認往下拿：畫面上可能還留著上一個 goal 的字。條件很長會折行，折下來的那幾行一起帶。"""
    lines = [line.strip().lstrip("⎿◎✔").strip() for line in body.splitlines()]
    starts = [i for i, line in enumerate(lines) if line.startswith(_GOAL_HEADS)]
    if not starts:
        return None
    out = []
    for line in lines[starts[-1]:]:
        if not line or line.startswith(("⏺", "❯", "Esc to close", "/goal")) or line[0] in "✻✳✢·✶✽":
            break
        out.append(line)
    return "\n".join(out)[:900] or None


def peek_text(label: str, busy: bool, tail: str) -> str:
    head = f"🟠 {label} 正在跑" if busy else f"💤 {label} 閒著"
    return f"{head}\n```\n{tail or '（畫面是空的）'}\n```"
