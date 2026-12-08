#!/usr/bin/env python3
"""安全重載：覺得 hub 怪怪的，一支指令收拾好。

    bin/reload             檢查 → 備份狀態 → 重開 hubd、儀表板 → 跑一次 supervisor（Alex 掛了它會接回）→ 驗收
    bin/reload --alex      連 Alex 也重開（--continue 接回對話；它正在跑就等，最多 10 分鐘）
    bin/reload --force     檢查沒過也照做；--alex 時 Alex 在跑也直接重開
    bin/reload --dry-run   只檢查、不動

從 MacBook：`ssh mini ~/code/alex-hub/bin/reload`；從 Discord：/reload。

「安全」指的是：
- 先確認程式碼載得起來（compile＋import＋測試），壞的就不重開——不然是把能動的 hubd 換成一開就當的
- 狀態檔（config、workers、sessions、supervisor）先備份到 ~/.config/alex-hub/backups/（留最近 10 份）
- 不碰 worker 和具名 session：它們是各自的 tmux，hubd 重開不影響
- 不替任何確認框按鍵；Alex 卡在信任框就回報，讓 owner 自己處理
- 同一時間只會有一個 reload
最後印一張表、發到 Discord（--notify <頻道>，預設 Alex 頻道）。全部通過 exit 0，有紅的 exit 1，沒做 exit 2。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common, named, projects, session_ctl, supervisor, workers  # noqa: E402

PY = str(common.HUB_DIR / ".venv" / "bin" / "python")
DOMAIN = f"gui/{os.getuid()}"
HUB_AGENTS = (supervisor.SUPERVISOR_LABEL, supervisor.DASHBOARD_LABEL, supervisor.HUBD_LABEL)
BACKUPS = common.STATE_DIR / "backups"
KEEP_BACKUPS = 10
ALEX_WAIT_S = 10 * 60
IMPORTS = "import hub.hubd, hub.supervisor, hub.dashboard, hub.named, hub.workers, hub.status, hub.event_channel, hub.user_reply, hub.handoff, hub.threads, hub.usage, hub.guard_outbound, hub.guard_reply, hub.untrusted, hub.projects, hub.setup, projects.example.feedback"


def say(msg: str) -> None:
    print(msg, flush=True)


def _run(argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=common.HUB_DIR,
                          env=dict(os.environ, PATH=common.PATH))


def _tail(proc: subprocess.CompletedProcess, n: int = 6) -> str:
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    return "\n".join(lines[-n:])


RELOAD_TMUX = "hub-reload"


def start_detached(alex: bool, channel_id: str) -> str:
    """bin/reload 開在獨立的 tmux 裡跑：它會重開 hubd 和儀表板，不能是它們的子行程（Discord /reload、儀表板的按鈕都走這裡）。
    同時只會有一個（tmux 那個名字在就不開；reload 自己也有檔案鎖）。回傳給人看的一句話。"""
    env = dict(os.environ, PATH=common.PATH)
    if subprocess.run([session_ctl.TMUX, "has-session", "-t", common.tmux_session(RELOAD_TMUX)], capture_output=True,
                      env=env).returncode == 0:
        return "上一個 reload 還在跑"
    argv = [str(common.HUB_DIR / "bin" / "reload"), *(["--notify", channel_id] if channel_id else []),
            *(["--alex"] if alex else [])]
    proc = subprocess.run([session_ctl.TMUX, "new-session", "-d", "-s", RELOAD_TMUX, "-x", "160", "-y", "50",
                           " ".join(argv) + "; sleep 120"], capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        return f"開不起來：{proc.stderr.strip()[:300]}"
    return ("🔄 reload 開始：檢查程式碼 → 備份 → 重開 hubd／儀表板" + ("／Alex" if alex else "")
            + f" → 驗收，約一分鐘，結果會貼在{'這裡' if channel_id else ' Alex 頻道'}（中間 bot 會斷線幾秒）")


def preflight() -> list[str]:
    """程式碼載不載得起來。回傳問題清單（空＝可以重開）。"""
    problems = []
    proc = _run([PY, "-m", "compileall", "-q", "hub", "projects"])
    if proc.returncode != 0:
        problems.append(f"語法錯誤：\n{_tail(proc)}")
    proc = _run([PY, "-c", IMPORTS])
    if proc.returncode != 0:
        problems.append(f"import 失敗：\n{_tail(proc)}")
    proc = _run([PY, "-m", "pytest", "tests", "-q", "-x", "-p", "no:cacheprovider"], timeout=300)
    if proc.returncode != 0:
        problems.append(f"測試沒過：\n{_tail(proc, 10)}")
    return problems


def backup(now: float) -> Path:
    # 名字要有年份、留最新的要照時間排：以前 %m%d 照字排，跨年後新的備份一做完就被刪掉（2026-11-20 審查）
    dest = BACKUPS / f"reload-{datetime.fromtimestamp(now, common.TZ_TAIPEI):%Y%m%d-%H%M%S}"
    dest.mkdir(parents=True, exist_ok=True)
    for f in common.STATE_DIR.glob("*.json"):
        shutil.copy2(f, dest / f.name)
    olds = sorted((d for d in BACKUPS.glob("reload-*") if d != dest), key=lambda d: d.stat().st_mtime)
    for old in olds[:max(0, len(olds) - (KEEP_BACKUPS - 1))]:
        shutil.rmtree(old, ignore_errors=True)
    return dest


def loaded(label: str) -> bool:
    return _run(["launchctl", "print", f"{DOMAIN}/{label}"]).returncode == 0


def kick(label: str, restart: bool) -> bool:
    argv = ["launchctl", "kickstart", *(["-k"] if restart else []), f"{DOMAIN}/{label}"]
    return _run(argv).returncode == 0


def _get_json(url: str) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            return json.loads(resp.read() or b"{}")
    except Exception:  # noqa: BLE001
        return {}


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def restart_alex(force: bool) -> str:
    """回傳一句話（給結果表）。"""
    if not supervisor.alive():
        return "本來就沒在跑（supervisor 會開）"
    deadline = time.time() + (0 if force else ALEX_WAIT_S)
    while session_ctl.busy() and time.time() < deadline:
        say("  Alex 正在跑，等它這輪做完…")
        time.sleep(10)
    if session_ctl.busy() and not force:
        return "正在跑，等了 10 分鐘還沒停，這次沒重開（--force 硬重開）"
    proc = _run([PY, str(common.HUB_DIR / "hub" / "supervisor.py"), "restart"], timeout=120)
    return "重開了（接回原本的對話）" if proc.returncode == 0 else f"重開失敗：{_tail(proc, 3)}"


def verify(t0: float, wait_s: float) -> list[tuple[bool, str]]:
    """等到全部綠或時間到。回傳 [(通過, 說明)]。"""
    deadline = time.time() + wait_s
    while True:
        rows = []
        h = _get_json(f"http://{common.EVENT_HOST}:{common.INTAKE_PORT}/health")
        rows.append((bool(h.get("ok") and h.get("discord")),
                     "hubd：" + ("Discord 連上" if h.get("discord") else "活著但 Discord 還沒連上" if h.get("ok") else "沒回應")))
        rows.append((_http_ok(f"http://127.0.0.1:{common.DASHBOARD_PORT}/healthz"), "儀表板"))
        sv = supervisor.load_state()
        rows.append(((sv.get("checked_at") or 0) >= t0, "supervisor：" + (
            "剛跑完一輪" if (sv.get("checked_at") or 0) >= t0 else "重載後還沒跑完一輪")))
        from hub import system
        if system.is_off():           # 整套系統關著：Alex 本來就不該在，不等它、不算紅
            rows.append((True, "Alex：系統關著（/system on 打開）"))
            rows += _watcher_rows()
            if all(ok for ok, _ in rows) or time.time() >= deadline:
                return rows
            time.sleep(5)
            continue
        alive = supervisor.alive()
        screen = supervisor.screen_state(supervisor.pane_text(40)) if alive else "down"
        alex_note = {"ok": "畫面正常", "down": "沒在跑", "trust_dialog": "卡在資料夾信任框——要你自己按（不會有人替你按）",
                     "permission_prompt": "在等權限確認", "dev_warning": "開發 channel 警告（supervisor 會按）"}
        rows.append((alive and screen == "ok", f"Alex：{alex_note.get(screen, screen)}"))
        ch = supervisor.channel_health()
        rows.append((bool(ch.get("ok")), "alex_events：" + ("通" if ch.get("ok") else f"不通（{ch.get('error', '')}）")))
        dc = alive and supervisor.discord_plugin_running(supervisor.process_table(), supervisor.alex_claude_pid())
        rows.append((dc, "Alex 的 Discord plugin：" + ("在跑" if dc else "不在（收不到 Discord；supervisor 兩分鐘後會重開 Alex）")))
        rows += _watcher_rows()
        if all(ok for ok, _ in rows) or time.time() >= deadline:
            return rows
        time.sleep(5)


def _watcher_rows() -> list[tuple[bool, str]]:
    rows = []
    for key, proj in common.projects().items():
        state_path = projects.watcher_state_path(proj)
        if not state_path:
            continue
        last = common.load_json(state_path, {}).get("last_ok_tick")
        try:
            age = time.time() - datetime.fromisoformat(last).timestamp() if last else None
        except ValueError:
            age = None
        fresh = age is not None and age < supervisor.WATCHER_STALE_S
        rows.append((fresh, f"{proj.get('name', key)} watcher：" + (
            f"{round(age / 60)} 分鐘前跑過" if age is not None else "從來沒成功過")))
    return rows


def alex_tools_stale(started_at: float | None, hub_dir: Path | None = None) -> bool:
    """Alex 的 alex_events（MCP，hub/event_channel.py 和它 import 的 hub/*.py）是 Alex 開起來時載入的：
    之後 hub 的程式改了，hubd 重開了，Alex 的工具還是舊版（2026-11-20：上限改 10 之後 open_session 還擋 4 個）。"""
    if not started_at:
        return False
    newest = max((f.stat().st_mtime for f in (hub_dir or common.HUB_DIR / "hub").glob("*.py")), default=0)
    return newest > float(started_at)


def side_note() -> str:
    w = [x for x in workers.load().values() if x.get("state") == workers.RUNNING]
    s = [x for x in named.load().values() if x.get("state") == named.ACTIVE]
    note = f"worker {len(w)} 個、具名 session {len(s)} 個沒動（各自獨立，不受影響）"
    if alex_tools_stale(supervisor.load_state().get("started_at")):
        note += "；Alex 的工具還是舊版，要重開 Alex 才載入（Alex 自己會 restart-me，或按 /restart）"
    return note


def main() -> int:
    ap = argparse.ArgumentParser(description="安全重載 alex-hub", formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__)
    ap.add_argument("--alex", action="store_true", help="連 Alex 也重開（接回原本的對話）")
    ap.add_argument("--force", action="store_true", help="檢查沒過也照做；Alex 在跑也重開")
    ap.add_argument("--dry-run", action="store_true", help="只檢查、不動")
    ap.add_argument("--notify", default="", help="結果發到哪個 Discord 頻道（預設 Alex 頻道）")
    ap.add_argument("--quiet", action="store_true", help="不發 Discord")
    args = ap.parse_args()

    def post(text: str) -> None:
        if not args.quiet:
            common.discord_post(text, args.notify or None)

    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(common.STATE_DIR / "reload.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        say("另一個 reload 正在跑，這次不做")
        return 2

    t0 = time.time()
    say("① 檢查程式碼（compile、import、測試）…")
    problems = preflight()
    for p in problems:
        say(f"  ✗ {p}")
    if not problems:
        say("  ✓ 都過了")
    if args.dry_run:
        say("（--dry-run：到這裡為止）")
        return 1 if problems else 0
    if problems and not args.force:
        post("🛑 **reload 沒做**：程式碼有問題，重開會讓 hub 起不來。\n```\n"
             + "\n".join(problems)[:1500] + "\n```\n修好再跑，或 `bin/reload --force`")
        say("沒重開。修好再跑，或加 --force")
        return 2

    say("② 備份狀態檔…")
    dest = backup(t0)
    say(f"  → {dest}")

    say("③ 重開 hubd、儀表板…")
    missing = [lbl for lbl in HUB_AGENTS if not loaded(lbl)]
    if missing:
        say(f"  launchd 少了 {', '.join(missing)}，重新安裝三個 agent")
        proc = _run([PY, str(common.HUB_DIR / "hub" / "supervisor.py"), "install"])
        say("  " + _tail(proc, 4).replace("\n", "\n  "))
    else:
        for lbl in (supervisor.HUBD_LABEL, supervisor.DASHBOARD_LABEL):
            say(f"  {lbl}：{'✓' if kick(lbl, restart=True) else '✗ kickstart 失敗'}")

    alex = "沒動"
    if args.alex:
        say("④ 重開 Alex…")
        alex = restart_alex(args.force)
        say(f"  {alex}")

    say("⑤ 跑一次 supervisor（Alex 掛了會接回、收 worker、巡檢）…")
    kick(supervisor.SUPERVISOR_LABEL, restart=False)
    for label in projects.watcher_labels():       # 各專案的 watcher 也立刻跑一輪（本來 5 分鐘內就會跑）
        if loaded(label):
            kick(label, restart=False)

    say("⑥ 驗收（最多 90 秒）…")
    rows = verify(t0, 90)
    ok = all(good for good, _ in rows)
    for good, text in rows:
        say(f"  {'✅' if good else '🔴'} {text}")
    took = round(time.time() - t0)
    summary = (f"🔄 **reload {'完成' if ok else '做完了，但有紅的'}**（{took} 秒 · 檢查"
               f"{'✅' if not problems else '⚠️ 沒過、--force'} · 備份 `{dest.name}` · Alex {alex}）\n"
               + "\n".join(f"{'✅' if good else '🔴'} {text}" for good, text in rows)
               + f"\n-# {side_note()}")
    post(summary)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
