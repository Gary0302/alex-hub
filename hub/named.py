#!/usr/bin/env python3
"""具名 session：Alex 以外，owner 想多開的常駐 Claude Code 對話（各自的模型、各自的 context）。

一個 session 綁一個 Discord 頻道（或討論串）：
- owner 在那裡講話 → hubd 用 bracketed paste 貼進 session 的輸入框（session 在跑也行，Claude Code 會排隊）
- session 講的話（transcript 裡 assistant 的文字）→ hubd 貼回那個頻道；中途的旁白用小字，最後的回答用正常字

session 本身不帶 Discord plugin、不知道 Discord 的存在。所以**不能開在 Alex 頻道（和它底下的討論串）**：
plugin 會把那裡的訊息也送給 Alex（server.ts：討論串沿用上層頻道的設定）。

    named.py launch <name>    tmux 裡跑的那一行（execvp claude）
    named.py list

跟 worker 一樣：env -i（不繼承密鑰）、--strict-mcp-config 只帶 connect 和 alex_tools（role=session，
只有 propose_user_reply：設計給用戶的回覆，owner 按了才發）、跑在 sessions/
（.claude/settings.json：Discord plugin 關、deny 規則與 hook 跟 Alex 一樣）。
跟 worker 不一樣：不會自己結束；/session end 之後同名再開＝接回同一段對話（--resume）。
閒 6 小時 supervisor 會先關 tmux（記憶體上限），下一則訊息再接回；設了「一直開著」（/session keep，entry["keep"]）的不關，
tmux 不在（mini 重開、掛掉）supervisor 也會自己開回來。每天 session_digest_hour 在 Alex 頻道列出還開著、
沒設的，附「一直開著」「結束」按鈕（owner 2026-11-16：「alex will tell me what have not close and I can set some of
them permanently open」）。

也可以開在 ~/code 底下任何資料夾（/session new <名字> folder:<資料夾>，沒有就建；owner 2026-11-05：hub 不只服務一個專案）。
那時 cwd 不在 sessions/，所以 settings.json（deny、hook、Discord plugin 關）和 CLAUDE.md 用 --settings、
--append-system-prompt-file 明講帶上。hub/handoff.py 交接過來的也走這條。
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import claude_live, claude_state, common, session_ctl, workers  # noqa: E402

SESSIONS_DIR = common.HUB_DIR / "sessions"
REGISTRY = common.STATE_DIR / "sessions.json"
LOCK_FILE = common.STATE_DIR / "sessions.lock"
ATTACH_DIR = Path.home() / ".cache" / "alex-hub" / "discord"
CODE_DIR = Path.home() / "code"
TRUST_PROMPT = "Is this a project you created or one you trust"
TMUX = session_ctl.TMUX
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
ACTIVE, ENDED = "active", "ended"
MAX_ACTIVE = 10                 # owner 2026-11-20：「改成10，用量我不在乎，你只要確保記憶體跟硬碟能夠支撐就好」
MIN_FREE_MEM_PCT = 20           # 開新的之前 mini 至少要剩這麼多可用記憶體（16GB 的 20%≈3GB；一個 session 約 0.5GB）
MIN_FREE_DISK_GB = 10
CHUNK = 1900
PROGRESS_MAX = 400


class SessionError(RuntimeError):
    pass


@contextmanager
def _registry():
    """讀改寫 sessions.json（檔案鎖：hubd 的 relay 跟指令會同時動它）。"""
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


def tmux_name(name: str) -> str:
    return f"s-{name}"


def workdir(entry: dict) -> Path:
    return Path(entry.get("cwd") or SESSIONS_DIR)


def transcript(entry: dict) -> Path:
    return common.transcript_dir(workdir(entry)) / f"{entry['session_id']}.jsonl"


def _true_case(path: Path) -> Path:
    """APFS 不分大小寫，但 resolve() 留著 owner 打的大小寫。不換回真正的寫法，受保護的資料夾換個大小寫（My-App）就擋不到；
    對話紀錄的資料夾也會對不上（Claude Code 用的是 getcwd() 回傳的真正寫法）。"""
    out = Path(path.anchor)
    for part in path.parts[1:]:
        try:
            names = os.listdir(out)
        except OSError:
            names = []
        if part not in names:
            part = next((name for name in names if name.casefold() == part.casefold()), part)
        out /= part
    return out


def resolve_dir(spec: str) -> tuple[Path, bool]:
    """owner 指定的資料夾 → (絕對路徑, 是不是剛建的)。相對路徑從 ~/code 算，沒有就建。
    只能在 ~/code 底下；有人在用的 clone 和 hub 自己不行：watcher 會把 clone 拉回 main，
    而在 hub 裡做事等於能改自己的護欄。"""
    spec = (spec or "").strip()
    if not spec or spec == ".":
        raise SessionError("要指定 ~/code 底下的資料夾")
    try:
        raw = Path(spec).expanduser()
        if ".." in raw.parts:
            raise SessionError("路徑不能有 ..")
        resolved = _true_case((raw if raw.is_absolute() else CODE_DIR / raw).resolve())
    except (OSError, ValueError, RuntimeError) as exc:
        raise SessionError(f"這個路徑不行（{type(exc).__name__}）") from None
    try:
        rel = resolved.relative_to(_true_case(CODE_DIR.resolve()))
    except ValueError:
        raise SessionError("只能開在 ~/code 底下") from None
    if not rel.parts or any(part.startswith(".") for part in rel.parts):
        raise SessionError("要指定 ~/code 底下的資料夾（不能是隱藏資料夾）")
    from hub import projects
    busy = [common.HUB_DIR, *projects.protected_paths()]
    for path in map(lambda b: _true_case(Path(b).resolve()), busy):
        if resolved == path or path in resolved.parents:
            raise SessionError(f"`{path.name}` 不能當 session 的工作目錄（watcher 或 hub 在用）。"
                               "要動這個專案就開一般 session（不指定 folder），它會開 worktree")
    try:
        if resolved.exists() and not resolved.is_dir():
            raise SessionError(f"{resolved} 不是資料夾")
        created = not resolved.exists()
        resolved.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        raise SessionError(f"建不了 {resolved}（{type(exc).__name__}）") from None
    return resolved, created


def standalone(path: Path) -> bool:
    """剛建的資料夾是不是真的什麼都沒有：不在任何 repo 或專案裡面。existing-repo/newdir 不算，那裡的 hook 還是會跑。"""
    root = _true_case(CODE_DIR.resolve())
    for parent in [path, *path.parents]:
        if parent == root:
            return True
        if (parent / ".git").exists() or (parent / ".claude").exists():
            return False
    return False


def on_trust_prompt(tmux: str) -> bool:
    return TRUST_PROMPT in session_ctl.strip_ansi(session_ctl._capture(escapes=True, target=tmux))


def by_channel(channel_id) -> dict | None:
    """這個頻道綁的 session；開著的優先（同一個頻道可能先後綁過好幾個）。"""
    here = [s for s in load().values() if s.get("channel_id") == str(channel_id)]
    return next((s for s in here if s.get("state") == ACTIVE), here[-1] if here else None)


def find(name_or_tmux: str) -> dict | None:
    name = name_or_tmux.removeprefix("s-")
    entry = load().get(name)
    return entry if entry and entry.get("state") == ACTIVE else None


def alex_channels() -> set[str]:
    """Discord plugin 會把這些頻道（和底下的討論串）的訊息送給 Alex。"""
    groups = common.load_json(common.DISCORD_ACCESS, {}).get("groups") or {}
    return ({str(k) for k in groups} | {str(common.config().get("notify_channel_id") or "")}) - {""}


def check_name_and_channel(name: str, channel_id, parent_id, alex: set[str]) -> None:
    """純函式（有測試）。"""
    if not NAME_RE.match(name) or name == "alex" or name.startswith("s-"):
        raise SessionError("名字只能用小寫英數和 -（最多 20 字），不能叫 alex、也不能用 s- 開頭（那是 tmux 的前綴）")
    if str(channel_id) in alex or (parent_id and str(parent_id) in alex):
        raise SessionError("Alex 頻道（和它底下的討論串）的訊息 Discord plugin 也會送給 Alex，"
                           "兩個 session 會搶著回。請在別的頻道（或那裡的討論串）打 /session new")


def _alive(tmux: str) -> bool:
    return workers._alive(tmux)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _precheck(reg: dict, name: str) -> None:
    entry = reg.get(name)
    if entry and entry["state"] == ACTIVE and _alive(tmux_name(name)):
        raise SessionError(f"`{name}` 已經開著（在 <#{entry['channel_id']}>）")
    # 只算真的在跑的：mini 重開過、tmux 死了的不該擋 owner 開新的（下一則訊息才會接回）
    if sum(s["state"] == ACTIVE and s["name"] != name and _alive(tmux_name(s["name"])) for s in reg.values()) >= MAX_ACTIVE:
        raise SessionError(f"同時最多 {MAX_ACTIVE} 個 session，先 `/session end` 一個")
    problem = room_problem(_free_mem_pct(), _free_disk_gb())
    if problem:
        raise SessionError(problem)


def _free_mem_pct() -> int | None:
    """macOS 估的可用記憶體百分比（`memory_pressure` 印的 System-wide memory free percentage）。讀不到＝None，不擋。"""
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level"],
                             capture_output=True, text=True, timeout=5).stdout
        return int(out.strip())
    except Exception:  # noqa: BLE001
        return None


def _free_disk_gb() -> float | None:
    try:
        return shutil.disk_usage(Path.home()).free / 2**30
    except OSError:
        return None


def room_problem(mem_pct: int | None, disk_gb: float | None) -> str | None:
    """上限拉到 10 個之後真正的關卡：記憶體或硬碟不夠就不開新的（已經開著的不動）。"""
    if mem_pct is not None and mem_pct < MIN_FREE_MEM_PCT:
        return f"mini 的記憶體只剩 {mem_pct}% 可用（開新的至少要留 {MIN_FREE_MEM_PCT}%），先 `/session end` 一個"
    if disk_gb is not None and disk_gb < MIN_FREE_DISK_GB:
        return f"mini 的硬碟只剩 {disk_gb:.1f}GB（開新的至少要留 {MIN_FREE_DISK_GB}GB），先清出空間"
    return None


def _check_folder(name: str, entry: dict | None, cwd) -> None:
    """同名接回時資料夾不能偷換：對話紀錄在原本的資料夾，換了就接不回。
    但從來沒講過話（沒有對話紀錄）就沒東西要顧，直接改綁新的資料夾
    （2026-11-13：/session new rl-exp folder:webapp，名字剛開過一次在 sessions/，被擋了）。"""
    if not entry or not cwd or str(workdir(entry)) == str(cwd) or not transcript(entry).exists():
        return
    raise SessionError(f"`{name}` 綁在 {workdir(entry)}（對話紀錄在那裡），不能改開在 {cwd}。"
                       f"要開在那個資料夾就換個名字")


def precheck(name: str, cwd=None, created: bool = False) -> None:
    """開討論串之前先擋（create 會再擋一次）：不然失敗了還留下一個空的討論串，bot 刪不掉。
    cwd＝resolve_dir 的結果；created＝那是剛替他建的，擋下來就收回去，不留空資料夾。"""
    if not NAME_RE.match(name) or name == "alex" or name.startswith("s-"):
        raise SessionError("名字只能用小寫英數和 -（最多 20 字），不能叫 alex、也不能用 s- 開頭（那是 tmux 的前綴）")
    reg = load()
    _precheck(reg, name)
    try:
        _check_folder(name, reg.get(name), cwd)
    except SessionError:
        if created and cwd is not None:
            try:
                Path(cwd).rmdir()
            except OSError:
                pass
        raise


def create(name: str, channel_id, parent_id=None, model: str | None = None, effort: str | None = None,
           *, session_id: str | None = None, cwd=None, move: bool = False) -> tuple[dict, bool]:
    """開新的或接回舊的（同名）。回傳 (entry, 是不是接回)。
    session_id、move＝交接用：沿用同一段對話的 id，資料夾可以換（對話紀錄已經放到新的地方了）。"""
    name = (name or "").strip().lower()
    check_name_and_channel(name, channel_id, parent_id, alex_channels())
    with _spawn_lock(name):              # 登記到開完都拿著：中間不會被 /session end、keep 的重開插隊
        entry, resumed = _register(name, channel_id, model, effort, session_id=session_id, cwd=cwd, move=move)
        _spawn(entry)
    return entry, resumed


def _register(name: str, channel_id, model: str | None, effort: str | None, *, session_id: str | None,
              cwd, move: bool) -> tuple[dict, bool]:
    with _registry() as reg:
        for other in reg.values():
            if other["name"] != name and other["state"] == ACTIVE and other["channel_id"] == str(channel_id):
                raise SessionError(f"這個頻道已經綁著 `{other['name']}`，先 `/session end`")
        _precheck(reg, name)
        entry = reg.get(name)
        resumed = entry is not None
        if entry and session_id and entry.get("session_id") != session_id:
            raise SessionError(f"`{name}` 這個名字已經是另一段對話，換一個")
        if not move:
            _check_folder(name, entry, cwd)
        entry = entry or {"name": name, "session_id": session_id or str(uuid.uuid4()), "created_at": time.time()}
        if cwd:
            entry["cwd"] = str(cwd)
        elif move:
            entry.pop("cwd", None)
        entry.update(channel_id=str(channel_id), state=ACTIVE, started_at=time.time(),
                     model=model or entry.get("model") or common.setting("session_model"),
                     effort=effort or entry.get("effort") or common.setting("session_effort"))
        # 接回時只轉之後的新訊息，不把整段舊對話再貼一次
        entry["offset"] = _size(transcript(entry))
        reg[name] = entry
        return dict(entry), resumed


def _follow_latest(entry: dict) -> None:
    """接回之前：對話被 Claude Code 續寫到別的 id 了（轉到背景、mini 重開時分出去的），改登記成最新那份。
    新那份前面是抄過去的舊對話，Discord 已經看過（或不需要再看）：relay 從它現在的結尾開始。"""
    if not entry.get("session_id"):
        return
    path = transcript(entry)
    if not path.exists():
        return
    leaf = claude_live.latest_leaf(path.parent, entry["session_id"])
    if leaf == entry["session_id"]:
        return
    old = entry["session_id"]
    size = (path.parent / f"{leaf}.jsonl").stat().st_size
    with _registry() as reg:
        cur = reg.get(entry["name"])
        if cur and cur.get("session_id") == old:
            cur["session_id"], cur["offset"] = leaf, size
    entry["session_id"], entry["offset"] = leaf, size
    common.append_event({"ts": common.now_taipei(), "source": "named", "kind": "session_followed",
                         "title": entry["name"], "meta": {"from": old, "to": leaf}})


def _record_pid(name: str, tmux: str) -> None:
    """記下 pane 的 pid（env -i → python → exec claude，同一個 pid）：之後照 ~/.claude/sessions/<pid>.json 跟著實際的 id 走。"""
    pid = _pane_pid(tmux)
    with _registry() as reg:
        if name in reg:
            if pid:
                reg[name]["pid"] = pid
            else:
                reg[name].pop("pid", None)


def _spawn(entry: dict) -> None:
    from hub import system
    if system.is_off():                     # 系統關著（hub/system.py）：任何路徑都不開（/session new、接回、一直開著）
        raise SessionError(system.refusal(f"session `{entry['name']}`"))
    tmux = tmux_name(entry["name"])
    subprocess.run([TMUX, "kill-session", "-t", common.tmux_session(tmux)], capture_output=True,
                   env=dict(os.environ, PATH=common.PATH))
    _follow_latest(entry)
    env = [f"{k}={os.environ[k]}" for k in workers._PASS_ENV if os.environ.get(k)]
    env += [f"PATH={common.PATH}", "TERM=xterm-256color", "LANG=en_US.UTF-8", "PYTHONUTF8=1",
            f"{claude_live.NO_HANDOFF_ENV}=1",       # 關掉的時候不要轉到背景、分出新 id
            f"ALEX_HUB={common.HUB_DIR}"]             # prompt 裡的指令用 $ALEX_HUB，不寫死安裝位置
    SESSIONS_DIR.mkdir(exist_ok=True)
    cwd = workdir(entry)
    if not cwd.is_dir():
        raise SessionError(f"資料夾 {cwd} 不見了")
    try:                               # 開之前先標「還沒確認開好」：開好到標記之間的空檔，deliver 會直接貼
        _unready_file(tmux).write_text(str(time.time()))
    except OSError as exc:
        raise SessionError(f"記不了啟動狀態（{exc}），沒開") from exc
    proc = subprocess.run(
        [TMUX, "new-session", "-d", "-s", tmux, "-x", "200", "-y", "50", "-c", str(cwd),
         "env", "-i", *env, str(common.HUB_DIR / ".venv" / "bin" / "python"),
         str(Path(__file__).resolve()), "launch", entry["name"]],
        capture_output=True, text=True, env=dict(os.environ, PATH=common.PATH))
    if proc.returncode != 0:
        raise SessionError(f"開 tmux session 失敗：{proc.stderr.strip()[:200]}")
    _record_pid(entry["name"], tmux)
    common.append_event({"ts": common.now_taipei(), "source": "named", "kind": "session_start",
                         "title": entry["name"], "meta": {"model": entry["model"], "effort": entry["effort"]}})


def _accept_trust(tmux: str) -> None:
    """資料夾信任框的預設是 No：往下一格選 Yes。"""
    env = dict(os.environ, PATH=common.PATH)
    subprocess.run([TMUX, "send-keys", "-t", common.tmux_pane(tmux), "Down"], capture_output=True, env=env, timeout=15)
    time.sleep(0.5)
    subprocess.run([TMUX, "send-keys", "-t", common.tmux_pane(tmux), "Enter"], capture_output=True, env=env, timeout=15)


def wait_ready(tmux: str, timeout: float = 45, trust: bool = False) -> bool:
    """等輸入框出現（claude 開起來了）。trust＝資料夾是 owner 自己指定的，信任框可以替他答 Yes；
    沒指定的一律不碰（跟 Alex 的信任框同一條規矩：repo 裡的 hook 會直接執行）。"""
    deadline = time.time() + timeout
    answered = False
    while time.time() < deadline:
        raw = session_ctl._capture(escapes=True, target=tmux)
        if TRUST_PROMPT in session_ctl.strip_ansi(raw):
            if not trust:
                return False
            if not answered:
                _accept_trust(tmux)
                answered = True
        elif session_ctl.screen_info(raw)["input_box"]:
            try:
                _unready_file(tmux).unlink()
            except OSError:
                pass
            return True
        time.sleep(1.5)
    return False


def _existing_thread(entry: dict | None, parent: str) -> str | None:
    if not entry:
        return None
    here = common.discord_api("GET", f"/channels/{entry['channel_id']}")
    if not here or str(here.get("parent_id")) != str(parent):
        return None
    if (here.get("thread_metadata") or {}).get("archived"):
        common.discord_api("PATCH", f"/channels/{entry['channel_id']}", {"archived": False})
    return str(entry["channel_id"])


def open_thread(name: str, *, cwd=None, model: str | None = None, effort: str | None = None,
                session_id: str | None = None, trust: bool = False, move: bool = False,
                starter: str = "", wait: bool = True) -> tuple[dict, bool, bool]:
    """REST 版的 /session new：交接、Alex 的 open_session、遙控器用（斜線指令走 hubd 的 gateway 那條）。
    討論串掛在 #status 底下、同名沿用。回傳 (entry, 是不是接回, 輸入框出現了沒)。wait=False＝不等輸入框（第三個一律 False）。"""
    name = (name or "").strip().lower()
    parent = common.discord_channel_named(common.HUB_CHANNEL)
    if not parent:
        raise SessionError("找不到 #status 頻道")
    check_name_and_channel(name, parent, None, alex_channels())
    precheck(name, None if move else cwd)          # 交接（move）本來就會換資料夾
    channel = (_existing_thread(load().get(name), parent)
               or common.discord_thread(parent, name, starter or f"🗂️ session `{name}`"))
    if not channel:
        raise SessionError("開討論串失敗")
    entry, resumed = create(name, channel, parent, model, effort, session_id=session_id, cwd=cwd, move=move)
    return entry, resumed, wait and wait_ready(tmux_name(name), timeout=90, trust=trust)


