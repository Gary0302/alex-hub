#!/usr/bin/env python3
"""交接：把一段 Claude Code 對話（連同手上的程式碼）在 MacBook 和 Mac mini 之間搬。

MacBook（這支檔案複製到 ~/.local/bin/alex-handoff；只用標準函式庫）：

    alex-handoff push [--name N] [--note 字] [--model M] [--effort E] [--no-code] [--dry-run]
        在 Claude Code 裡打 /handoff 就是跑這個（CLAUDE_CODE_SESSION_ID 認得出是哪個 session）
    alex-pull <名字|alex> [--force] [--print-only]
        收回 MacBook，在這個終端機接著跑 claude --resume。
        alex＝複製一份 Alex 的對話出來（--fork-session），Alex 繼續在 mini 上跑
    alex-handoff list
    alex-handoff self-update        從 mini 更新這支指令和 /handoff

mini（上面那些透過 ssh 叫，不用自己跑）：

    hub/handoff.py check <名字> <session id> | accept <名字> | release <名字> [--force] | list

帶什麼：對話紀錄（含 subagent、存到檔案的工具輸出）、程式碼快照、記憶索引的唯讀快照。
程式碼走 git bundle，不經過 GitHub，也不會動到來源的 index 或工作目錄。到了目的地一律開新的 worktree
（~/.cache/alex-hub/worktrees/），未提交的改動放在 staged，不覆蓋那邊的任何東西。

不帶什麼：密鑰檔（SECRET_RE，只回報檔名）、被 .gitignore 的檔案、超過 MAX_FILE 的檔案；
別的 session 也開在同一個主 checkout 時，這段對話沒動過的髒檔案（可能是別人的）。
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
CODE = HOME / "code"
HOST = os.environ.get("ALEX_HOST", "mini")
REMOTE_HUB = os.environ.get("ALEX_HUB_REMOTE", "code/alex-hub")   # 跑 hub 那台上的位置（相對家目錄）
CACHE = HOME / ".cache" / "alex-hub"
INBOX = CACHE / "handoff"
WORKTREES = CACHE / "worktrees"
PROJECTS = HOME / ".claude" / "projects"
# 連線無聲斷掉時（Tailscale、Wi-Fi 換網路、筆電睡著）ssh 預設會永遠等下去：2026-11-05 空等過 14 分鐘
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4")
MAX_FILE = 20_000_000
MAX_FOLDER = 300_000_000
MAX_WORKTREES = 5
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
CD_RE = re.compile(r"""(?:^|[;&|\s(])cd\s+(['"]?)(/[^'"\s;&|)]+)\1""")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
SECRET_RE = re.compile(
    r"(^|/)(\.env(rc|\.[^/]*)?|\.npmrc|\.netrc|\.pypirc|\.git-credentials|\.htpasswd|\.dockerconfigjson"
    r"|id_(rsa|ed25519)[^/]*|credentials[^/]*|auth\.json|token[^/]*\.(txt|json)"
    r"|service[-_]?account[^/]*\.json|[^/]*adminsdk[^/]*\.json|[^/]*secret[^/]*)$"
    r"|\.(pem|key|p12|p8|pfx|jks|keystore|tfvars|mobileprovision)$", re.I)
SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".next", ".vercel", "dist", "build",
             "DerivedData", ".pytest_cache", ".ruff_cache", ".git"}

# 接手的 session 要知道哪些工具到了這裡就沒了。兩台裝的東西每個人不一樣：要寫清楚就設環境變數
# ALEX_HANDOFF_HOST_LACKS（常駐機缺的）／ALEX_HANDOFF_LAPTOP_LACKS（筆電缺的），沒設就用一般的提醒
MINI_LACKS = os.environ.get("ALEX_HANDOFF_HOST_LACKS") or (
    "筆電上的帳號連接器、MCP、CLI、skill 不一定在這台（例如 IDE 工具、筆電才登入的服務）。用之前先確認有沒有")
MAC_LACKS = os.environ.get("ALEX_HANDOFF_LAPTOP_LACKS") or (
    "propose_user_reply（審稿卡）、Discord 討論串；常駐機上專案的唯讀查詢工具在這裡可能沒有")


class HandoffError(RuntimeError):
    pass


def _clean(text: str) -> str:
    """錯誤訊息裡的 URL 可能帶帳密。"""
    return re.sub(r"://[^@/\s]+@", "://", text)


def _run(cmd, *, cwd=None, env=None, stdin: bytes | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], cwd=cwd, env={**os.environ, **env} if env else None,
                          input=stdin, capture_output=True, timeout=timeout)


def run(cmd, **kw) -> str:
    proc = _run(cmd, **kw)
    if proc.returncode != 0:
        err = _clean(proc.stderr.decode("utf-8", "replace").strip())[-400:]
        raise HandoffError(f"{' '.join(str(c) for c in cmd[:5])} 失敗：{err}")
    return proc.stdout.decode("utf-8", "replace").strip()


def git(repo, *args, **kw) -> str:
    return run(["git", "-C", repo, *args], **kw)


def git_try(repo, *args, **kw) -> str:
    """失敗回空字串（查詢用）。"""
    proc = _run(["git", "-C", repo, *args], **kw)
    return proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else ""


def git_ok(repo, *args, **kw) -> bool:
    return _run(["git", "-C", repo, *args], **kw).returncode == 0


