#!/usr/bin/env python3
"""整套系統一鍵關／開（owner 2026-12-05：「one click start/off whole system since I will un plug it to flight」）。

關（off）：先記旗標（system.json），再收掉 worker、具名 session、最後 Alex 的 tmux。旗標在的時候：
- supervisor 不開 Alex、不開回一直開著的 session 和 owner 自己的 tmux、不巡檢（ensure 一開頭就返回）
- worker、具名 session 開不起來（workers.spawn／resume、named._spawn 會擋），hubd 回一句「系統關著」附「開啟」按鈕
- hubd 收件口回 503：watcher 把事件放回佇列，開回來再送
- hubd 倒數中的自動 merge、自動回覆改成等 owner 按（hubd.hold_auto_actions）；9:30 開額度窗、Alex 自動壓縮不跑
登記全部留著：開回來時一直開著的 session 由 supervisor 開回來、其他 session 下一則訊息接回、worker 在討論串講話接回。
hubd、儀表板照樣開著（才按得到「開啟」）。可以順便讓 mini 關機。拔電、插電開機後旗標還在＝維持關著，按「開啟」才開。

開（on）：清旗標、叫 supervisor 馬上跑一次（開 Alex、一直開著的 session、owner 自己的 tmux）。

入口：Discord /system、#alex 裡「系統關著」那則的按鈕、儀表板首頁、`.venv/bin/python hub/system.py off|on|status`。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common  # noqa: E402

STATE_NAME = "system.json"
SUPERVISOR_LABEL = "app.alexhub.supervisor"
SHUTDOWN_DELAY_S = 20               # 先讓回覆（Discord、儀表板）送出去再關機
ON_BUTTON = "hub:system:on"
OFF_NOTE = "系統關著（owner 按了「關閉整套系統」）"
# loginwindow 的「直接關機」（不跳確認框）；不用 sudo。被 macOS 擋了就是沒關，owner 從 Apple 選單關或直接拔
SHUTDOWN_SCRIPT = 'tell application "loginwindow" to «event aevtrsdn»'


def state_path() -> Path:
    return common.STATE_DIR / STATE_NAME        # 每次重算：測試會換 STATE_DIR


def state() -> dict:
    st = common.load_json(state_path(), {})
    return st if isinstance(st, dict) else {}


def is_off() -> bool:
    return bool(state().get("off"))


def refusal(what: str) -> str:
    """給 worker、session、收件口擋下時用的一句話。"""
    return f"{OFF_NOTE}，{what}先不開。/system on 或儀表板「開啟」打開"


def _save(data: dict) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def on_button() -> list:
    return [{"type": 1, "components": [{"type": 2, "style": 3, "custom_id": ON_BUTTON, "label": "開啟整套系統"}]}]


def _when(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), common.TZ_TAIPEI).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "?"


def _tmux_kill(name: str) -> None:
    from hub import session_ctl
    subprocess.run([session_ctl.TMUX, "kill-session", "-t", common.tmux_session(name)],
                   capture_output=True, env=dict(os.environ, PATH=common.PATH))


def _busy(target: str) -> bool:
    from hub import session_ctl
    try:
        return session_ctl.busy(target)
    except Exception:  # noqa: BLE001
        return False


def running() -> dict:
    """現在開著的東西：{"alex": (開著, 在跑), "sessions": [(名字, 在跑)], "workers": [(名字, 在跑)]}。"""
    from hub import named, supervisor, workers
    alex = supervisor.alive()
    sessions = []
    for entry in named.load().values():
        t = named.tmux_name(entry.get("name", ""))
        if entry.get("state") == named.ACTIVE and named._alive(t):
            sessions.append((entry["name"], _busy(t)))
    ws = [(w["name"], _busy(w["name"])) for w in workers.load().values()
          if w.get("state") == workers.RUNNING and workers._alive(w["name"])]
    return {"alex": (alex, alex and _busy(common.TMUX_SESSION)), "sessions": sessions, "workers": ws}


def off_summary(stopped_workers: list[str], stopped_sessions: list[str], alex: bool, busy: list[str],
                shutdown: bool) -> str:
    """純函式（有測試）：關完之後的回報。"""
    parts = []
    if alex:
        parts.append("Alex")
    if stopped_sessions:
        parts.append(f"具名 session {len(stopped_sessions)} 個（{'、'.join(stopped_sessions)}）")
    if stopped_workers:
        parts.append(f"worker {len(stopped_workers)} 個（{'、'.join(stopped_workers)}）")
    lines = ["**整套系統關了**：" + ("收掉 " + "、".join(parts) if parts else "本來就沒有在跑的 Claude Code")]
    if busy:
        lines.append(f"做到一半被停的：{'、'.join(busy)}（對話都留著，開回來接著講）")
    lines.append("hubd、儀表板還開著；watcher 的事件會排隊，開回來再處理；"
                 "倒數中的自動 merge、自動回覆改成等你按，不會自己送。")
    if shutdown:
        lines.append(f"mini {SHUTDOWN_DELAY_S} 秒後關機。一分鐘後還亮著就從 Apple 選單關，或直接拔電（東西都停了）。"
                     "插電後要按電源鍵開機（正常關機後插電不會自己開）。")
    else:
        lines.append("現在可以關機拔電。")
    lines.append("開回來：開機後按 Discord `/system on`、這則的按鈕，或儀表板首頁的「開啟」。")
    return "\n".join(lines)


def schedule_shutdown(delay_s: int = SHUTDOWN_DELAY_S) -> None:
    """另開一個不屬於呼叫者的行程去關機：呼叫者可能是 Alex（馬上會被收掉）或 hubd。"""
    subprocess.Popen(["/bin/sh", "-c", f"sleep {int(delay_s)}; exec /usr/bin/osascript -e \"$0\"", SHUTDOWN_SCRIPT],
                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env=dict(os.environ, LANG="en_US.UTF-8"))   # «» 要用 UTF-8 讀


def turn_off(by: str, *, shutdown: bool = False, announce: bool = True) -> str:
    """關掉整套系統，回傳回報。announce＝也貼到 Alex 頻道（Discord 指令自己會回，不用再貼）。
    順序：旗標 → worker → 具名 session → 回報 → 關機排程 → 最後才收 Alex（呼叫者可能就是 Alex）。"""
    from hub import named, supervisor, workers
    _save({"off": True, "since": time.time(), "by": by, "shutdown": bool(shutdown)})
    now = running()
    busy = [n for n, b in now["workers"] + now["sessions"] if b]
    if now["alex"][1]:
        busy.append("Alex")
    stopped_workers = []
    for w in workers.stop_all(f"系統關閉（{by}）"):
        stopped_workers.append(w["name"])
        if w.get("channel_id"):
            common.discord_post(f"-# 系統關閉，worker `{w['name']}` 先收起來；開回來後在這裡講話會接回同一段對話",
                                w["channel_id"])
    stopped_sessions = []
    for name, _b in now["sessions"]:
        _tmux_kill(named.tmux_name(name))
        stopped_sessions.append(name)
    text = off_summary(stopped_workers, stopped_sessions, now["alex"][0], busy, shutdown)
    common.append_event({"ts": common.now_taipei(), "source": "system", "kind": "system_off", "title": by,
                         "meta": {"workers": stopped_workers, "sessions": stopped_sessions, "alex": now["alex"][0],
                                  "shutdown": bool(shutdown)}})
    if announce:
        common.discord_post(text, components=on_button())
    if shutdown:
        schedule_shutdown()
    if now["alex"][0]:
        supervisor.stop()
    return text


def kick_supervisor() -> bool:
    return subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{SUPERVISOR_LABEL}"],
                          capture_output=True).returncode == 0


def turn_on(by: str, *, announce: bool = False) -> str:
    was = state()
    _save({"off": False, "on_at": time.time(), "by": by})
    common.append_event({"ts": common.now_taipei(), "source": "system", "kind": "system_on", "title": by, "meta": {}})
    kicked = kick_supervisor()
    head = "**整套系統開了**" if was.get("off") else "**系統本來就開著**"
    text = (f"{head}：Alex {'馬上' if kicked else '一分鐘內'}由 supervisor 開回來（一兩分鐘上線；打開前 2 小時內在 #alex 打的會補給它，更早的不會）；"
            "一直開著的 session 跟著開，其他 session 下一則訊息接回，worker 在它的討論串講話接回。")
    if announce:
        common.discord_post(text)
    return text


def status_text() -> str:
    st = state()
    if st.get("off"):
        return f"系統關著（{_when(st.get('since'))} 由 {st.get('by') or '?'} 關）。/system on 打開"
    now = running()
    alex = "Alex " + ("在跑" if now["alex"][1] else "開著" if now["alex"][0] else "沒開")
    return (f"系統開著：{alex} · 具名 session 開著 {len(now['sessions'])} 個 · worker {len(now['workers'])} 個")


def main() -> int:
    ap = argparse.ArgumentParser(description="整套系統一鍵關／開")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_off = sub.add_parser("off", help="收掉 Alex、具名 session、worker，supervisor 不再開")
    p_off.add_argument("--shutdown", action="store_true", help="關完讓 mini 關機")
    sub.add_parser("on", help="打開：supervisor 開回 Alex 和一直開著的 session")
    sub.add_parser("status")
    args = ap.parse_args()
    if args.cmd == "off":
        print(turn_off("終端機", shutdown=args.shutdown))
    elif args.cmd == "on":
        print(turn_on("終端機", announce=True))
    else:
        print(status_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
