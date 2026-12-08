#!/usr/bin/env python3
"""專案清單（projects.json）：通用的 hub 只透過這裡知道有哪些專案、各自有哪些功能。

通用程式（session、遙控器、儀表板、supervisor、Discord）不寫死任何專案；加專案＝在 projects.json 加一筆，
要特殊功能再寫 projects/<key>/。每個專案宣告自己有什麼，沒寫的功能＝沒有，通用程式就不顯示、不開：

    "example": {
      "name": "範例專案",                   顯示用
      "repo": "owner/name",                 GitHub repo（issue、PR、merge 都用它）
      "path": "/Users/you/code/…",          mini 上的 clone（只讀：watcher 會拉回 main；session 不能開在這裡）
      "guide": "projects/<key>/GUIDE.md",   給 Alex／session／worker 的專案指引（相對 hub）
      "watcher": {"label": launchd label, "state": 狀態檔（last_ok_tick）, "log": log 檔},
      "issues":  {"label": "autofix", "branch_prefix": "autofix/"},   issue worker、Merge 按鈕
      "merge":   {"deploy_status": "Vercel"},                           merge 後等哪個 commit status；沒寫就不等部署
      "check":   {"python": venv 的 python, "script": 相對 hub 的路徑}, /check、外部巡檢、面板
      "feedback": {"plugin": "projects.<key>.feedback"},                用戶回饋 → reply worker、回覆用戶
      "secrets": ["~/.config/x/env"],                                     guard_secrets 額外要擋的密鑰路徑（只加不減）
      "guard_hooks": [{"matcher": "Bash", "command": "..."}],             加進三份 Claude Code 設定的 PreToolUse（hub/setup.py）
      "protected": true                                                 clone 不能當 session 的工作目錄
    }

完整範例：projects.example.json；plugin、check、guide 的範本：projects/example/。

也可以只登記 name、path、guide（沒有 watcher 的專案）：Alex 就知道 ~/code 底下有這個專案、動之前讀哪份指引。
舊格式（平的 "watcher_state"）照讀。檔案壞了＝沒有專案（不讓 hub 起不來）。
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common  # noqa: E402

DEFAULT_ISSUE_LABEL = "autofix"
DEFAULT_BRANCH_PREFIX = "autofix/"


def _dict(value) -> dict | None:
    return dict(value) if isinstance(value, dict) else None


def normalize(key: str, raw: dict) -> dict:
    """一筆設定 → 統一的樣子。可以重複呼叫（已經是新格式就原樣）。"""
    proj = {"key": key, "name": str(raw.get("name") or key)}
    # 舊格式（只有 name／repo／path／watcher_state）：以前每個登記的專案都有 issue 流程、clone 都受保護，照舊
    legacy = not any(k in raw for k in ("guide", "watcher", "issues", "merge", "check", "feedback", "protected"))
    for field in ("repo", "path", "guide"):
        if raw.get(field):
            proj[field] = str(raw[field])
    watcher = _dict(raw.get("watcher"))
    if watcher is None and raw.get("watcher_state"):              # 舊格式
        watcher = {"state": raw["watcher_state"]}
    if watcher:
        proj["watcher"] = watcher
    issues = _dict(raw.get("issues"))
    if issues is None and legacy and raw.get("repo"):
        issues = {}
    if issues is not None:
        proj["issues"] = {"label": str(issues.get("label") or DEFAULT_ISSUE_LABEL),
                          "branch_prefix": str(issues.get("branch_prefix") or DEFAULT_BRANCH_PREFIX)}
    for field in ("merge", "check", "feedback"):
        value = _dict(raw.get(field))
        if value is not None:
            proj[field] = value
    if raw.get("protected") or (legacy and raw.get("path")):
        proj["protected"] = True
    return proj


def load() -> dict[str, dict]:
    raw = common.load_json(common.PROJECTS_FILE, {})
    if not isinstance(raw, dict):
        return {}
    return {str(k): normalize(str(k), v) for k, v in raw.items() if isinstance(v, dict)}


def get(key: str) -> dict | None:
    return common.projects().get(key)


def by_repo(repo: str) -> dict | None:
    for key, proj in common.projects().items():
        if proj.get("repo") == repo:
            return normalize(key, proj)
    return None


def having(capability: str) -> dict[str, dict]:
    """有這個功能的專案（issues、watcher、check、feedback、merge）。"""
    out = {}
    for key, proj in common.projects().items():
        proj = normalize(key, proj)
        if capability in proj:
            out[key] = proj
    return out


# ---------------------------------------------------------------------------
# 各功能的設定（找不到專案或沒有這個功能時的回答都寫在這裡，呼叫端不用各自猜）
# ---------------------------------------------------------------------------

def watcher(proj: dict) -> dict:
    """這個專案的 watcher 設定（沒有＝{}）。舊格式、還沒 normalize 的也認得。"""
    return normalize(proj.get("key", ""), proj).get("watcher") or {}


def watcher_state_path(proj: dict) -> Path | None:
    state = watcher(proj).get("state")
    return Path(state).expanduser() if state else None


def watcher_labels() -> list[str]:
    return [w["watcher"]["label"] for w in having("watcher").values() if w["watcher"].get("label")]


def watcher_logs() -> list[Path]:
    return [Path(w["watcher"]["log"]).expanduser() for w in having("watcher").values() if w["watcher"].get("log")]


def issue_repos() -> set[str]:
    """有 issue 流程（worker、claim_issue、Merge 按鈕）的 repo。"""
    return {p["repo"] for p in having("issues").values() if p.get("repo")}


def issue_label(repo: str) -> str:
    proj = by_repo(repo)
    return (proj or {}).get("issues", {}).get("label") or DEFAULT_ISSUE_LABEL


def branch_prefix(repo: str) -> str:
    """Merge 按鈕只 merge 這個前綴的分支（worker 開的）。找不到專案也照預設擋，不會變成什麼都收。"""
    proj = by_repo(repo)
    prefix = (proj or {}).get("issues", {}).get("branch_prefix") or DEFAULT_BRANCH_PREFIX
    return prefix if prefix.strip("/") else DEFAULT_BRANCH_PREFIX     # 空字串＝全部分支，不准


def deploy_status(repo: str) -> str | None:
    """merge 之後等哪個 commit status（例如 "Vercel"）。None＝這個專案不等部署。"""
    proj = by_repo(repo)
    value = ((proj or {}).get("merge") or {}).get("deploy_status")
    return str(value) if value else None


def checks() -> dict[str, tuple[str, str]]:
    """{專案: (python, 腳本的絕對路徑)}：/check、外部巡檢、面板用。"""
    out = {}
    for key, proj in having("check").items():
        python, script = proj["check"].get("python"), proj["check"].get("script")
        if python and script:
            path = Path(script)
            out[key] = (str(python), str(path if path.is_absolute() else common.HUB_DIR / path))
    return out


def protected_paths() -> list[Path]:
    """不能當 session 工作目錄的 clone：標了 protected 的專案，和所有有 watcher 的專案（watcher 會把 clone 拉回 main）。"""
    out = []
    for key, raw in common.projects().items():
        p = normalize(key, raw)
        if p.get("path") and (p.get("protected") or p.get("watcher")):
            out.append(Path(p["path"]))
    return out


def guide(key: str) -> Path | None:
    proj = get(key)
    if not proj or not proj.get("guide"):
        return None
    path = Path(proj["guide"])
    return path if path.is_absolute() else common.HUB_DIR / path


def feedback_repos() -> set[str]:
    """有回饋功能（reply worker、回覆用戶）的 repo。"""
    return {p["repo"] for p in having("feedback").values() if p.get("repo") and feedback_plugin(p["repo"])}


def default_feedback_plugin():
    """回覆用戶（propose_user_reply）用的那個專案的 plugin：現在只能有一個專案開回饋功能。沒有＝None。"""
    repos = sorted(p["repo"] for p in having("feedback").values() if p.get("repo"))
    return feedback_plugin(repos[0]) if repos else None


def feedback_plugin(repo: str):
    """這個 repo 的回饋 plugin（module）。沒有＝None：通用程式就不收回饋、不能回覆用戶。
    只載入 projects. 底下的模組：projects.json 寫錯也不會去 import 任意東西。這不是沙箱——plugin 是受信任的程式碼
    （跟 hub 同一個 repo、同一個 macOS 使用者），名字限制擋的是設定寫錯。
    載入失敗（語法錯、初始化丟例外）一律當作沒有：安全停用，不能讓收件、送出流程跟著炸（Codex 2026-12-03）。"""
    proj = by_repo(repo)
    name = ((proj or {}).get("feedback") or {}).get("plugin") or ""
    if not name.startswith("projects.") or not all(part.isidentifier() for part in name.split(".")):
        return None
    try:
        return importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001
        print(f"[{common.now_taipei()}] 回饋 plugin {name} 載不起來，當作沒有：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None


# ---------------------------------------------------------------------------
# 指令列：Alex／session 問「有哪些專案」「某個專案現在怎樣」用（不花 token、不讀密鑰）
#     projects.py list           每個專案的名字、路徑、功能、guide
#     projects.py check [專案]   跑那個專案的 check（只有一個時不用給）
# ---------------------------------------------------------------------------

def list_text() -> str:
    lines = []
    for key, proj in common.projects().items():
        proj = normalize(key, proj)
        caps = [c for c in ("watcher", "issues", "check", "feedback") if c in proj]
        g = guide(key)
        lines.append(f"- {key}（{proj['name']}）" + (f" repo {proj['repo']}" if proj.get("repo") else "")
                     + (f" · {proj['path']}" if proj.get("path") else "")
                     + f" · 功能：{'、'.join(caps) or '只有指引'}"
                     + (" · clone 受保護（只讀，從它開 worktree）" if proj.get("protected") or proj.get("watcher") else "")
                     + (f"\n  guide：{g}" if g else ""))
    return "\n".join(lines) or "projects.json 裡沒有專案"


def run_check(key: str = "") -> tuple[int, str]:
    import subprocess
    found = checks()
    if not key and len(found) == 1:
        key = next(iter(found))
    if key not in found:
        return 2, f"沒有這個專案的 check（有的是：{'、'.join(found) or '沒有'}）"
    python, script = found[key]
    proc = subprocess.run([python, script], capture_output=True, text=True, timeout=180,
                          env={"PATH": common.PATH, "HOME": str(Path.home()), "LANG": "en_US.UTF-8"})
    return proc.returncode, proc.stdout.strip() or f"check 失敗：{proc.stderr.strip()[-800:]}"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["list"]:
        print(list_text())
        return 0
    if args[:1] == ["check"]:
        rc, text = run_check(args[1] if len(args) > 1 else "")
        print(text)
        return rc
    print("用法：projects.py list｜check [專案]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