def slug(cwd) -> str:
    """Claude Code 存對話紀錄的資料夾名（跟 hub/common.transcript_dir 同一條規則）。"""
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def normalize_url(url: str) -> str:
    """git@github.com:a/b.git、https://x@github.com/a/b → github.com/a/b（用來比對兩台是不是同一個 repo）。"""
    url = url.strip()
    if url.startswith("/"):
        return url
    match = re.match(r"^(?:[\w+-]+://)?(?:[^@/]+@)?([^/:]+)[:/](.+?)(?:\.git)?/?$", url)
    return f"{match.group(1).lower()}/{match.group(2)}" if match else ""


def restore_url(url: str) -> str:
    return url if url.startswith("/") else f"https://{url}.git"


def repo_root(path) -> Path | None:
    out = git_try(path, "rev-parse", "--show-toplevel") if Path(path).is_dir() else ""
    return Path(out).resolve() if out else None


def worktree_list(repo) -> list[Path]:
    """第一個是主 checkout。"""
    out = git_try(repo, "worktree", "list", "--porcelain")
    trees = [Path(line[9:]).resolve() for line in out.splitlines() if line.startswith("worktree ")]
    return [tree for tree in trees if tree.is_dir()]        # 資料夾刪了但還登記著的（/tmp 重開機就會這樣）


def rel_to_code(path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(CODE.resolve()))
    except ValueError:
        return ""


def find_repo(url: str, rel: str) -> Path | None:
    """這台上是同一個 repo 的 clone：有 origin 比 origin，沒有就比 ~/code 底下的相對路徑。"""
    if not url:
        target = CODE / rel if rel else None
        return target.resolve() if target and (target / ".git").is_dir() else None
    if not CODE.is_dir():
        return None
    for child in sorted(CODE.iterdir()):
        if child.name.startswith(".") or not child.is_dir():
            continue
        candidates = [child] if (child / ".git").is_dir() else [
            sub for sub in sorted(child.iterdir()) if sub.is_dir() and (sub / ".git").is_dir()]
        for repo in candidates:
            if normalize_url(git_try(repo, "remote", "get-url", "origin")) == url:
                return repo.resolve()
    return None


# ---------------------------------------------------------------------------
# 對話紀錄
# ---------------------------------------------------------------------------

def _blocks(row: dict) -> list:
    content = (row.get("message") or {}).get("content")
    return content if isinstance(content, list) else []


def trim_dangling(raw: bytes) -> bytes:
    """純函式（有測試）。按交接的當下，這一輪還沒寫完：最後一個工具呼叫沒有結果。把它切掉，接手的那邊才接得順。
    只看最後一則真人訊息之後——更早的中斷是 Claude Code 自己容忍的，切那裡會丟掉後面整段對話。"""
    lines = raw.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        lines.pop()
    rows: list[dict | None] = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append(None)
    start = 0
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if not row or row.get("type") != "user" or row.get("isSidechain") or row.get("isMeta"):
            continue
        content = (row.get("message") or {}).get("content")
        if isinstance(content, str) or any(isinstance(b, dict) and b.get("type") == "text" for b in _blocks(row)):
            start = i
            break
    end = len(rows)
    while True:
        results = {b.get("tool_use_id") for row in rows[start:end] if row for b in _blocks(row)
                   if isinstance(b, dict) and b.get("type") == "tool_result"}
        cut = next((i for i in range(start, end) if rows[i] and rows[i].get("type") == "assistant"
                    and not rows[i].get("isSidechain")
                    and any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") not in results
                            for b in _blocks(rows[i]))), None)
        if cut is None:
            return b"".join(lines[:end])
        end = cut


def activity(raw: bytes) -> dict:
    """純函式（有測試）。這段對話真的動過什麼：只看工具呼叫的輸入。工具的輸出、記憶檔、git worktree list
    都會提到別人的路徑（2026-11-05 dry-run 就把別的 session 的 worktree 當成主要工作目錄）。
    text＝寫過的檔案路徑和 Bash 指令（判斷某個髒檔案是不是它動的）；paths＝依時間排序、寫過的檔案和 cd 進去的
    資料夾（判斷它在哪個 worktree 做事：Bash 裡只是 diff 一下別人的路徑不算）。"""
    texts: list[str] = []
    paths: list[str] = []
    for line in raw.splitlines():
        if b'"tool_use"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("type") != "assistant":
            continue
        for block in _blocks(row):
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            given = block.get("input") or {}
            if block.get("name") in WRITE_TOOLS:
                path = given.get("file_path") or given.get("notebook_path")
                if path:
                    texts.append(str(path))
                    paths.append(str(path))
            elif block.get("name") == "Bash":
                command = str(given.get("command") or "")
                texts.append(command)
                paths += [match.group(2) for match in CD_RE.finditer(command)]
    return {"text": "\n".join(texts), "paths": paths}


def place_transcript(staging: Path, session_id: str, cwd) -> tuple[Path, Path | None]:
    """放到 --resume 找得到的地方。那裡已經有不一樣的版本就先改名留著，不蓋掉。回傳 (新的, 留著的舊版)。"""
    folder = PROJECTS / slug(cwd)
    folder.mkdir(parents=True, exist_ok=True)
    src, dst = staging / "transcript.jsonl", folder / f"{session_id}.jsonl"
    backup = None
    if dst.exists() and not filecmp.cmp(src, dst, shallow=False):
        backup = folder / f"{session_id}.jsonl.before-handoff-{int(time.time())}"
        dst.rename(backup)
    shutil.copyfile(src, dst)
    dst.chmod(0o600)
    extra = staging / "session-files"
    if extra.is_dir():
        shutil.copytree(extra, folder / session_id, dirs_exist_ok=True)
    return dst, backup


# ---------------------------------------------------------------------------
# 程式碼：打包
# ---------------------------------------------------------------------------

