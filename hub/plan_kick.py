#!/usr/bin/env python3
"""每天 plan_window_anchor（預設 09:30，owner 的時區）替他開 5 小時額度窗（owner 2026-11-22）。

方案的 5 小時窗從第一則訊息開始算。到時間 hubd 跑一次最小的 `claude -p`：Haiku、沒有工具、沒有 MCP、
不讀設定（沒有 hook、plugin）、在空資料夾跑（沒有專案的 CLAUDE.md）、不存對話。2026-11-22 在 mini 實測：
輸入約 590 token、輸出 4 token、0.0001 美元、2.4 秒。不叫醒 Alex（Alex 的 context 大，cache 又是冷的）。
已經有窗開著的話它只用掉那個窗一點點，不會另開一個。

stream-json 的 rate_limit_event 會帶 five_hour 的 resetsAt：到期時間在 anchor 後 5 小時左右＝是這次開的；
更早＝之前就有窗開著（例如半夜修故障的 worker），他的窗被擠歪了——這種才貼 #status，平常不吵。

時區跟著 owner（common.owner_zone）：mbp 換時區時 mac/tz-push.sh 經 ssh 跑 `plan_kick.py tz-set 名字 --source mbp`。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common  # noqa: E402

KICK_ARGS = ["-p", "ok", "--model", "haiku", "--tools", "", "--strict-mcp-config", "--setting-sources", "",
             "--disable-slash-commands", "--no-session-persistence",
             "--system-prompt", "Reply with the single word: ok", "--output-format", "stream-json", "--verbose"]
POLL_S = 30
GRACE_S = 30 * 60          # anchor 過後這麼久內還沒開成就補（hubd 剛好在重開、網路斷）；再晚就算了，他自己會打
RETRY_S = 180
TIMEOUT_S = 120
OPENED_SLACK_S = 15 * 60   # resetsAt 會取整到 10 分鐘左右：離「anchor + 5 小時」這麼近以內都算這次開的


def kick_dir() -> Path:
    return common.STATE_DIR / "kick"       # 空資料夾：沒有專案的 CLAUDE.md、auto-memory


def state_file() -> Path:
    return common.STATE_DIR / "plan_kick.json"


def load_state() -> dict:
    data = common.load_json(state_file(), {})
    return data if isinstance(data, dict) else {}


def save_state(state: dict) -> None:
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def due(now: datetime, anchor, state: dict) -> datetime | None:
    """該開窗了就回傳這次的 anchor 時間（now 的時區），不然 None。
    同一個 anchor（含時區偏移，換時區算新的一次）開成過就不再開；失敗了隔 RETRY_S 再試，到 GRACE_S 為止。"""
    hm = common.anchor_hm(anchor)
    if not hm:
        return None
    for day in (0, -1):                     # anchor 在午夜前：過了 0 點還在補的時間內（資安審查 2026-11-22）
        at = (now + timedelta(days=day)).replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        if 0 <= now.timestamp() - at.timestamp() < GRACE_S:
            break
    else:
        return None
    key = at.isoformat()
    if state.get("done") == key:
        return None
    if state.get("tried") == key and now.timestamp() - float(state.get("tried_at") or 0) < RETRY_S:
        return None
    return at


def parse(stdout: str) -> dict:
    """claude -p --output-format stream-json 的輸出 → {"ok", "resets_at", "utilization"}。"""
    out: dict = {"ok": False, "resets_at": None, "utilization": None}
    for line in stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "result":
            out["ok"] = d.get("subtype") == "success" and not d.get("is_error")
        elif d.get("type") == "rate_limit_event":
            info = d.get("rate_limit_info")
            windows = info.get("unifiedWindows") if isinstance(info, dict) else None
            w = windows.get("five_hour") if isinstance(windows, dict) else None
            if isinstance(w, dict) and w.get("resetsAt"):
                out["resets_at"] = float(w["resetsAt"])
                out["utilization"] = w.get("utilization")
    return out


def run() -> dict:
    """真的跑一次（約 2–3 秒）。"""
    folder = kick_dir()
    folder.mkdir(parents=True, exist_ok=True)
    claude = shutil.which("claude") or "/opt/homebrew/bin/claude"
    try:
        p = subprocess.run([claude, *KICK_ARGS], cwd=folder, capture_output=True, text=True,
                           timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "resets_at": None, "utilization": None, "error": f"{type(exc).__name__}: {exc}"[:300]}
    out = parse(p.stdout)
    if not out["ok"]:
        out["error"] = ((p.stderr or "").strip() or (p.stdout or "").strip()[-300:] or f"exit {p.returncode}")[:300]
    return out


def _hm(ts: float, zone) -> str:
    return datetime.fromtimestamp(ts, zone).strftime("%H:%M")


def once(now: datetime | None = None) -> tuple[str, str | None] | None:
    """到時間就開窗。回傳 (log 一行, 要貼 #status 的一句或 None)；不用做事 None。"""
    if not common.setting("plan_window_kick"):
        return None
    from hub import system
    if system.is_off():                     # 整套系統關著：不跑 claude（owner 在飛機上，窗開了也沒人用）
        return None
    now = now or common.owner_now()
    state = load_state()
    at = due(now, common.setting("plan_window_anchor"), state)
    if at is None:
        return None
    key = at.isoformat()
    state.update(tried=key, tried_at=now.timestamp())
    save_state(state)                       # 先記：跑到一半 hubd 重開也不會連跑兩次
    result = run()
    state = load_state()
    state["last"] = {"at": key, "ran_at": now.timestamp(), **result}
    zone, label = at.tzinfo, at.strftime("%H:%M")
    if not result["ok"]:
        save_state(state)
        line = f"{label} 替 owner 開 5 小時額度窗失敗：{result.get('error')}"
        if state.get("failed") == key:
            return line, None
        state["failed"] = key
        save_state(state)
        return line, (f"⚠️ {label} 替你開 5 小時額度窗失敗（{RETRY_S // 60} 分鐘後再試，"
                      f"到 {_hm(at.timestamp() + GRACE_S, zone)} 為止）：{str(result.get('error'))[:200]}")
    state["done"] = key
    save_state(state)
    resets = result.get("resets_at")
    if not resets:
        return f"{label} 開窗：送出了，但沒拿到 5 小時窗的到期時間", None
    if resets >= now.timestamp() + common.PLAN_WINDOW.total_seconds() - OPENED_SLACK_S:   # 跟真的送出時間比：
        # 遲開（hubd 9:55 才回來）時，9:20 就開著的窗也會落在「anchor + 5 小時」附近（資安審查 2026-11-22）
        return f"{label} 開了 5 小時額度窗（到 {_hm(resets, zone)}）", None
    return (f"{label} 開窗：已經有窗開著（到 {_hm(resets, zone)}）",
            f"🌅 {label} 要替你開 5 小時額度窗，但之前就有一個開著（到 {_hm(resets, zone)}，"
            f"你自己或半夜修故障／回饋的 worker 先用了），今天的窗從那時候算")


def tz_text() -> str:
    """/tz 留空：現在照哪個時區、安靜時段、上次開窗。"""
    data, zone = common.owner_tz(), common.owner_zone()
    now = common.owner_now()
    if zone and data.get("tz") == getattr(zone, "key", None):
        how = {"mbp": "mbp 回報", "discord": "/tz 設的"}.get(data.get("source"), data.get("source") or "")
        where = f"**{zone.key}**（{how}，{str(data.get('at') or '')[:16].replace('T', ' ')} 台北時間）"
    elif zone:
        where = f"**{zone.key}**（config 的 plan_window_tz）"
    else:
        where = f"**這台 mini 的時區**（{now.tzname() or '本地時間'}）：mbp 還沒回報過，也沒用 /tz 設過"
    hm = common.anchor_hm(common.setting("plan_window_anchor"))
    if hm:
        start = (hm[0] * 60 + hm[1] - 300) % 1440
        sched = (f"安靜時段 {start // 60:02d}:{start % 60:02d}–{hm[0]:02d}:{hm[1]:02d}"
                 + (f"，{hm[0]:02d}:{hm[1]:02d} 自動開 5 小時額度窗" if common.setting("plan_window_kick") else "，不自動開窗"))
    else:
        sched = "沒有設 plan_window_anchor：沒有安靜時段、不自動開窗"
    lines = [f"🌍 時區：{where}，當地現在 {now.strftime('%m-%d %H:%M')}", sched]
    last = load_state().get("last")
    if isinstance(last, dict) and last.get("at"):
        when = str(last["at"])[5:16].replace("T", " ")
        if last.get("ok"):
            until = f"，窗到 {_hm(last['resets_at'], zone or now.tzinfo)}" if last.get("resets_at") else ""
            lines.append(f"上次開窗：{when} ✅{until}")
        else:
            lines.append(f"上次開窗：{when} ❌ {str(last.get('error') or '')[:120]}")
    lines.append("mbp 換時區會自己跟上；人在外面沒帶 mbp 的話打 `/tz 時區名`（例如 Asia/Taipei）")
    return "\n".join(lines)


def set_tz(name: str, source: str = "discord") -> tuple[bool, str]:
    """(有沒有換, 回 owner 的話)；名字不對 ValueError。"""
    changed, data = common.set_owner_tz(name, source)
    if not changed:
        return False, f"時區本來就是 **{data.get('tz')}**，沒有變\n" + tz_text()
    return True, f"🌍 時區改成 **{data['tz']}**（{'mbp 回報' if source == 'mbp' else '/tz'}）\n" + tz_text()


def main(argv: list[str]) -> int:
    """mbp 的 mac/tz-push.sh 經 ssh 叫：plan_kick.py tz-set Asia/Taipei --source mbp。
    結束碼 0＝收到了（有沒有換都算），mbp 才記下「推過了」；2＝名字不對。換了才貼 #status。"""
    if len(argv) >= 2 and argv[0] == "tz-set":
        source = argv[argv.index("--source") + 1] if "--source" in argv[:-1] else "discord"
        try:
            changed, text = set_tz(argv[1], source)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(text)
        if changed and (home := common.discord_channel_named(common.HUB_CHANNEL)):
            common.discord_post(text, home)    # 貼 #status：#alex 只留還在等 owner 的事
        return 0
    print("用法：plan_kick.py tz-set 時區名 [--source mbp]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
