"""owner 自己開的 tmux（不是具名 session、hub 不轉貼、不給 remote 看）：mini 重開之後照原樣開回來。

2026-11-18 mini 一天重開五次（多半是停電），某個專案的 Claude Code 對話、某個網頁伺服器每次都要人手開。
登記在 STATE_DIR/user_tmux.json；supervisor 每分鐘看一次：
- tmux session 不在就整個開，某個視窗不在就補那個視窗（同一個視窗 10 分鐘最多試一次，開不起來不會一直重試）
- Claude Code 視窗：包在 login zsh 裡跑（owner /exit 之後留著 shell，不會被當成不見又開一次），
  設 CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1；開之前順著 continued-in 找最新那份，開著的時候照實際的 session id 跟著走
- 不要了：`python hub/user_tmux.py rm <名字>`（只是不再管，不會關掉正在跑的）

    python hub/user_tmux.py list
    python hub/user_tmux.py add-claude <名字> <資料夾> <session id> [claude 的其他參數…]
    python hub/user_tmux.py add-cmd <名字> <視窗名> <資料夾> -- <指令…>
    python hub/user_tmux.py rm <名字>
"""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import claude_live, common  # noqa: E402

REGISTRY = common.STATE_DIR / "user_tmux.json"
LOCK_FILE = common.STATE_DIR / "user_tmux.lock"
TMUX = "/opt/homebrew/bin/tmux"
RETRY_S = 600                        # 同一個視窗多久最多試一次（記在登記檔的 _tried：supervisor 每次是新程式）


@contextmanager
def _registry():
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = common.load_json(REGISTRY, {})
        yield data
        tmp = REGISTRY.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(REGISTRY)


def load() -> dict:
    return common.load_json(REGISTRY, {})


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([TMUX, *args], capture_output=True, text=True, env=dict(os.environ, PATH=common.PATH))


def claude_shell(session_id: str, args: list[str]) -> list[str]:
    """純函式（有測試）。Claude Code 視窗要跑的指令：login zsh 裡接回對話，結束後留著 shell。"""
    inner = " ".join([
        f"export PATH={shlex.quote(common.PATH)};",
        f"export {claude_live.NO_HANDOFF_ENV}=1;",
        "claude", "--resume", shlex.quote(session_id), *map(shlex.quote, args), ";",
        "exec /bin/zsh -l",
    ])
    return ["/bin/zsh", "-lc", inner]


def window_command(win: dict) -> list[str]:
    """純函式（有測試）。"""
    if win.get("claude"):
        c = win["claude"]
        return claude_shell(c["session_id"], list(c.get("args") or []))
    return list(win["cmd"])


def missing_windows(defn: dict, have: set[str] | None) -> list[dict]:
    """純函式（有測試）。have＝這個 tmux session 現在有的視窗名（session 不在就是 None）。"""
    wins = defn.get("windows") or []
    if have is None:
        return list(wins)
    return [w for w in wins if w["name"] not in have]


def _windows(name: str) -> set[str] | None:
    proc = _tmux("list-windows", "-t", f"={name}", "-F", "#{window_name}")
    return set(proc.stdout.split("\n")) - {""} if proc.returncode == 0 else None


def _norm(cwd: str) -> str:
    from hub import named
    return str(named._true_case(Path(cwd).expanduser().resolve()))


def _follow_latest(win: dict) -> None:
    c = win.get("claude")
    if not c:
        return
    folder = common.transcript_dir(Path(win["cwd"]))
    if (folder / f"{c['session_id']}.jsonl").exists():
        c["session_id"] = claude_live.latest_leaf(folder, c["session_id"])


def revive(now: float | None = None) -> list[str]:
    """不在的開回來。回傳開了哪些（「名字:視窗」）。"""
    now = time.time() if now is None else now
    opened: list[str] = []
    with _registry() as reg:
        tried = reg.setdefault("_tried", {})
        for name, defn in reg.items():
            if name.startswith("_"):
                continue
            have = _windows(name)
            for win in missing_windows(defn, have):
                key = f"{name}:{win['name']}"
                if now - float(tried.get(key) or 0) < RETRY_S or not Path(win["cwd"]).is_dir():
                    continue
                tried[key] = now
                _follow_latest(win)
                if win.get("claude") and claude_live.session_in_use(win["claude"]["session_id"]):
                    continue                # 別的終端機正開著這段對話：不要再開一支同時寫
                cmd = window_command(win)
                if have is None:
                    proc = _tmux("new-session", "-d", "-s", name, "-n", win["name"], "-x", "200", "-y", "50",
                                 "-c", win["cwd"], *cmd)
                    have = set() if proc.returncode == 0 else None
                else:
                    proc = _tmux("new-window", "-d", "-t", f"={name}:", "-n", win["name"], "-c", win["cwd"], *cmd)
                if proc.returncode == 0:
                    have = (have or set()) | {win["name"]}
                    opened.append(key)
    return opened


def _claude_child(pane_pid: int) -> int | None:
    proc = subprocess.run(["pgrep", "-a", "-P", str(pane_pid), "-f", "claude"], capture_output=True, text=True)
    pids = proc.stdout.split()
    return int(pids[0]) if pids else None


def sync_live() -> list[str]:
    """Claude Code 視窗：照跑著的程式實際用的 session id 更新登記（/clear、/resume、分出去都跟得上）。"""
    changed: list[str] = []
    with _registry() as reg:
        for name, defn in reg.items():
            if name.startswith("_"):
                continue
            for win in defn.get("windows") or []:
                if not win.get("claude"):
                    continue
                proc = _tmux("display-message", "-p", "-t", f"={name}:{win['name']}", "#{pane_pid}")
                pid = proc.stdout.strip()
                if proc.returncode != 0 or not pid.isdigit():
                    continue
                live = claude_live.live_session_id(_claude_child(int(pid)), win["cwd"])
                if live and live != win["claude"]["session_id"]:
                    win["claude"]["session_id"] = live
                    changed.append(f"{name}:{win['name']}")
    return changed


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["list"]:
        for name, defn in load().items():
            if name.startswith("_"):
                continue
            for w in defn.get("windows") or []:
                what = f"claude --resume {w['claude']['session_id']}" if w.get("claude") else " ".join(w["cmd"])
                print(f"{name}:{w['name']}  {w['cwd']}  {what}")
        return 0
    if argv[:1] == ["add-claude"] and len(argv) >= 4:
        name, cwd, sid, *rest = argv[1:]
        if not claude_live.UUID_RE.match(sid):
            raise SystemExit("session id 要是 uuid")
        with _registry() as reg:
            defn = reg.setdefault(name, {"windows": []})
            defn["windows"] = [w for w in defn["windows"] if w["name"] != name] + [
                {"name": name, "cwd": _norm(cwd), "claude": {"session_id": sid, "args": rest}}]
        return 0
    if argv[:1] == ["add-cmd"] and "--" in argv and len(argv) >= 6:
        cut = argv.index("--")
        name, win, cwd = argv[1:cut]
        with _registry() as reg:
            defn = reg.setdefault(name, {"windows": []})
            defn["windows"] = [w for w in defn["windows"] if w["name"] != win] + [
                {"name": win, "cwd": _norm(cwd), "cmd": argv[cut + 1:]}]
        return 0
    if argv[:1] == ["rm"] and len(argv) == 2:
        with _registry() as reg:
            reg.pop(argv[1], None)
            for key in [k for k in reg.get("_tried", {}) if k.startswith(argv[1] + ":")]:
                reg["_tried"].pop(key)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