def dirty_paths(repo) -> list[str]:
    """--no-optional-locks：不重寫真的 index（別的 session 可能正在用）。-z 的輸出不能 strip：檔名可以用空白開頭。"""
    proc = _run(["git", "--no-optional-locks", "-C", repo, "status", "--porcelain=v1", "-z", "--no-renames",
                 "--untracked-files=all"])
    return sorted({entry[3:] for entry in proc.stdout.decode("utf-8", "replace").split("\0") if len(entry) > 3})


def snapshot(repo, *, mentioned: str | None = None) -> dict:
    """工作目錄的快照做成一個不掛在任何分支上的 commit（用暫時的 index，不動真的 index 和工作目錄）。
    mentioned＝acted_on 的結果：主 checkout 還有別的 session 開著時，只拿這段對話動過的髒檔案。"""
    repo = Path(repo).resolve()
    head = git_try(repo, "rev-parse", "-q", "--verify", "HEAD") or None
    kept, skipped, left = [], [], []
    for rel in dirty_paths(repo):
        path = repo / rel
        # 結尾是 / 的是裡面又包一個 repo：git add 會失敗，或只留下指標、內容帶不過去
        if rel.endswith("/") or SECRET_RE.search(rel) or (path.is_file() and path.stat().st_size > MAX_FILE):
            skipped.append(rel)
        elif mentioned is not None and rel not in mentioned:
            left.append(rel)
        else:
            kept.append(rel)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": f"{tmp}/index", "GIT_LITERAL_PATHSPECS": "1"}
        if head:
            git(repo, "read-tree", head, env=env)
        if kept:
            git(repo, "add", "--pathspec-from-file=-", "--pathspec-file-nul", env=env,
                stdin="\0".join(kept).encode())
        tree = git(repo, "write-tree", env=env)
    if head and tree == git(repo, "rev-parse", f"{head}^{{tree}}"):
        sha = head
    else:
        sha = git(repo, "-c", "user.name=handoff", "-c", "user.email=handoff@local", "commit-tree", tree,
                  *(["-p", head] if head else []), "-m", "handoff snapshot")
    return {"src": str(repo), "branch": git_try(repo, "symbolic-ref", "-q", "--short", "HEAD"), "head": head,
            "sha": sha, "dirty": sha != head, "kept": kept, "skipped": skipped, "left": left}


def _default_remote_ref(repo) -> str | None:
    for ref in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master"):
        if git_ok(repo, "rev-parse", "-q", "--verify", ref):
            return ref
    return None


def write_bundle(repo, item: dict, out: Path) -> None:
    """只打包對方從 GitHub 拿不到的部分。快照就在 origin 的預設分支上的話不用打包。"""
    base = _default_remote_ref(repo)
    item["bundle"], item["ref"] = None, None
    if base and git(repo, "rev-list", "--count", item["sha"], "--not", base) == "0":
        return
    ref = f"refs/handoff/{out.stem}-{os.getpid()}-{time.time_ns()}"     # 同時兩個交接共用 refs/，不能撞名
    git(repo, "update-ref", ref, item["sha"])
    try:
        git(repo, "bundle", "create", out, ref, *(["--not", base] if base else []))
    finally:
        git_try(repo, "update-ref", "-d", ref)
    item["bundle"], item["ref"] = out.name, ref


def _rank(trees: list[Path], paths: list[str]) -> dict[Path, int]:
    """每個 tree 最後一次被動到的位置。路徑算在最深的 tree 上（worktree 可能開在主 checkout 裡面）；
    realpath 讓 /tmp 和 /private/tmp、symlink 都算同一個；比對含 / 所以 /tmp/wt 不會吃到 /tmp/wt2。"""
    deepest_first = sorted(trees, key=lambda tree: len(str(tree)), reverse=True)
    rank: dict[Path, int] = {}
    for i, raw in enumerate(paths):
        path = os.path.realpath(raw)
        for tree in deepest_first:
            if path == str(tree) or path.startswith(f"{tree}/"):
                rank[tree] = i
                break
    return rank


def _repo_of(path: str) -> Path | None:
    current = Path(path)
    while not current.is_dir():
        if current.parent == current:
            return None
        current = current.parent
    return repo_root(current)


def copy_folder(src: Path, out: Path) -> dict:
    """不是 git repo 的資料夾：整包複製，略過密鑰、相依套件、太大的檔案。"""
    total, skipped = 0, []
    for root, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(root) / name
            rel = str(path.relative_to(src))
            if path.is_symlink():
                continue
            size = path.stat().st_size
            if SECRET_RE.search(rel) or size > MAX_FILE:
                skipped.append(rel)
                continue
            total += size
            if total > MAX_FOLDER:
                raise HandoffError(f"{src} 超過 {MAX_FOLDER // 1_000_000} MB，不整包搬。用 --no-code 只帶對話")
            target = out / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    return {"rel": rel_to_code(src), "src": str(src), "skipped": skipped}


