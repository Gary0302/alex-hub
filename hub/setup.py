#!/usr/bin/env python3
"""安裝與設定檔產生。只用標準庫。

    .venv/bin/python hub/setup.py init        第一次裝：建狀態資料夾、event token、空的 projects.json／config.json、產生設定檔，再跑 check
    .venv/bin/python hub/setup.py settings    重新產生三份 Claude Code 設定（內容沒變就不寫）
    .venv/bin/python hub/setup.py check       列出還缺什麼（不改任何東西）

為什麼設定檔要「產生」：hook 的指令必須是這台上的絕對路徑。Claude Code 的 hook 跑不起來（路徑錯、python 不在）
**等於放行**，guard_secrets／guard_outbound 就會無聲失效——而 Alex、具名 session、worker 都跑在
--dangerously-skip-permissions，這些 hook 是真正的防線。所以 repo 只追蹤 `settings.template.json`，
`settings.json` 由這裡照 hub 實際的位置產生（gitignore），而且每次開 Claude Code 之前都重新確認一次
（bin/alex-session、named.launch、workers.launch 都呼叫 ensure_settings）。產生失敗又沒有可用的舊檔就拒絕啟動。

專案自己的 hook（例如擋寫正式 DB 的 SQL 閘門）在 projects.json 宣告，會加進三份設定的 PreToolUse：

    "guard_hooks": [{"matcher": "Bash|Write|Edit|NotebookEdit", "command": "/abs/path/python /abs/path/guard.py"}]
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common  # noqa: E402

TARGETS = ("session", "sessions", "worker")
REQUIRED_HOOKS = {"session": ("guard_secrets.py", "guard_outbound.py"),
                  "sessions": ("guard_secrets.py",), "worker": ("guard_secrets.py",)}
HOOK_TIMEOUT_S = 10


class SetupError(Exception):
    pass


class ProjectHookError(SetupError):
    """projects.json 宣告的 guard hook 跑不起來（路徑不存在）。不能退回舊設定：舊檔裡那條 hook 一樣起不來＝放行。"""


def template_path(name: str) -> Path:
    return common.HUB_DIR / name / ".claude" / "settings.template.json"


def settings_path(name: str) -> Path:
    return common.HUB_DIR / name / ".claude" / "settings.json"


def _fill(value, hub: str, home: str, in_command: bool = False):
    if isinstance(value, dict):
        return {k: _fill(v, hub, home, in_command=(k == "command")) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, hub, home) for v in value]
    if isinstance(value, str):
        # 指令裡的路徑要 shell 跳脫（hub 放在有空白的資料夾也要跑得起來）；permission 規則裡的路徑原樣。
        # 範本寫 "/{{HOME}}/…"：家目錄本身以 / 開頭，合起來是 Claude Code 絕對路徑的 "//Users/…" 寫法
        return value.replace("{{HUB}}", shlex.quote(hub) if in_command else hub).replace("{{HOME}}", home)
    return value


def missing_paths(command: str) -> list[str]:
    """指令裡看起來是路徑（/ 或 ~ 開頭）卻不存在的部分。拆不開的指令整串算不存在。"""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return [command]
    return [t for t in tokens if t.startswith(("/", "~")) and not Path(t).expanduser().exists()]


def project_hooks() -> list[dict]:
    """projects.json 各專案宣告的 guard_hooks → PreToolUse 區塊。
    指令裡的路徑不存在 → ProjectHookError：hook 起不來＝放行，寧可不開 session 也不要無聲少一道 guard。"""
    raw = common.load_json(common.PROJECTS_FILE, {})
    out = []
    for key, proj in (raw.items() if isinstance(raw, dict) else []):
        for hook in (proj.get("guard_hooks") or []) if isinstance(proj, dict) else []:
            if not (isinstance(hook, dict) and isinstance(hook.get("command"), str) and hook["command"].strip()):
                raise ProjectHookError(f"專案 {key} 的 guard_hooks 格式不對（要有 command）")
            missing = missing_paths(hook["command"])
            if missing:
                raise ProjectHookError(f"專案 {key} 的 guard_hooks 指到不存在的檔案：{'、'.join(missing)}")
            out.append({"matcher": str(hook.get("matcher") or "*"),
                        "hooks": [{"type": "command", "command": hook["command"],
                                   "timeout": int(hook.get("timeout") or HOOK_TIMEOUT_S)}]})
    return out


def render(name: str) -> dict:
    data = json.loads(template_path(name).read_text(encoding="utf-8"))
    data = _fill(data, str(common.HUB_DIR), str(Path.home()))
    data.setdefault("hooks", {}).setdefault("PreToolUse", []).extend(project_hooks())
    missing = [h for h in REQUIRED_HOOKS[name] if not _has_hook(data, h)]
    if missing:
        raise SetupError(f"{name} 的範本少了 {'、'.join(missing)} 的 hook")
    return data


def _has_hook(data: dict, script: str) -> bool:
    """有沒有一個 hook 真的執行這個 hub 的 hub/<script>（照 shell 的規則拆開指令再比對，路徑有空白也認得）。"""
    want = str(common.HUB_DIR / "hub" / script)
    for block in data.get("hooks", {}).get("PreToolUse", []):
        for hook in block.get("hooks", []):
            try:
                if want in shlex.split(str(hook.get("command", ""))):
                    return True
            except ValueError:
                continue
    return False


def _usable(name: str) -> bool:
    """舊的 settings.json 還能用嗎：讀得到、而且必要的 hook 指到這個 hub。"""
    try:
        data = json.loads(settings_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return all(_has_hook(data, h) for h in REQUIRED_HOOKS[name])


def ensure_settings(names: tuple[str, ...] = TARGETS) -> list[Path]:
    """產生（或確認）設定檔。回傳這次有改寫的檔案。產生失敗、舊檔也不能用 → SetupError（呼叫端不要開 Claude Code）。"""
    changed = []
    for name in names:
        target = settings_path(name)
        try:
            text = json.dumps(render(name), ensure_ascii=False, indent=2) + "\n"
            try:
                current = target.read_text(encoding="utf-8")
            except OSError:
                current = None
            if current != text:
                tmp = target.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(target)
                changed.append(target)
        except ProjectHookError:
            raise
        except (OSError, ValueError, SetupError) as exc:
            if _usable(name):
                print(f"[setup] {name} 的設定沒辦法重新產生（{exc}），沿用現有的", file=sys.stderr)
                continue
            raise SetupError(f"{name} 的 Claude Code 設定產生失敗、也沒有可用的舊檔：{exc}") from exc
    return changed


# ---------------------------------------------------------------------------
# init / check
# ---------------------------------------------------------------------------

def init() -> int:
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(common.STATE_DIR, 0o700)
    if not common.TOKEN_FILE.exists():
        fd = os.open(common.TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_urlsafe(32) + "\n")
        print(f"✅ 產生 event token：{common.TOKEN_FILE}")
    if not common.CONFIG_FILE.exists():
        common.CONFIG_FILE.write_text("{}\n", encoding="utf-8")
        os.chmod(common.CONFIG_FILE, 0o600)
        print(f"✅ 建立 {common.CONFIG_FILE}（設定項見 hub/common.py 的 DEFAULTS）")
    if not common.PROJECTS_FILE.exists():
        common.PROJECTS_FILE.write_text("{}\n", encoding="utf-8")
        print(f"✅ 建立空的 {common.PROJECTS_FILE.name}（範例：projects.example.json）")
    for path in ensure_settings():
        print(f"✅ 產生 {path.relative_to(common.HUB_DIR)}")
    print()
    return check()


def _which(name: str, *extra: str) -> str | None:
    for path in (shutil.which(name, path=common.PATH), *extra):
        if path and Path(path).exists():
            return path
    return None


def _launchd_points_here() -> bool:
    """supervisor 的 plist 存在、而且跑的是這個 hub 的 supervisor.py（不是別處的另一份 clone）。"""
    import plistlib
    try:
        data = plistlib.loads((Path.home() / "Library" / "LaunchAgents" / "app.alexhub.supervisor.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False
    return str(common.HUB_DIR / "hub" / "supervisor.py") in (data.get("ProgramArguments") or [])


def check() -> int:
    rows: list[tuple[bool, str, str]] = []

    def row(ok: bool, what: str, fix: str = "") -> None:
        rows.append((ok, what, fix))

    row(sys.platform == "darwin", "macOS（launchd、tmux、Tailscale 的路徑都照 macOS 寫）")
    row((common.HUB_DIR / ".venv" / "bin" / "python").exists(), "hub 的 .venv", "python3 -m venv .venv")
    for tool, fix in (("tmux", "brew install tmux"), ("claude", "裝 Claude Code 並登入"), ("gh", "brew install gh && gh auth login"),
                      ("bun", "Discord plugin 要 bun：curl -fsSL https://bun.sh/install | bash")):
        row(bool(_which(tool)), tool, fix)
    row(bool(_which("jq", "/usr/bin/jq")), "jq（bin/statusline-tap 用）", "brew install jq")
    row(os.path.exists(common.tailscale_bin()), "Tailscale（儀表板、遙控器、審查頁的身分檢查）",
        "裝 Tailscale 並登入")
    row(common.TOKEN_FILE.exists(), "event token", "hub/setup.py init")
    row(common.DISCORD_ENV.exists(), f"Discord bot token（{common.DISCORD_ENV}）",
        "在 Claude Code 裡裝官方 Discord plugin，照它的說明設 DISCORD_BOT_TOKEN")
    allow = common.load_json(common.DISCORD_ACCESS, {}).get("allowFrom") or []
    row(len(allow) == 1, f"Discord 白名單剛好一個人（{common.DISCORD_ACCESS} 的 allowFrom）",
        "hub 只認一位 owner：allowFrom 放你自己的 Discord 使用者 ID")
    cfg = common.config()
    row(bool(cfg.get("notify_channel_id")), "config.json 的 notify_channel_id（Alex 頻道）", "填 #alex 頻道的 ID")
    row(bool(cfg.get("dashboard_extra_binds")), "config.json 的 dashboard_extra_binds（儀表板／遙控器聽在 Tailscale IP）",
        '例：{"dashboard_extra_binds": ["100.x.y.z"]}，用 `tailscale ip -4` 查')
    try:
        project_hooks()
        row(True, "projects.json 的 guard_hooks 都跑得起來")
    except SetupError as exc:
        row(False, f"projects.json 的 guard_hooks：{exc}", "修正路徑；在那之前 session、worker 都不會開")
    for name in TARGETS:
        row(_usable(name), f"{name}/.claude/settings.json 指到這個 hub 的 guard", "hub/setup.py settings")
    mcp = subprocess.run([_which("claude") or "claude", "mcp", "get", "alex_events"], cwd=common.SESSION_DIR,
                         capture_output=True, text=True, timeout=30) if _which("claude") else None
    row(bool(mcp and mcp.returncode == 0), "alex_events 已用 local scope 登記（在 session/ 裡）",
        f"cd session && claude mcp add --scope local alex_events -- {common.HUB_DIR}/.venv/bin/python {common.HUB_DIR}/hub/event_channel.py")
    row(_launchd_points_here(), "launchd 已安裝，而且指到這個 hub", ".venv/bin/python hub/supervisor.py install")

    for ok, what, fix in rows:
        print(("✅ " if ok else "❌ ") + what + ("" if ok or not fix else f"\n     → {fix}"))
    return 0 if all(ok for ok, _, _ in rows) else 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else ""
    if cmd == "init":
        return init()
    if cmd == "settings":
        try:
            for path in ensure_settings():
                print(f"產生 {path.relative_to(common.HUB_DIR)}")
        except SetupError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        return 0
    if cmd == "check":
        return check()
    print("用法：setup.py init｜settings｜check")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