class StaleGeneration(SessionError):
    """按的是舊清單：那個名字之後重開過（started_at 變了）。"""


def end(name: str, gen: int | None = None) -> dict | None:
    """gen＝每天清單按鈕上的世代：跟現在的不同就不動（StaleGeneration），在鎖裡核對。"""
    if not NAME_RE.match(name or ""):
        return None
    with _spawn_lock(name), _registry() as reg:      # 跟 ensure_running 同一把鎖：結束到一半不會被 keep 的重開開回來
        entry = reg.get(name)
        if not entry or entry["state"] != ACTIVE:
            return None
        if gen is not None and generation(entry) != gen:
            raise StaleGeneration(f"`{name}` 在這份清單之後重開過")
        subprocess.run([TMUX, "kill-session", "-t", common.tmux_session(tmux_name(name))], capture_output=True,
                       env=dict(os.environ, PATH=common.PATH))
        entry.update(state=ENDED, ended_at=time.time())
        return dict(entry)


def set_keep(name: str, on: bool, gen: int | None = None) -> dict:
    """一直開著（keep）：supervisor 不會閒置回收，tmux 不在也會自己開回來。回傳改完的 entry。
    gen＝每天清單按鈕上的世代（同 end）。"""
    name = (name or "").strip().lower().removeprefix("s-")
    with _registry() as reg:
        entry = reg.get(name)
        if not entry or entry.get("state") != ACTIVE:
            raise SessionError(f"沒有開著的 session `{name}`（`/session list` 看清單）")
        if gen is not None and generation(entry) != gen:
            raise StaleGeneration(f"`{name}` 在這份清單之後重開過")
        if on:
            entry["keep"] = True
        else:
            entry.pop("keep", None)
        return dict(entry)