def gather_code(cwd: Path | None, raw: bytes, out: Path, *, roots: list[Path] | None = None,
                shared_main: bool = False, exclude: set[Path] | None = None) -> dict:
    """決定要帶哪些程式碼：cwd 的 repo，加上這段對話寫過檔案或 cd 進去過的 repo 和 worktree（常常真正在做事的是 /tmp 那個，
    也可能 cwd 根本不是 repo，例如放好幾個 repo 的工作區）。最近動過而且有改動的當工作目錄。
    roots＝mini 上開在 sessions/ 的 session：cwd 是 alex-hub 自己，要看的是 projects.json 那些 repo。"""
    act = activity(raw)
    paths = act["paths"][-500:]
    here = repo_root(cwd) if cwd else None
    found = ([here] if here else []) + list(roots or [])
    for parent in dict.fromkeys(str(Path(p).parent) for p in paths):
        repo = _repo_of(parent)
        if repo:
            found.append(repo)
    items: list[dict] = []
    seen: set[Path] = set(exclude or ())
    best, primary, fallback = -2, None, None
    for root in found:
        trees = worktree_list(root)
        if not trees or trees[0] in seen:
            continue
        seen.add(trees[0])
        main, linked = trees[0], trees[1:]
        rank = _rank(trees, paths)
        url = normalize_url(git_try(main, "remote", "get-url", "origin"))
        rel = rel_to_code(main)
        chosen = sorted((t for t in linked if t in rank or t == here), key=lambda t: rank.get(t, -1), reverse=True)
        for tree in [*chosen[:MAX_WORKTREES], main]:
            # 主 checkout：這段對話不是開在那裡，或還有別的 session 開在那裡，就只拿它動過的檔案
            item = snapshot(tree, mentioned=act["text"] if tree == main and (shared_main or here != main) else None)
            item.update(url=url, rel=rel)
            bundle = out / f"repo-{len(items)}.bundle"
            write_bundle(tree, item, bundle)
            changed = item["dirty"] or bool(item["bundle"])
            if not changed and tree != here:
                continue
            score = max(rank.get(tree, -1), 0 if tree == here else -1)
            if changed and score > best:
                best, primary = score, len(items)
            if tree == here:
                fallback = len(items)
            items.append(item)
    if primary is None:
        primary = fallback if fallback is not None else (0 if items else None)
    result: dict = {"repos": items, "primary": primary, "folder": None}
    if not items and cwd and not here:
        resolved = Path(cwd).resolve()
        has_repos = resolved.is_dir() and any((c / ".git").exists() for c in resolved.iterdir() if c.is_dir())
        if rel_to_code(resolved) not in ("", ".") and not has_repos:
            result["folder"] = copy_folder(resolved, out / "folder")
    return result


# ---------------------------------------------------------------------------
# 程式碼：放下來
# ---------------------------------------------------------------------------

def _free_dir(name: str) -> Path:
    """絕不重用既有的 worktree：裡面可能有還沒搬走的東西。"""
    WORKTREES.mkdir(parents=True, exist_ok=True)
    path, n = WORKTREES / name, 2
    while path.exists():
        path, n = WORKTREES / f"{name}-{n}", n + 1
    return path.resolve()


def _settle_branch(tree, item: dict, name: str, fresh: bool) -> str:
    """回傳這邊實際在哪個分支（''＝detached）。已有同名分支但內容不同就開 handoff/<名字>，不去動它。"""
    branch = item["branch"]
    if fresh:
        branch = branch or f"handoff/{name}"                # 來源是 detached：本機 commit 不能叫成 main
        git(tree, "switch", "-c", branch)
        return branch
    if not branch or branch in ("main", "master"):
        return ""
    existing = git_try(tree, "rev-parse", "-q", "--verify", f"refs/heads/{branch}")
    if not existing:
        git(tree, "switch", "-c", branch)
        return branch
    if existing == item["head"] and git_ok(tree, "switch", branch):
        return branch
    other = f"handoff/{name}"
    return other if git_ok(tree, "switch", "-c", other) else ""


def install_repo(item: dict, staging: Path, name: str, protected: set[Path]) -> dict:
    repo = find_repo(item["url"], item["rel"])
    fresh = repo is None
    if fresh:
        free_here = bool(item["rel"]) and not (CODE / item["rel"]).exists()
        repo = (CODE / item["rel"]) if free_here else _free_dir(name)
        repo.mkdir(parents=True, exist_ok=True)
        repo = repo.resolve()
        git(repo, "init")
        if item["url"]:
            git(repo, "remote", "add", "origin", restore_url(item["url"]))
    try:
        return _install_into(repo, fresh, item, staging, name, protected)
    except Exception:
        if fresh:
            shutil.rmtree(repo, ignore_errors=True)         # 這次才建的：留著，下次會被當成現成的 clone
        raise


def _install_into(repo: Path, fresh: bool, item: dict, staging: Path, name: str, protected: set[Path]) -> dict:
    if item["url"]:
        git_ok(repo, "fetch", "origin", timeout=120)        # bundle 的前提 commit 要先有；連不上就看下面驗得過不過
    if item.get("bundle"):
        git(repo, "fetch", staging / item["bundle"], f"+{item['ref']}:{item['ref']}")
    if not git_ok(repo, "cat-file", "-e", f"{item['sha']}^{{commit}}"):
        raise HandoffError(f"{repo} 拿不到 {item['sha'][:10]}（origin 連不上？）")
    info = {"src": item["src"], "src_branch": item["branch"], "head": item["head"], "kept": item["kept"],
            "skipped": item["skipped"], "left": item["left"]}
    # 只有一模一樣才直接用：HEAD 就是快照、工作目錄是乾淨的。不然 session 看到的不是它以為的程式碼，還可能踩到別人的改動
    identical = not fresh and git_try(repo, "rev-parse", "-q", "--verify", "HEAD") == item["sha"] and not dirty_paths(repo)
    if identical and not item["dirty"] and repo not in protected:
        if item.get("ref"):
            git_try(repo, "update-ref", "-d", item["ref"])
        return {**info, "dest": str(repo), "branch": git_try(repo, "symbolic-ref", "-q", "--short", "HEAD"),
                "reused": True}
    if fresh:
        git(repo, "checkout", "--detach", item["sha"])
        tree = repo
    else:
        tree = _free_dir(name)
        git(repo, "worktree", "add", "--detach", tree, item["sha"])
    if item["head"] and item["dirty"]:
        git(tree, "reset", "--soft", item["head"])          # 未提交的改動留在 staged，跟來源一樣還沒 commit
    branch = _settle_branch(tree, item, name, fresh)
    if item.get("ref"):
        git_try(repo, "update-ref", "-d", item["ref"])
    return {**info, "dest": str(tree), "branch": branch, "reused": False}


