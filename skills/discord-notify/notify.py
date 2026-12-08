#!/usr/bin/env python3
"""discord-notify：發一則要 owner 許可的請求；事情結束移到 #archive。用法見 SKILL.md。

送出（印訊息 id）：notify.sh --kind "Merge 請求" --desc 一句說明 --reason 一句原因 [--material 檔案或網址]...
等回覆（owner 在 Discord 用「回覆」回那則，印他的話）：wait_reply.sh <訊息 id> [--hours 12]
結束（印 #archive 的訊息 id）：done.sh <訊息 id>
真正打 Discord 的是 mini 上的 alex-hub（hub/notify_cli.py），token 只在那台。
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

REVIEW_ROOT = Path.home() / ".local/share/discord-notify/review"
REVIEW_PORT = 8799
# 設定：環境變數優先，其次是這個資料夾的 config.json（從 config.example.json 複製），最後是預設值
CONFIG_FILE = Path(__file__).resolve().parent / "config.json"


def _cfg(key: str, env: str, default: str) -> str:
    if os.environ.get(env):
        return os.environ[env]
    try:
        return str(json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get(key) or default)
    except (OSError, ValueError, AttributeError):
        return default


HUB_HOST = _cfg("host", "ALEX_HOST", "mini")                      # 跑 alex-hub 那台的 ssh 名字（~/.ssh/config 的 Host）
REMOTE_HUB = _cfg("hub", "ALEX_HUB_REMOTE", "code/alex-hub")      # 那台上 alex-hub 的位置（相對家目錄）
ROLE = _cfg("role", "ALEX_HUB_ROLE", "")                          # host＝這台就是跑 hub 的那台；client＝經 ssh；空的＝看 hostname
_ts_ip: list[str] = []
# 審查頁一律放在 mini、給 Tailscale 連結：mbp 的 localhost 他手機打不開（owner 2026-11-17）。
# mbp 產生的頁面用 tar 複製過去；mini 的 review server（launchd）照舊服務同一個資料夾。
MINI_REVIEW_ROOT = ".local/share/discord-notify/review"   # 相對於 mini 的家目錄
REPLY_POLL_S = 20                      # 前兩小時：他多半還醒著，20 秒看一次
REPLY_POLL_SLOW_S = 60                 # 之後（他睡了、出門了）一分鐘看一次：只是 SSH，不花 token
REPLY_FAST_S = 2 * 3600
KEEP_REVIEW_S = 14 * 86400             # 沒跑 done.sh 的審查頁，兩週後清掉
SHELLS = {"zsh", "bash", "sh", "fish"}
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
SLUG = re.compile(r"^\d+-\d+$")
URL = re.compile(r"https?://[^\s<>\"']+")
PAGE = ('<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">'
        "<title>{title}</title><style>body{{font:16px system-ui;max-width:48rem;margin:auto;padding:1rem}}"
        "img{{max-width:100%}}pre{{white-space:pre-wrap}}</style><h3>{title}</h3>{body}\n")


def machine() -> str:
    if ROLE in ("host", "client"):
        return "mini" if ROLE == "host" else "mbp"
    return "mini" if "mini" in socket.gethostname().lower() else "mbp"


def tailscale_ip() -> str:
    """跑 hub 那台的 Tailscale IP（mini 的 localhost 從別台打不開，所以審查頁綁 Tailscale）。
    config 的 tailscale_ip／ALEX_HUB_TAILSCALE_IP 沒給就問那台的 `tailscale ip -4`（一次執行只問一次）。"""
    if not _ts_ip:
        ip = _cfg("tailscale_ip", "ALEX_HUB_TAILSCALE_IP", "")
        if not ip:
            rc, out = mini_sh("/Applications/Tailscale.app/Contents/MacOS/Tailscale ip -4 2>/dev/null || tailscale ip -4",
                              timeout=20)
            ip = out.splitlines()[0].strip() if rc == 0 and out else ""
        _ts_ip.append(ip or "127.0.0.1")
    return _ts_ip[0]


def _proc(pid: int) -> tuple[int, str] | None:
    out = subprocess.run(["/bin/ps", "-o", "ppid=,comm=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    if not out:
        return None
    ppid, comm = out.split(None, 1)
    return int(ppid), os.path.basename(comm).lstrip("-")


def _spawned_by(pid: int) -> int | None:
    """背景 job 掛在 `claude daemon run --spawned-by {"pid": …}` 底下：回傳開這個 daemon 的前景 claude。"""
    cmd = subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)],
                         capture_output=True, text=True).stdout
    m = re.search(r"--spawned-by (\{.*?\})", cmd)
    try:
        return int(json.loads(m.group(1))["pid"]) if m else None
    except (ValueError, KeyError, TypeError):
        return None


def _tab(claude_pid: int, ppid: int) -> int:
    """claude 外層是 shell 就回那個 shell（Cursor 分頁 hover 看到的就是它），否則回 claude 自己（mini 的 tmux pane）。"""
    parent = _proc(ppid)
    return ppid if parent and parent[1] in SHELLS else claude_pid


def terminal_pid() -> str:
    """owner 要回去的那個終端機分頁的 PID。

    背景 job（`CLAUDE_JOB_DIR`）往上第一個 claude 是 daemon（父行程是 launchd），報它 owner 找不到分頁
    （2026-11-10 報了 48062，他的分頁是 34254）。所以改報開 daemon 的前景 claude 所在分頁，並標「背景 job」：
    他回到那個分頁、從背景 job 清單接回來。daemon 若是別的分頁開的、之後被共用，PID 會是那個分頁。"""
    pid = os.getppid()
    while pid > 1:
        info = _proc(pid)
        if not info:
            break
        ppid, comm = info
        if comm == "claude":
            fg = _spawned_by(pid)
            fg_info = _proc(fg) if fg else None
            if fg_info:
                job = Path(os.environ.get("CLAUDE_JOB_DIR", "")).name
                return f"{_tab(fg, fg_info[0])}（背景 job{' ' + job if job else ''}）"
            return str(_tab(pid, ppid))
        pid = ppid
    return str(os.getppid())


def linkify(text: str) -> str:
    """原文 → HTML，網址變連結。先找網址再跳脫：跳脫完再找，`"https://x"` 的結尾會被吃成 `https://x&quot;`。"""
    out, last = [], 0
    for m in URL.finditer(text):
        url = html.escape(m.group(0), quote=True)
        out += [html.escape(text[last:m.start()], quote=True), f'<a href="{url}">{url}</a>']
        last = m.end()
    out.append(html.escape(text[last:], quote=True))
    return "".join(out)


def build_review(title: str, materials: list[str]) -> str:
    """把要審的東西做成一頁最輕的 HTML，回傳 slug。文字→<pre>、圖→<img>、網址／HTML→連結。"""
    slug = f"{int(time.time())}-{os.getpid()}"
    dest = REVIEW_ROOT / slug
    files = [m for m in materials if not URL.fullmatch(m)]
    for m in files:
        if not Path(m).expanduser().is_file():
            sys.exit(f"找不到要審的檔案：{m}")
    dest.mkdir(parents=True)
    if len(materials) == 1 and files and Path(files[0]).suffix.lower() in (".html", ".htm"):
        shutil.copy(Path(files[0]).expanduser(), dest / "index.html")
        return slug
    body = []
    for i, m in enumerate(materials):
        if URL.fullmatch(m):
            body.append(f"<p>{linkify(m)}</p>")
            continue
        src = Path(m).expanduser()
        suffix = src.suffix.lower()
        if suffix in IMAGES or suffix in (".html", ".htm"):
            name = f"{i}-{src.name}"
            shutil.copy(src, dest / name)
            ref = quote(name)
            label = html.escape(src.name)
            body.append(f'<p><img src="{ref}" alt="{label}"></p>' if suffix in IMAGES
                        else f'<p><a href="{ref}">{label}</a></p>')
        else:
            text = src.read_text(encoding="utf-8", errors="replace")
            body.append(f"<pre>{linkify(text)}</pre>")
    (dest / "index.html").write_text(PAGE.format(title=html.escape(title), body="\n".join(body)), encoding="utf-8")
    return slug


def review_link(slug: str) -> str:
    return f"http://{tailscale_ip()}:{REVIEW_PORT}/{slug}/"


def mini_sh(cmd: str, stdin: bytes | None = None, timeout: int = 60) -> tuple[int, str]:
    argv = (["/bin/sh", "-c", cmd] if machine() == "mini"
            else ["ssh", "-o", "ConnectTimeout=10", HUB_HOST, cmd])
    try:
        proc = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, "逾時"
    return proc.returncode, (proc.stdout or proc.stderr).decode("utf-8", "replace").strip()


def publish_review(slug: str) -> bool:
    """mbp 產生的審查頁複製到 mini（mini 上就是本機，不用搬）；順手清掉 mini 上兩週前的頁。"""
    if machine() == "mini":
        return True
    tar = subprocess.run(["/usr/bin/tar", "-C", str(REVIEW_ROOT), "-cf", "-", slug],
                         capture_output=True)
    if tar.returncode != 0:
        return False
    days = KEEP_REVIEW_S // 86400
    rc, _ = mini_sh(
        f"mkdir -p ~/{MINI_REVIEW_ROOT} && tar -C ~/{MINI_REVIEW_ROOT} -xf - && "
        f"find ~/{MINI_REVIEW_ROOT} -mindepth 1 -maxdepth 1 -type d -name '[0-9]*-[0-9]*' -mtime +{days} "
        "-exec rm -rf {} +",
        stdin=tar.stdout,
    )
    return rc == 0


def unpublish_review(slug: str) -> None:
    shutil.rmtree(REVIEW_ROOT / slug, ignore_errors=True)
    if machine() != "mini":
        mini_sh(f"rm -rf ~/{MINI_REVIEW_ROOT}/{slug}")


def server_up() -> bool:
    host = tailscale_ip()
    try:
        socket.create_connection((host, REVIEW_PORT), timeout=2).close()
        return True
    except OSError:
        return False


def prune_reviews(now: float) -> None:
    if not REVIEW_ROOT.is_dir():
        return
    for path in REVIEW_ROOT.iterdir():
        if SLUG.match(path.name) and now - path.stat().st_mtime > KEEP_REVIEW_S:
            shutil.rmtree(path, ignore_errors=True)


def compose(kind: str, where: str, pid: str, link: str | None, desc: str, reason: str | None) -> str:
    lines = [f"**{kind}**｜來自 {where}｜PID {pid}"]
    if link:
        lines.append(f"審查：<{link}>")      # 角括號：不要 Discord 去抓預覽
    lines.append(f"說明：{desc}")
    if reason:
        lines.append(f"原因：{reason}")
    return "\n".join(lines)


def hub_call(args: list[str], stdin: str = "") -> tuple[int, str]:
    cmd = f"cd ~/{shlex.quote(REMOTE_HUB)} && .venv/bin/python -m hub.notify_cli " + " ".join(map(shlex.quote, args))
    argv = (["/bin/sh", "-c", cmd] if machine() == "mini"
            else ["ssh", "-o", "ConnectTimeout=10", HUB_HOST, cmd])
    try:
        proc = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return 1, "逾時"
    return proc.returncode, (proc.stdout.strip() or proc.stderr.strip())


def one_line(text: str | None) -> str | None:
    return " ".join(text.split()) if text else text


def send(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="notify.sh")
    ap.add_argument("--kind", default="請求", help="Merge 請求／寄信請求／部署請求／審稿請求／操作請求")
    ap.add_argument("--desc", help="一句說明：做好了什麼、要他決定什麼（沒給就讀 stdin）")
    ap.add_argument("--reason", help="一句原因")
    ap.add_argument("--material", action="append", default=[], help="要審的檔案或網址，可重複")
    ap.add_argument("--channel", help="改發到這個頻道（只有測試用；預設 Alex 頻道）")
    ap.add_argument("--dry-run", action="store_true", help="只印內容，不發、不產生審查頁")
    ap.add_argument("--from", dest="legacy_from", help=argparse.SUPPRESS)   # 舊 session 手上的舊用法
    args = ap.parse_args(argv)

    desc = one_line(args.desc or sys.stdin.read())      # stdin 給的也壓成一行
    if not desc:
        ap.error("要給 --desc（或從 stdin 給內容）")
    now = time.time()
    if args.dry_run:
        link = review_link(f"{int(now)}-{os.getpid()}") if args.material else None
        print(compose(args.kind, machine(), terminal_pid(), link, desc, one_line(args.reason)))
        return 0
    prune_reviews(now)
    link = None
    if args.material:
        slug = build_review(f"{args.kind}：{desc}"[:120], args.material)
        if not publish_review(slug):
            print(f"⚠️ 審查頁複製到 mini 失敗，Tailscale 連結會打不開（檢查 ssh {HUB_HOST}）", file=sys.stderr)
        link = review_link(slug)
        if not server_up():
            print(f"⚠️ mini 的審查頁伺服器沒在跑（{tailscale_ip()}:{REVIEW_PORT}），連結打不開："
                  f"ssh {HUB_HOST} 'launchctl kickstart gui/$(id -u)/app.discordnotify.review'",
                  file=sys.stderr)
    text = compose(args.kind, machine(), terminal_pid(), link, desc, one_line(args.reason))
    rc, out = hub_call(["send"] + (["--channel", args.channel] if args.channel else []), text)
    print(out if rc == 0 else f"FAILED {out}")
    return rc


def done(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="done.sh")
    ap.add_argument("message_id")
    ap.add_argument("--channel", help="訊息所在頻道（只有測試用；預設 Alex 頻道）")
    args = ap.parse_args(argv)
    rc, out = hub_call(["archive", args.message_id] + (["--channel", args.channel] if args.channel else []))
    if rc != 0:
        print(f"FAILED {out}")
        return rc or 1
    result = json.loads(out)
    slug = result.get("review")
    if slug and SLUG.match(slug):     # slug 來自網路上的訊息內文：格式對才拿來組刪除路徑
        unpublish_review(slug)
    if not result.get("deleted"):
        print("⚠️ 已複製到 #archive，但原本那則沒刪掉", file=sys.stderr)
    print(result["archived"])
    return 0


def _started(pid: int) -> str:
    return subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)],
                          capture_output=True, text=True).stdout.strip()


def _session_process() -> tuple[int, str] | None:
    """會被叫醒的那個 Claude Code 行程：往上第一個不是 shell、不是 python 的祖先（2.1.330 叫 `2.1.330`，
    不一定叫 claude）。回傳 (pid, 開始時間)：PID 會被重用，所以連開始時間一起比。"""
    pid = os.getppid()
    while pid > 1:
        info = _proc(pid)
        if not info:
            return None
        ppid, comm = info
        if comm not in SHELLS and not comm.startswith("python"):
            return pid, _started(pid)
        pid = ppid
    return None


def _gone(proc: tuple[int, str] | None) -> bool:
    return bool(proc) and _started(proc[0]) != proc[1]


def wait_reply(argv: list[str]) -> int:
    """等 owner 在 Discord 用「回覆」回那則請求；收到就印出來、加 👀、exit 0。

    session 用背景執行（run_in_background）跑這個：他一回覆，背景工作結束，session 就被叫醒、讀到他的話。
    只認白名單那一個人、而且是回覆**這一則**（mini 的 hub.notify_cli replies 篩）。

    預設**沒有逾時**（owner 2026-11-22）：背景工作一結束 session 就會被叫醒，逾時那次叫醒什麼都不做卻要花一輪
    用量（cache 早就冷了，整段 context 重讀），還可能在他睡覺時開掉一個 5 小時額度窗、打亂他 9:30 開的那個。
    所以只有他真的回覆才結束；session 自己不在了（關掉、/clear 之後重開）就安靜結束——沒有人可以叫醒。
    --hours 給了才有逾時（exit 2）。
    """
    ap = argparse.ArgumentParser(prog="wait_reply.sh")
    ap.add_argument("message_id")
    ap.add_argument("--hours", type=float, help="最多等幾小時；不給＝等到他回覆為止（預設）")
    ap.add_argument("--channel", help="訊息所在頻道（只有測試用；預設 Alex 頻道）")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"\d{5,25}", args.message_id):
        ap.error("訊息 id 要是 notify.sh 印出來的那串數字")
    start = time.time()
    deadline = start + args.hours * 3600 if args.hours else float("inf")
    session = _session_process()
    extra = ["--channel", args.channel] if args.channel else []
    failures = 0
    while time.time() < deadline:
        if _gone(session):
            return 0              # 等的那個 session 已經不在：結束也叫不醒誰，不印東西
        rc, out = hub_call(["replies", args.message_id, "--ack"] + extra)
        if rc == 0:
            failures = 0
            try:
                found = json.loads(out or "[]")
            except ValueError:
                found = []
            if found:
                for r in found:
                    print(f"owner 在 Discord 回覆（{r.get('ts', '')[:19]}Z）：{r.get('content', '')}")
                return 0
        else:
            failures += 1
            if failures in (3, 30):   # 連不上 mini 不放棄，但講一聲
                print(f"⚠️ 讀不到 Discord 回覆（{out[:120]}），繼續等", file=sys.stderr)
        time.sleep(REPLY_POLL_S if time.time() - start < REPLY_FAST_S else REPLY_POLL_SLOW_S)
    print(f"等了 {args.hours:g} 小時，沒有回覆")
    return 2


def main() -> int:
    if sys.argv[1:2] == ["--done"]:
        return done(sys.argv[2:])
    if sys.argv[1:2] == ["--wait"]:
        return wait_reply(sys.argv[2:])
    return send(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