def set_value(name: str, key: str, value: str) -> None:
    with _registry() as reg:
        if name in reg:
            reg[name][key] = value


@contextmanager
def _spawn_lock(name: str):
    """同一個 session 一次只開一個：supervisor 的 keep 重開跟 hubd 的「下一則訊息接回」可能同時發現它不在，
    _spawn 會先 kill 同名的 tmux，後開的會把先開的砍掉。"""
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(common.STATE_DIR / f"spawn-{name}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _unready_file(tmux: str) -> Path:
    return common.STATE_DIR / f"unready-{tmux}"


def unready(tmux: str) -> bool:
    """開了之後還沒有人看到它的輸入框（可能還在開機、卡在信任框）：貼訊息前要先等。wait_ready 看到才清掉。"""
    return _unready_file(tmux).exists()


def ensure_running(entry: dict) -> bool:
    """tmux 不在就開（--resume 接回）。拿到鎖之後重讀登記、再看一次：已經結束的不開、別人剛開好的不動。
    回傳這次有沒有開。"""
    name = entry["name"]
    with _spawn_lock(name):
        fresh = load().get(name)
        if not fresh or fresh.get("state") != ACTIVE or _alive(tmux_name(name)):
            return False
        _spawn(fresh)
        return True


def deliver(entry: dict, text: str) -> bool:
    """把 owner 的訊息貼進 session。session 死了就先接回來。回傳是不是重開過。"""
    tmux = tmux_name(entry["name"])
    was_dead = not _alive(tmux)
    if was_dead:
        ensure_running(entry)
    # 自己開的、別人（supervisor 的 keep 重開）開了還沒人確認的都一樣：等輸入框出現才貼
    if was_dead or unready(tmux):
        if not wait_ready(tmux):
            raise SessionError("session 重開了但 45 秒內沒看到輸入框，`/peek` 看一下")
    paste(tmux, text)
    return was_dead


def paste(tmux: str, text: str) -> None:
    """把一段文字送進 tmux 裡的 Claude Code（在跑也行，Claude Code 會排隊）。worker 的討論串也用這個。"""
    buf = f"hub-{tmux}"
    env = dict(os.environ, PATH=common.PATH)
    subprocess.run([TMUX, "load-buffer", "-b", buf, "-"], input=text, text=True, encoding="utf-8",
                   capture_output=True, env=env, timeout=15, check=True)
    # -p：bracketed paste，多行訊息不會被當成好幾次 Enter
    subprocess.run([TMUX, "paste-buffer", "-p", "-d", "-b", buf, "-t", common.tmux_pane(tmux)],
                   capture_output=True, env=env, timeout=15, check=True)
    time.sleep(0.8)
    subprocess.run([TMUX, "send-keys", "-t", common.tmux_pane(tmux), "Enter"], capture_output=True, env=env, timeout=15)


# ---------------------------------------------------------------------------
# relay：transcript → Discord
# ---------------------------------------------------------------------------

def relay_items(raw: bytes) -> tuple[list[tuple[str, str]], int]:
    """純函式（有測試）。raw＝transcript 從上次讀到的位置之後的 bytes。
    回傳 ([(kind, text)], 這次吃掉幾個 bytes)。kind：progress（中途旁白）／final（這一輪的回答）。
    只吃完整的行——最後一行可能還在寫。"""
    items: list[tuple[str, str]] = []
    used = 0
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            break
        used += len(line)
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("isSidechain"):
            continue
        done = goal_done(row)
        if done:
            items.append(("final", done))
            continue
        if row.get("type") != "assistant":
            continue
        msg = row.get("message") or {}
        texts = [b.get("text", "").strip() for b in msg.get("content") or []
                 if isinstance(b, dict) and b.get("type") == "text"]
        text = "\n\n".join(t for t in texts if t)
        if text:
            items.append(("final" if msg.get("stop_reason") == "end_turn" else "progress", text))
    return items, used


def goal_done(row: dict) -> str | None:
    """/goal 的條件成立了（transcript 的 goal_status，met 而且不是剛設好時那筆 sentinel）→ 討論串要看得到的一行。"""
    att = row.get("attachment") if row.get("type") == "attachment" else None
    if not isinstance(att, dict) or att.get("type") != "goal_status" or not att.get("met") or att.get("sentinel"):
        return None
    spent = []
    if att.get("iterations"):
        spent.append(f"{att['iterations']} 輪")
    if att.get("durationMs"):
        spent.append(f"{att['durationMs'] / 60000:.0f} 分鐘" if att["durationMs"] >= 60000
                     else f"{att['durationMs'] / 1000:.0f} 秒")
    why = " ".join(str(att.get("reason") or "").split())[:600]
    head = f"**目標達成**（{' · '.join(spent)}）" if spent else "**目標達成**"
    return f"{head}：{why}" if why else head


def follow_live(entry: dict, pane_pid: int | None, meta_dir: Path | None = None, now: float | None = None) -> bool:
    """純邏輯（有測試）：跑著的程式改寫別的 session 了（/clear、/resume、分出去），登記跟過去。回傳有沒有換。
    只認 tmux 還在、pane 的 pid 就是開的時候記下的那支（關掉後 pid 被別的 claude 拿去用不會認錯）。
    新檔前面可能是抄過去的舊對話：只轉貼比舊檔最後一則還新的；新檔還沒出現就下一輪再說。"""
    now = time.time() if now is None else now
    pid = entry.get("pid")
    if not pid or pane_pid != pid:
        return False
    live = claude_live.live_session_id(pid, workdir(entry), meta_dir)
    if not live or live == entry.get("session_id"):
        return False
    folder = common.transcript_dir(workdir(entry))
    new = folder / f"{live}.jsonl"
    if not new.exists():
        return False
    # 切點：舊檔最大的時間戳（抄過去的舊對話不重貼）。新檔要是剛建的（舊檔最後一筆之後、一小時內：/clear、分出去），
    # hubd 晚發現也照貼；不是的話（/resume 接回早就有的對話）再加上「現在減 30 秒」，那段的歷史不灌進來
    cutoff = claude_live.max_ts(folder / f"{entry['session_id']}.jsonl")
    try:
        born = claude_live.iso_utc(new.stat().st_birthtime)
    except (OSError, AttributeError):
        born = ""
    if not (born and born > cutoff and born > claude_live.iso_utc(now - 3600)):
        cutoff = max(cutoff, claude_live.iso_utc(now - 30))
    entry["session_id"], entry["offset"] = live, claude_live.offset_after(new, cutoff)
    return True


def _pane_pid(tmux: str) -> int | None:
    proc = subprocess.run([TMUX, "display-message", "-p", "-t", f"{common.tmux_session(tmux)}:", "#{pane_pid}"],
                          capture_output=True, text=True, env=dict(os.environ, PATH=common.PATH))
    pid = proc.stdout.strip()
    return int(pid) if proc.returncode == 0 and pid.isdigit() else None


def skip_long_line(path: Path, offset: int) -> int:
    """從 offset 往後找下一個換行，回傳要跳過幾個 byte（找不到＝那一行還沒寫完，0）。"""
    skipped = 0
    with open(path, "rb") as fh:
        fh.seek(offset)
        while chunk := fh.read(1_000_000):
            nl = chunk.find(b"\n")
            if nl >= 0:
                return skipped + nl + 1
            skipped += len(chunk)
    return 0


def take_new(name: str) -> list[tuple[str, str]]:
    pane = _pane_pid(tmux_name(name))       # 鎖外先問 tmux：不在就是 None
    with _registry() as reg:
        entry = reg.get(name)
        if not entry or entry["state"] != ACTIVE:
            return []
        path = transcript(entry)
        items: list[tuple[str, str]] = []
        try:
            with open(path, "rb") as fh:
                fh.seek(entry.get("offset", 0))
                raw = fh.read(2_000_000)
            items, used = relay_items(raw)
            if not used and len(raw) >= 2_000_000:
                used = skip_long_line(path, entry.get("offset", 0))
            entry["offset"] = entry.get("offset", 0) + used
            caught_up = len(raw) < 2_000_000
        except OSError:
            caught_up = True
        # 舊檔讀完了才換：換之前寫的最後一則不會掉
        if caught_up and follow_live(entry, pane):
            common.append_event({"ts": common.now_taipei(), "source": "named", "kind": "session_followed",
                                 "title": name, "meta": {"to": entry["session_id"], "why": "live"}})
        return items


def chunks(text: str, size: int = CHUNK) -> list[str]:
    """純函式（有測試）。照行切成 Discord 放得下的段；切在 ``` 裡面就補上收尾、下一段重開。"""
    out, cur, fence = [], "", False
    for line in text.splitlines():
        for piece in [line[i:i + size - 8] for i in range(0, len(line), size - 8)] or [""]:
            is_fence = piece.strip().startswith("```")
            if cur and len(cur) + 1 + len(piece) + 4 > size:
                if fence and is_fence:          # 切點剛好是收尾的 ```：收在這段
                    out.append(f"{cur}\n{piece}")
                    cur, fence = "", False
                    continue
                out.append(cur + ("\n```" if fence else ""))
                cur = "```" if fence else ""
            cur = f"{cur}\n{piece}" if cur else piece
            if is_fence:
                fence = not fence
    if cur.strip():
        out.append(cur)
    return out


def format_items(items: list[tuple[str, str]]) -> list[str]:
    """純函式（有測試）。旁白用小字（Discord 的 -# ），太長就截；回答照原樣切段。"""
    posts: list[str] = []
    for kind, text in items:
        if kind == "progress":
            short = text if len(text) <= PROGRESS_MAX else text[:PROGRESS_MAX] + "…"
            posts.append("\n".join(f"-# {line}" for line in short.splitlines() if line.strip()))
        else:
            posts.extend(chunks(text))
    return [p for p in posts if p.strip()]


def footer(entry: dict) -> str | None:
    use = common.transcript_usage(transcript(entry))
    if not use:
        return None
    return f"-# {entry['name']} · context {common.fmt_k(use['context'])} · {entry['model']}／{entry['effort']}"


def list_text() -> str:
    reg = load()
    active = [s for s in reg.values() if s.get("state") == ACTIVE]
    ended = sorted((s for s in reg.values() if s.get("state") != ACTIVE), key=lambda s: -float(s.get("ended_at") or 0))
    alive_now = {s["name"]: _alive(tmux_name(s["name"])) for s in active}
    # 上限算的是 tmux 真的在跑的（_precheck）；閒置被先關掉的不佔名額，下一則訊息會接回
    out = [f"🗂️ session：登記 {len(active)} 個，tmux 在跑 {sum(alive_now.values())} 個（同時上限 {MAX_ACTIVE}）· Alex 在 Alex 頻道"]
    for s in sorted(active, key=lambda s: s.get("started_at", 0)):
        alive = alive_now[s["name"]]
        state = ("跑" if session_ctl.busy(tmux_name(s["name"])) else "停") if alive else "沒開（下一則訊息會接回）"
        use = common.transcript_usage(transcript(s))
        ctx = f" · context {common.fmt_k(use['context'])}" if use else ""
        folder = f" · `{s['cwd']}`" if s.get("cwd") else ""
        pin = "[一直開著] " if s.get("keep") else ""
        path = transcript(s)
        goal = claude_state.goal_text(claude_state.goal(path), limit=50)
        goal = f" · {goal.replace('`', chr(39))}" if goal else ""
        cache = claude_state.cache_state(claude_state.snapshot(s.get("session_id")), time.time())
        cache = f" · {cache[1]}" if cache else ""
        out.append(f"• {pin}`{s['name']}` <#{s['channel_id']}>（{s['model']}／{s['effort']}）{state}{ctx}{goal}{cache}{folder}")
    if any(s.get("keep") for s in active):
        out.append("[一直開著]＝不會閒置回收、不在了會自己開回來；`/session keep <名字> on:False` 取消")
    if ended:
        more = f"…還有 {len(ended) - 10} 個" if len(ended) > 10 else ""
        out.append("結束的（最近結束的在前，同名 /session new 可接回）：" + "、".join(f"`{s['name']}`" for s in ended[:10]) + more)
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 每天的「還開著」清單（supervisor 發、hubd 接按鈕）
# ---------------------------------------------------------------------------

DIGEST_BUTTON_RE = re.compile(r"hub:sess:(keep|end):([a-z0-9][a-z0-9-]{0,19}):(\d{1,12})")
DIGEST_MAX = 10             # 一則最多 4 列按鈕（一直開著兩列、結束兩列，一列 5 顆）；更多的請他用 /session


def _ago(seconds: float | None) -> str:
    if seconds is None:                 # 還沒有對話紀錄（以前寫成「20777 天沒講話」：從 1970 年算）
        return "還沒講過話"
    hours = seconds / 3600
    if hours < 1:
        return "剛剛還在講"
    if hours < 48:
        return f"{hours:.0f} 小時沒講話"
    return f"{hours / 24:.0f} 天沒講話"


def digest(rows: list[tuple[dict, float, bool]], mention: str = "") -> tuple[str, list] | None:
    """純函式（有測試）。rows＝(entry, 對話安靜了幾秒（還沒講過話＝None）, tmux 在不在)，只放開著的。
    列出沒設 keep 的（還沒講過話的、安靜最久的在前）；全部都 keep 或沒有開著的 → None（不發）。"""
    loose = sorted((r for r in rows if not r[0].get("keep")),
                   key=lambda r: -(float("inf") if r[1] is None else r[1]))
    if not loose:
        return None
    kept = [r[0]["name"] for r in rows if r[0].get("keep")]
    shown = loose[:DIGEST_MAX]
    head = f"{mention} " if mention else ""
    out = [f"{head}**還開著的 session**（{len(loose)} 個沒設成一直開著）：要留著的按「一直開著」，用完的按「結束」"]
    for entry, quiet, alive in shown:
        where = "" if alive else " · 已先關掉 tmux（下一則訊息會接回）"
        out.append(f"• `{entry['name']}` <#{entry['channel_id']}> {_ago(quiet)}{where}")
    if len(loose) > len(shown):
        out.append(f"…還有 {len(loose) - len(shown)} 個：`/session list` 看、`/session keep`／`/session end` 處理")
    if kept:
        out.append("已設成一直開著：" + "、".join(f"`{n}`" for n in kept))
    out.append("-# 結束＝對話留著，同名 `/session new` 可接回。沒按也沒關係：閒 6 小時會先關 tmux，下一則訊息接回")
    picks = [(r[0]["name"], generation(r[0])) for r in shown]
    return "\n".join(out), digest_buttons(picks, picks)


def generation(entry: dict) -> int:
    """session 這次是哪一回開的（create 的 started_at）：舊清單的按鈕不能動到之後同名重開的 session。"""
    return int(entry.get("started_at") or 0)


def digest_buttons(keep: list[tuple[str, int]], end: list[tuple[str, int]]) -> list:
    def rows(picks: list[tuple[str, int]], action: str, style: int, icon: str) -> list:
        return [{"type": 1, "components": [
            {"type": 2, "style": style, "custom_id": f"hub:sess:{action}:{n}:{g}", "label": f"{icon} {n}"}
            for n, g in picks[i:i + 5]]} for i in range(0, len(picks), 5)]
    return rows(keep, "keep", 1, "一直開著") + rows(end, "end", 4, "結束")


def parse_digest_button(custom_id: str) -> tuple[str, str, int] | None:
    m = DIGEST_BUTTON_RE.fullmatch(custom_id or "")
    return (m.group(1), m.group(2), int(m.group(3))) if m else None


def digest_after(custom_ids: list[str], name: str) -> list:
    """按過一個名字之後剩下的按鈕：那個名字的兩顆都拿掉（按了一直開著就不必再問要不要結束，反之亦然）。"""
    left = [p for p in map(parse_digest_button, custom_ids) if p and p[1] != name]
    return digest_buttons([(n, g) for a, n, g in left if a == "keep"], [(n, g) for a, n, g in left if a == "end"])


# 清單發出去之後，在別處處理掉的（討論串裡 /session end、/session keep、刪掉討論串）也要劃掉，
# 不然清單上還寫著、按鈕還在（2026-11-20：某個 session 結束了，10 點那份清單還列著）。

DIGEST_REF_NAME = "session_digest.json"


def digest_ref_path() -> Path:
    return common.STATE_DIR / DIGEST_REF_NAME


def remember_digest(channel_id, message_id) -> None:
    """supervisor 發完清單記下是哪一則（只記最新一份：舊的按鈕本來就會因為世代不符而不動）。"""
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = digest_ref_path().with_suffix(".tmp")
    tmp.write_text(json.dumps({"channel_id": str(channel_id), "message_id": str(message_id)}), encoding="utf-8")
    tmp.replace(digest_ref_path())


def struck(content: str, custom_ids: list[str], name: str, note: str) -> tuple[str, list] | None:
    """純函式：清單上還有這個名字的按鈕 → (改好的內文, 剩下的按鈕)；沒有（已經按過、不在清單上）→ None。"""
    if not any(p and p[1] == name for p in map(parse_digest_button, custom_ids)):
        return None
    return f"{content}\n→ {note}", digest_after(custom_ids, name)


def strike_digest(name: str, note: str) -> bool:
    """最新那份清單上還列著這個名字就劃掉。失敗不要緊（只是清單沒更新），不丟例外。"""
    try:
        ref = common.load_json(digest_ref_path(), None)
        if not isinstance(ref, dict) or not ref.get("message_id"):
            return False
        msg = common.discord_api("GET", f"/channels/{ref['channel_id']}/messages/{ref['message_id']}")
        if not msg:
            return False
        ids = [c.get("custom_id") or "" for row in msg.get("components") or [] for c in row.get("components") or []]
        done = struck(msg.get("content") or "", ids, name, note)
        return bool(done) and common.discord_edit(ref["channel_id"], ref["message_id"], text=done[0],
                                                  components=done[1])
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# launch（在 tmux 裡）
# ---------------------------------------------------------------------------

def mcp_config(name: str) -> dict:
    servers = {
        "alex_tools": {
            "command": str(common.HUB_DIR / ".venv" / "bin" / "python"),
            "args": [str(common.HUB_DIR / "hub" / "event_channel.py")],
            "env": {"ALEX_HUB_ROLE": "session", "ALEX_SESSION": name, "PYTHONUTF8": "1"},
        },
    }
    root = workers._connect_root()
    if root:
        servers["connect"] = {"command": "node", "args": [f"{root}/mcp/connect-mcp.mjs"],
                              "env": {"CLAUDE_PLUGIN_ROOT": root}}
    return {"mcpServers": servers}


def launch_args(entry: dict, cfg: Path, resume: bool) -> list[str]:
    """純函式（有測試）。沒有 prompt，所以 --add-dir 放最後也不會吞掉東西。"""
    args = ["claude", "--dangerously-skip-permissions",
            "--model", entry["model"], "--effort", entry["effort"],
            "--resume" if resume else "--session-id", entry["session_id"],
            "-n", tmux_name(entry["name"]),
            "--strict-mcp-config", "--mcp-config", str(cfg)]
    if entry.get("cwd"):
        # 不在 sessions/ 底下：那裡的設定和說明要明講才會帶上。別的專案不需要受保護 clone 的 --add-dir
        return args + ["--settings", str(SESSIONS_DIR / ".claude" / "settings.json"),
                       "--append-system-prompt-file", str(SESSIONS_DIR / "CLAUDE.md")]
    from hub import projects
    for path in projects.protected_paths():            # 一般 session 從這些 clone 開 worktree
        args += ["--add-dir", str(path)]
    return args


def launch(name: str) -> None:
    entry = load().get(name)
    if not entry:
        raise SystemExit(f"沒有 {name}")
    cfg = common.STATE_DIR / "sessions" / f"{name}-mcp.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(mcp_config(name), ensure_ascii=False), encoding="utf-8")
    from hub import setup
    try:                               # guard hook 的路徑不對就等於沒有 guard：產生不了就不開（hub/setup.py）
        setup.ensure_settings(("sessions",))
    except setup.SetupError as exc:
        raise SystemExit(f"不開 {name}：{exc}") from exc
    os.chdir(workdir(entry))
    os.execvp("claude", launch_args(entry, cfg, resume=transcript(entry).exists()))


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "launch":
        launch(sys.argv[2])
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "list":
        print(list_text())
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