def merge_folder(src: Path, dst: Path) -> list[str]:
    """沒有 git 可以對帳的資料夾：不刪東西；內容不同的舊檔改名成 .before-handoff 留著。"""
    backups = []
    for path in sorted(src.rglob("*")):
        target = dst / path.relative_to(src)
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not filecmp.cmp(path, target, shallow=False):
            backup, n = target.with_name(f"{target.name}.before-handoff"), 2
            while backup.exists():
                backup, n = target.with_name(f"{target.name}.before-handoff-{n}"), n + 1
            target.rename(backup)
            backups.append(str(backup))
        if not target.exists():
            shutil.copy2(path, target)
    dst.mkdir(parents=True, exist_ok=True)
    return backups


def install_all(manifest: dict, staging: Path, name: str, protected: set[Path]) -> dict:
    repos = [install_repo(item, staging, name, protected) for item in manifest.get("repos") or []]
    cwd = repos[manifest["primary"]]["dest"] if repos and manifest.get("primary") is not None else None
    folder = manifest.get("folder")
    backups: list[str] = []
    if folder:
        dest = (CODE / folder["rel"]).resolve()
        backups = merge_folder(staging / "folder", dest)
        cwd = str(dest)
    return {"cwd": cwd, "repos": repos, "folder": folder, "backups": backups}


def kickoff(manifest: dict, result: dict, *, to_mini: bool, memory: Path | None = None) -> str:
    """貼給接手那邊的第一則訊息。對話全文已經在了，這裡只講「環境變了什麼」。"""
    there, here = ("MacBook", "Mac mini") if to_mini else ("Mac mini", "MacBook")
    lines = [f"【交接】這段對話剛從 {there} 搬到 {here}。先讀完這段再動手。", "",
             f"- 原本的工作目錄：{manifest.get('src_cwd') or '（無）'}；現在：{result.get('cwd') or Path.cwd()}"]
    for repo in result.get("repos") or []:
        branch = repo["branch"] or "detached（commit 前先開分支）"
        lines.append(f"- 程式碼：{repo['src']} → {repo['dest']}｜分支 {branch}｜基於 {(repo['head'] or '無')[:10]}"
                     f"｜未提交 {len(repo['kept'])} 個檔案")
        if repo["kept"]:
            lines.append("  未提交的改動都放在 staged，這是交接的做法，不代表有人要 commit；不用問 owner，也不用取消暫存")
        if repo["branch"] and repo.get("src_branch") and repo["branch"] != repo["src_branch"]:
            lines.append(f"  原本的分支是 {repo['src_branch']}：這台的同名分支另有用途（或已經 checkout 在別處），"
                         f"所以開了 {repo['branch']}，沒有動它。要推之前再決定分支名")
        if repo["kept"] and not repo["reused"]:
            lines.append("  ⚠️ 未提交的改動是整包帶來的：commit 前確認都是這段對話做的，不是別的 session 留下的")
        if repo["skipped"]:
            lines.append(f"  沒帶過來（密鑰或太大）：{'、'.join(repo['skipped'][:10])}")
        if repo["left"]:
            lines.append(f"  留在原地（這段對話沒動過，可能是別的 session 的）：{'、'.join(repo['left'][:10])}")
    folder = result.get("folder")
    if folder:
        lines.append(f"- 資料夾：{folder['src']} → {result['cwd']}（不是 git repo；不同的舊檔改名成 .before-handoff）")
        if folder["skipped"]:
            lines.append(f"  沒帶過來（密鑰或太大）：{'、'.join(folder['skipped'][:10])}")
    if memory:
        lines.append(f"- 記憶索引：{memory}/MEMORY.md（唯讀快照，動手前讀；在這裡改不會帶回去）")
    if to_mini:
        lines += [f"- 這台沒有：{MINI_LACKS}。需要就告訴 owner，不要假裝做過",
                  "- owner 現在透過 Discord 討論串跟你講話：你寫的文字會自動貼回去，訊息要短，不要貼出密鑰或個資",
                  "- 前面對話裡 owner 給過的核可（merge、部署、發訊息、寫 DB）到這裡不算數。這台的 deny 規則和 hook 不要繞，要做就重新問他"]
    else:
        lines += [f"- 這台沒有：{MAC_LACKS}",
                  "- owner 現在就在終端機前，Discord 討論串已經不再連著你。你在 mini 上開的 tmux、背景工作都不會跟過來"]
        if manifest.get("forked"):
            lines.append("- 這是 Alex 對話的一份複本，你不是 Alex：真的 Alex 還在 mini 上跑。不要以為 watcher、worker 是你在顧")
    lines.append("- 對話裡如果有 /handoff 叫你停下來，那是給上一台的，到這裡不適用")
    if manifest.get("note"):
        lines += ["", f"owner 的交接說明：{manifest['note']}"]
    lines += ["", "先用一兩句話說你接下來要做什麼，然後繼續手上沒做完的工作。沒有未完成的工作就說一句，等 owner。"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# mini 這邊
# ---------------------------------------------------------------------------

def _hub():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from hub import common, named  # 只有 mini 有
    return common, named


def _protected(common) -> set[Path]:
    """這些 clone 有人在用（watcher），不能當工作目錄。"""
    from hub import projects
    paths = {Path(p).resolve() for p in projects.protected_paths()}
    return paths | {common.HUB_DIR.resolve()}


def op_check(name: str, session_id: str) -> dict:
    _, named = _hub()
    named.precheck(name)
    old = named.load().get(name)
    if old and old.get("session_id") != session_id:
        raise HandoffError(f"`{name}` 這個名字已經是另一段對話，換一個（--name）")
    return {"ok": True}


def op_accept(name: str) -> dict:
    common, named = _hub()
    staging = INBOX / name / "in"
    manifest = json.loads((staging / "manifest.json").read_text(encoding="utf-8"))
    session_id = manifest["session_id"]
    op_check(name, session_id)
    result = install_all(manifest, staging, name, _protected(common))
    cwd = result["cwd"]
    _, replaced = place_transcript(staging, session_id, cwd or named.SESSIONS_DIR)
    entry, _, ready = named.open_thread(
        name, cwd=cwd, model=manifest.get("model"), effort=manifest.get("effort"), session_id=session_id,
        trust=True, move=True, starter=f"📦 `{name}` 從 MacBook 交接過來")
    named.set_value(name, "handoff_from", manifest.get("src_cwd") or "")
    if not ready:
        named.end(name)                                      # 收掉才能重跑：不然下一次會說「已經開著」
        raise HandoffError("session 開不起來（已收掉），這邊的對話沒有動。可以再跑一次")
    memory = staging / "memory"
    named.paste(named.tmux_name(name), kickoff(manifest, result, to_mini=True,
                                               memory=memory if memory.is_dir() else None))
    channel = entry["channel_id"]
    common.discord_post(f"📦 接手了。資料夾：`{cwd or named.SESSIONS_DIR}`\n在這裡講話＝跟它講。"
                        f"收回 MacBook：終端機跑 `alex-pull {name}`", channel)
    common.discord_post(f"📦 MacBook 把一段工作交給了 `{name}` → <#{channel}>")
    (staging / "transcript.jsonl").unlink(missing_ok=True)
    for bundle in staging.glob("*.bundle"):
        bundle.unlink()
    return {"ok": True, "name": name, "channel_id": channel, "cwd": str(cwd or named.SESSIONS_DIR),
            "repos": result["repos"], "url": _channel_url(common, channel),
            "replaced": str(replaced) if replaced else ""}


def _channel_url(common, channel: str) -> str:
    here = common.discord_api("GET", f"/channels/{channel}") or {}
    guild = here.get("guild_id")
    return f"https://discord.com/channels/{guild}/{channel}" if guild else ""


def op_release(name: str, force: bool) -> dict:
    common, named = _hub()
    out = INBOX / name / "out"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True, mode=0o700)
    forked = name == "alex"
    if forked:
        path = common.alex_transcript()
        if not path:
            raise HandoffError("找不到 Alex 的對話紀錄")
        session_id, code, entry = path.stem, {"repos": [], "primary": None, "folder": None}, None
    else:
        entry = named.load().get(name)
        if not entry:
            raise HandoffError(f"mini 上沒有 `{name}`（`alex-handoff list` 看清單）")
        tmux = named.tmux_name(name)
        if entry.get("state") == named.ACTIVE and named._alive(tmux) and not force:
            from hub import session_ctl
            if session_ctl.busy(tmux):
                raise HandoffError(f"`{name}` 還在跑。等它做完、Discord 打 /stop，或加 --force")
        path, session_id = named.transcript(entry), entry["session_id"]
        if not path.exists():                                # 先確認再動手：別把沒講過話的 session 關了才報錯
            raise HandoffError(f"`{name}` 還沒有對話紀錄（還沒講過話？）")
        cwd = Path(entry["cwd"]) if entry.get("cwd") else None
        from hub import projects
        roots = None if cwd else projects.protected_paths()
        code = gather_code(cwd, path.read_bytes(), out, roots=roots, exclude={common.HUB_DIR.resolve()})
        if entry.get("state") == named.ACTIVE:
            named.end(name)                                  # 先停，對話紀錄才不會再長
            named.strike_digest(name, f"`{name}` 交回 MacBook 了")
    (out / "transcript.jsonl").write_bytes(trim_dangling(path.read_bytes()))
    extra = path.with_suffix("")
    if extra.is_dir():
        shutil.copytree(extra, out / "session-files")
    src_cwd = str(entry.get("cwd") or named.SESSIONS_DIR) if entry else str(common.SESSION_DIR)
    manifest = {"version": 1, "session_id": session_id, "name": name, "src_cwd": src_cwd, "forked": forked,
                "origin_cwd": (entry or {}).get("handoff_from") or "", **code}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if entry:
        common.discord_post(f"⬅️ `{name}` 交回 MacBook 了，這個討論串先不用了。", entry["channel_id"])
        try:
            from hub import threads
            threads.hide_ended(name)
        except Exception:  # noqa: BLE001 — 只是收討論串，不能讓交回失敗；supervisor 一小時內會補收
            pass
    return {"ok": True, "session_id": session_id, "forked": forked}


def op_list() -> dict:
    common, named = _hub()
    from hub import session_ctl
    rows = []
    for entry in named.load().values():
        tmux = named.tmux_name(entry["name"])
        alive = entry.get("state") == named.ACTIVE and named._alive(tmux)
        rows.append({"name": entry["name"], "session_id": entry.get("session_id"), "state": entry.get("state"),
                     "cwd": entry.get("cwd") or str(named.SESSIONS_DIR), "alive": alive,
                     "busy": alive and session_ctl.busy(tmux)})
    return {"ok": True, "sessions": rows}


# ---------------------------------------------------------------------------
# MacBook 這邊
# ---------------------------------------------------------------------------

def remote(op: str, *args: str, gui: bool = False) -> dict:
    """叫 mini 上的這支。gui：要動 tmux、git https 的走 bin/gui-run（SSH 裡 keychain 是鎖的）。"""
    inner = f".venv/bin/python hub/handoff.py {op} " + " ".join(shlex.quote(a) for a in args)
    command = f"cd {shlex.quote(REMOTE_HUB)} && " + (f"bin/gui-run --timeout 280 {inner}" if gui else inner)
    out = run(["ssh", *SSH_OPTS, HOST, command], timeout=300)
    rows = [line for line in out.splitlines() if line.startswith("{")]
    if not rows:
        raise HandoffError(f"mini 沒有回傳結果：{out[-300:]}")
    data = json.loads(rows[-1])
    if not data.get("ok"):
        raise HandoffError(data.get("error") or "mini 回報失敗")
    return data


def _rsync(src: str, dst: str) -> None:
    run(["rsync", "-a", "--delete", "-e", " ".join(["ssh", *SSH_OPTS]), src, dst], timeout=600)


def find_transcript(session_id: str) -> Path:
    found = sorted(PROJECTS.glob(f"*/{session_id}.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not found:
        raise HandoffError(f"找不到 session {session_id} 的對話紀錄")
    return found[0]


def live_session(session_id: str) -> dict | None:
    """這段對話是不是還開在這台的某個 claude 裡（~/.claude/sessions/<pid>.json）。"""
    for path in (HOME / ".claude" / "sessions").glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("sessionId") == session_id:
                os.kill(int(data["pid"]), 0)
                return data
        except (OSError, ValueError, KeyError):
            continue
    return None


def others_here(root: Path | None, session_id: str) -> bool:
    """還有別的 session 開在這個 checkout 裡嗎。有的話髒檔案可能是它的；沒有就全是自己的（單人專案不能漏帶）。"""
    if not root:
        return False
    for path in (HOME / ".claude" / "sessions").glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("sessionId") == session_id:
                continue
            os.kill(int(data["pid"]), 0)
            cwd = Path(data["cwd"]).resolve()
        except (OSError, ValueError, KeyError):
            continue
        if cwd == root or root in cwd.parents:
            return True
    return False


def default_name(cwd, session_id: str) -> str:
    base = re.sub(r"[^a-z0-9-]+", "-", Path(cwd).name.lower()).strip("-")
    base = re.sub(r"^(s-)+", "", base)[:15].strip("-") or "handoff"     # s- 是 tmux 的前綴，mini 會擋
    return f"{base}-{session_id[:4]}"


def describe(code: dict) -> list[str]:
    lines = []
    for item in code["repos"]:
        lines.append(f"  {item['src']}（{item['branch'] or 'detached'}）未提交 {len(item['kept'])} 檔"
                     + ("，有本機 commit" if item.get("bundle") and not item["dirty"] else ""))
        if item["skipped"]:
            lines.append(f"    不帶（密鑰或太大）：{'、'.join(item['skipped'][:10])}")
        if item["left"]:
            lines.append(f"    留在原地（這段對話沒動過）：{'、'.join(item['left'][:10])}")
    if code.get("folder"):
        lines.append(f"  {code['folder']['src']}（整個資料夾）")
    return lines or ["  （沒有程式碼要帶）"]


def cmd_push(args) -> int:
    session_id = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session_id:
        raise HandoffError("不知道是哪個 session：請在 Claude Code 裡打 /handoff，或加 --session <id>")
    path = find_transcript(session_id)
    live = live_session(session_id) or {}
    cwd = Path(live.get("cwd") or os.getcwd())
    name = (args.name or default_name(cwd, session_id)).strip().lower()
    if not NAME_RE.match(name):
        raise HandoffError("名字只能用小寫英數和 -（最多 20 字）")
    if not args.dry_run:
        remote("check", name, session_id)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "payload"
        out.mkdir(mode=0o700)
        raw = trim_dangling(path.read_bytes())
        (out / "transcript.jsonl").write_bytes(raw)
        extra = path.with_suffix("")
        if extra.is_dir():
            shutil.copytree(extra, out / "session-files")
        memory = path.parent / "memory"
        if memory.is_dir():
            shutil.copytree(memory, out / "memory")
        code = {"repos": [], "primary": None, "folder": None} if args.no_code else \
            gather_code(cwd, raw, out, shared_main=others_here(repo_root(cwd), session_id))
        manifest = {"version": 1, "session_id": session_id, "name": name, "src_cwd": str(cwd), "note": args.note,
                    "model": args.model, "effort": args.effort, **code}
        (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        print(f"交接 `{name}`：對話 {len(raw) // 1024} KB")
        print("\n".join(describe(code)))
        if args.dry_run:
            print("（--dry-run：沒有送出）")
            return 0
        _rsync_mkdir(name)
        _rsync(f"{out}/", f"{HOST}:.cache/alex-hub/handoff/{name}/in/")
    done = remote("accept", name, gui=True)
    print(f"✅ mini 接手了：{done.get('url') or done['channel_id']}")
    print(f"   資料夾 {done['cwd']}")
    print(f"   這裡先別繼續。收回來：alex-pull {name}")
    if done.get("replaced"):
        print(f"⚠️ mini 上原本有比較新的版本，留在 {done['replaced']}（這次用你送過去的）")
    return 0


def _rsync_mkdir(name: str) -> None:
    run(["ssh", *SSH_OPTS, HOST,
         f"mkdir -p .cache/alex-hub/handoff/{name}/in && chmod 700 .cache/alex-hub/handoff/{name}"], timeout=60)


def cmd_pull(args) -> int:
    name = args.name.strip().lower()
    if not NAME_RE.match(name):
        raise HandoffError("名字只能用小寫英數和 -")
    if name != "alex":
        known = {row["name"]: row for row in remote("list")["sessions"]}
        row = known.get(name)
        if not row:
            raise HandoffError(f"mini 上沒有 `{name}`。現有：{'、'.join(known) or '（無）'}")
        live = live_session(row["session_id"])
        if live and not args.force:
            raise HandoffError(f"這段對話還開在這台（PID {live.get('pid')}）。先關掉它，或加 --force")
    info = remote("release", name, *(["--force"] if args.force else []), gui=True)
    staging = INBOX / name / "in"
    staging.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _rsync(f"{HOST}:.cache/alex-hub/handoff/{name}/out/", f"{staging}/")
    manifest = json.loads((staging / "manifest.json").read_text(encoding="utf-8"))
    result = install_all(manifest, staging, name, set())
    origin = Path(manifest.get("origin_cwd") or CODE)
    cwd = Path(result["cwd"] or (origin if origin.is_dir() else CODE)).resolve()
    result["cwd"] = str(cwd)
    session_id = info["session_id"]
    _, replaced = place_transcript(staging, session_id, cwd)
    if replaced:
        print(f"⚠️ 這台原本的版本和 mini 不同，留在 {replaced}（這次用 mini 的）")
    memory = PROJECTS / slug(origin) / "memory"
    prompt = kickoff(manifest, result, to_mini=False, memory=memory if memory.is_dir() else None)
    argv = ["claude", "--resume", session_id, *(["--fork-session"] if info.get("forked") else []), prompt]
    for line in describe(manifest):
        print(line)
    print(f"✅ `{name}` 收回來了，資料夾 {cwd}")
    if args.print_only:
        print("cd " + shlex.quote(str(cwd)) + " && " + " ".join(shlex.quote(a) for a in argv[:-1]))
        return 0
    os.chdir(cwd)
    os.execvp("claude", argv)
    return 0


def cmd_list(_args) -> int:
    rows = remote("list")["sessions"]
    if not rows:
        print("mini 上沒有 session。alex-pull alex 可以複製 Alex 的對話")
    for row in rows:
        state = ("跑" if row["busy"] else "停") if row["alive"] else ("沒開" if row["state"] == "active" else "已結束")
        print(f"{row['name']:<22}{state:<6}{row['cwd']}")
    return 0


def cmd_self_update(_args) -> int:
    me = Path(sys.argv[0]).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        new = Path(tmp) / "alex-handoff"
        run(["scp", "-q", *SSH_OPTS, f"{HOST}:{REMOTE_HUB}/hub/handoff.py", new], timeout=60)
        new.chmod(0o755)
        shutil.move(str(new), me)
    alias = me.parent / "alex-pull"
    alias.unlink(missing_ok=True)
    alias.symlink_to(me.name)
    commands = HOME / ".claude" / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    run(["scp", "-q", *SSH_OPTS, f"{HOST}:{REMOTE_HUB}/mac/handoff.md", commands / "handoff.md"], timeout=60)
    print(f"✅ 更新了 {me}、{alias}、{commands / 'handoff.md'}")
    return 0


def main() -> int:
    argv = sys.argv[1:]
    if Path(sys.argv[0]).name == "alex-pull":
        argv = ["pull", *argv]
    parser = argparse.ArgumentParser(prog="alex-handoff", description="在 MacBook 和 Mac mini 之間搬 Claude Code 對話")
    sub = parser.add_subparsers(dest="op", required=True)
    push = sub.add_parser("push")
    push.add_argument("--name")
    push.add_argument("--note", default="")
    push.add_argument("--model")
    push.add_argument("--effort")
    push.add_argument("--session")
    push.add_argument("--no-code", action="store_true")
    push.add_argument("--dry-run", action="store_true")
    pull = sub.add_parser("pull")
    pull.add_argument("name")
    pull.add_argument("--force", action="store_true")
    pull.add_argument("--print-only", action="store_true")
    sub.add_parser("list")
    sub.add_parser("self-update")
    for op in ("check", "accept", "release"):        # mini 這邊，回一行 JSON
        one = sub.add_parser(op)
        one.add_argument("name")
        if op == "check":
            one.add_argument("session_id")
        if op == "release":
            one.add_argument("--force", action="store_true")
    sub.add_parser("serve-list")
    args = parser.parse_args(["serve-list" if argv[:1] == ["list"] and _on_mini() else argv[0], *argv[1:]] if argv else argv)
    if args.op in ("check", "accept", "release", "serve-list"):
        return _serve(args)
    try:
        return {"push": cmd_push, "pull": cmd_pull, "list": cmd_list, "self-update": cmd_self_update}[args.op](args)
    except HandoffError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def _on_mini() -> bool:
    """hub/ 底下跑的那份（mini）。~/.local/bin 那份沒有這個資料夾結構。"""
    return Path(__file__).resolve().parent.name == "hub" and (Path(__file__).resolve().parent / "named.py").exists()


def _serve(args) -> int:
    """錯誤也回 JSON：經過 gui-run，stderr 和 exit code 都不好分。"""
    try:
        if args.op == "check":
            data = op_check(args.name, args.session_id)
        elif args.op == "accept":
            data = op_accept(args.name)
        elif args.op == "release":
            data = op_release(args.name, args.force)
        else:
            data = op_list()
    except Exception as exc:  # noqa: BLE001 — 什麼錯都要回給 MacBook 那邊看
        data = {"ok": False, "error": f"{type(exc).__name__}: {_clean(str(exc))}"[:600]}
    print(json.dumps(data, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
