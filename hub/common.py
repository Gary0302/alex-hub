"""alex-hub 共用：路徑、設定、遮蔽、GitHub、Discord。只用標準庫。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HUB_DIR = Path(__file__).resolve().parent.parent
SESSION_DIR = HUB_DIR / "session"
WORKER_DIR = HUB_DIR / "worker"
STATE_DIR = Path(os.environ.get("ALEX_HUB_STATE", "~/.config/alex-hub")).expanduser()
TOKEN_FILE = STATE_DIR / "event_token"
CONFIG_FILE = STATE_DIR / "config.json"
EVENTS_FILE = STATE_DIR / "events.jsonl"
WORKERS_FILE = STATE_DIR / "workers.json"
LOG_DIR = Path.home() / "Library" / "Logs" / "alex-hub"
# 你的專案清單（gitignore；範例 projects.example.json）。測試用 ALEX_HUB_PROJECTS 指到範例
PROJECTS_FILE = Path(os.environ.get("ALEX_HUB_PROJECTS") or HUB_DIR / "projects.json")
DISCORD_ENV = Path.home() / ".claude" / "channels" / "discord" / ".env"
DISCORD_ACCESS = Path.home() / ".claude" / "channels" / "discord" / "access.json"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

EVENT_HOST = "127.0.0.1"
# 8790＝hubd（常駐）收 watcher 的事件；8791＝Alex session 裡的 alex_events channel。
# watcher 只認 8790：Alex 重開的時候工作照樣進得來。
INTAKE_PORT = int(os.environ.get("ALEX_HUB_INTAKE_PORT", "8790"))
EVENT_PORT = int(os.environ.get("ALEX_HUB_EVENT_PORT", "8791"))
DASHBOARD_PORT = int(os.environ.get("ALEX_HUB_DASHBOARD_PORT", "8780"))
TMUX_SESSION = "alex"
# owner 開的 #status：主畫面只放狀態面板（打字不理、只認 / 指令），issue 和具名 session 的討論串都掛在它底下
HUB_CHANNEL = "status"
TZ_TAIPEI = ZoneInfo("Asia/Taipei")
# launchd 與 tmux 底下沒有 shell 的 PATH。
PATH = ":".join([
    str(Path.home() / ".bun" / "bin"), str(Path.home() / ".local" / "bin"),
    "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin",
])

# autofix 標籤（各專案 watcher 共用同一套）
LABEL_SENT = "autofix:sent"
LABEL_RUNNING = "autofix:running"
LABEL_DONE = "autofix:done"
LABEL_FAILED = "autofix:failed"

_SCRUBBERS = [
    (re.compile(r"\bU[0-9a-f]{32}\b"), "U…（LINE id 已遮）"),
    (re.compile(r"/u/[A-Za-z0-9_\-]{12,}"), "/u/…（token 已遮）"),
    (re.compile(r"postgres(?:ql)?://\S+"), "postgres://…（已遮）"),
    (re.compile(r"\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{20,}"), "（GitHub token 已遮）"),
    (re.compile(r"\b[MN][A-Za-z\d_-]{23,25}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,}"), "（Discord token 已遮）"),
]


def now_taipei() -> str:
    return datetime.now(TZ_TAIPEI).isoformat(timespec="seconds")


def scrub(text: str) -> str:
    for pattern, repl in _SCRUBBERS:
        text = pattern.sub(repl, text)
    return text


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# config.json 沒寫的就用這些。模型／effort 由 Discord 的 /model、/effort 改
DEFAULTS = {
    "alex_model": "opus",
    "alex_effort": "xhigh",
    "alex_context_window": 1_000_000,  # statusline 快照有寫的話用快照的（claude_state.context_window）
    # hubd 替 Alex 打 /compact（owner 2026-11-22，hubd.auto_compact_why）：都要 Alex 閒著、cache 還熱；0＝關掉那一條
    "alex_auto_compact_k": 100,         # 一個 task 做到 context 超過這麼多 k：做完就壓
    "alex_compact_before_cold_k": 60,   # cache 快冷了、context 有這麼多 k：先壓小（再小就不划算：壓縮本身的輸出比省下的貴）
    "plan_window_anchor": "",           # owner 的 5 小時額度窗每天這時候開（例 "09:30"，他的時區，owner_zone）；前 5 小時是安靜時段（quiet_until）；""＝關掉
    "plan_window_kick": False,          # 到 anchor 由 hub 送一則最小的 Haiku 替他開窗（hub/plan_kick.py）。會花用量，預設關
    "plan_window_tz": "",               # 不知道他在哪（mbp 沒回報過、也沒 /tz）時用的時區；""＝這台的本地時間
    "worker_model": "opus",
    "worker_effort": "high",
    "issue_handler": "worker",          # watcher 的 issue：worker＝開新 session；alex＝丟給 Alex
    "max_workers_per_day": 8,
    "worker_max_min": {"diagnose": 45, "fix": 150, "reply": 30},
    "max_feedback_per_day": 20,         # 用戶回饋的 reply worker 另外算，不佔 max_workers_per_day
    "max_feedback_per_user_per_day": 3,  # 同一位用戶一天最多幾則回饋開 worker（2026-11-20：擋一個人吃光額度）
    "auto_user_reply": False,           # 回饋意圖明確就自動回一則（owner 2026-11-11 授權）。預設關：殘餘風險（README）要他
                                        # 看過、/autoreply on 才開；關著＝reply worker 照樣查、擬稿，一律審稿卡
    "auto_user_reply_after_min": 10,    # 自動回覆的卡貼出去後等多久才送（中間 owner 可以按「先不要」）
    "worker_idle_notify_min": 15,
    "worker_idle_kill_min": 40,
    "patrol_min": 10,                   # 外部巡檢間隔（分鐘），0＝關掉
    "followup_idle_min": 10,            # 在 issue 討論串追問接回的 worker，閒這麼久就收起來
    "session_model": "opus",            # /session new 沒選模型時
    "session_effort": "high",
    "session_digest_hour": 10,          # 每天這個小時（台北）在 Alex 頻道列出還開著、沒設「一直開著」的 session；None＝關掉
    "merge_ci_wait_min": 25,            # 按了 Merge：CI 還在跑（含跟上 main 後重跑）最多等多久
    "deploy_wait_min": 12,              # merge 之後等部署（專案 merge.deploy_status 的 commit status）最多多久
    "auto_merge_after_min": 0,          # 附 Merge 按鈕後 owner 這麼久沒按（也沒按「先不要」）就自己 merge（例 10）；0＝關掉（預設：一定要按）
}



def config() -> dict:
    return load_json(CONFIG_FILE, {})


def setting(key: str):
    return config().get(key, DEFAULTS.get(key))


PLAN_WINDOW = timedelta(hours=5)       # 方案的額度窗：第一則開始算 5 小時
OWNER_TZ_FILE = STATE_DIR / "owner_tz.json"   # {"tz", "source": mbp|discord, "at", "mbp_tz"}
_TZ_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}")


def zone_named(name) -> ZoneInfo | None:
    """IANA 時區名（Asia/Taipei）→ ZoneInfo；不是合法的名字 None（不拿任意字串去讀檔）。"""
    name = str(name or "").strip()
    if not _TZ_NAME.fullmatch(name):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def owner_tz() -> dict:
    data = load_json(OWNER_TZ_FILE, {})
    return data if isinstance(data, dict) else {}


def owner_zone() -> ZoneInfo | None:
    """owner 現在在的時區（他會跨時區旅行，owner 2026-11-22）：mbp 開了「自動依位置設定時區」，換了就由
    mac/tz-push.sh 推過來；也可以 /tz 手動設。都沒有就 plan_window_tz；再沒有＝None（這台的本地時間）。"""
    return zone_named(owner_tz().get("tz")) or zone_named(setting("plan_window_tz"))


def local_zone() -> ZoneInfo | None:
    """這台的時區（/etc/localtime 指到的那個），要帶夏令時間規則：astimezone() 給的是固定偏移，
    切換那天算「前 5 小時」會差一小時（資安審查 2026-11-22）。"""
    try:
        return zone_named(os.readlink("/etc/localtime").split("/zoneinfo/")[-1])
    except OSError:
        return None


def owner_now() -> datetime:
    """owner 那裡現在幾點；不知道他在哪＝這台的時區。讀不到時區規則就給 naive 的本地時間
    （.timestamp() 照這台的規則換算，夏令時間一樣對）。"""
    zone = owner_zone() or local_zone()
    return datetime.now(zone) if zone else datetime.now()


def set_owner_tz(name: str, source: str) -> tuple[bool, dict]:
    """記下 owner 現在的時區，回傳 (有沒有換, 新內容)；名字不對 ValueError。
    source="mbp"：跟 mbp 上次回報的一樣就不動——/tz 手動設的不會被 mbp 定期重報蓋掉，mbp 真的換時區才跟上。"""
    name = str(name or "").strip()
    if zone_named(name) is None:
        raise ValueError(f"不認得的時區：{name}（要像 Asia/Taipei、America/Los_Angeles）")
    old = owner_tz()
    if source == "mbp" and old.get("mbp_tz") == name:
        return False, old
    new = {**old, "tz": name, "source": source, "at": now_taipei()}
    if source == "mbp":
        new["mbp_tz"] = name
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OWNER_TZ_FILE.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(OWNER_TZ_FILE)
    return old.get("tz") != name, new


def anchor_hm(anchor) -> tuple[int, int] | None:
    """"09:30" → (9, 30)；空的或寫壞 None。"""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(anchor or ""))
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return None
    return int(m[1]), int(m[2])


def quiet_until(now: datetime | None = None, anchor: str | None = None) -> datetime | None:
    """在安靜時段就回傳它結束的時間，不在就 None。純函式（有測試，now／anchor 給了就不讀設定）。

    安靜時段＝anchor 前 5 小時到 anchor（預設 04:30–09:30）。owner 每天 anchor 打第一則、開 5 小時額度窗
    （2026-11-22）：這段時間裡 hub 自己叫醒 Alex 會先開一個窗，他 9:30 那個就被擠歪。
    回饋、故障不受影響，任何時間都照常馬上查（hubd.ALWAYS_HANDLED，owner 2026-11-22：這最重要）。
    更早的不擋：那個窗在 anchor 前就結束，用的是本來閒著的額度——全擋到 9:30 反而跟他白天搶額度。
    時間用 owner 現在的時區（owner_now：他跨時區旅行時跟著他）；anchor 空的或寫壞＝關掉。
    「前 5 小時」照真的經過時間算（.timestamp()：照那個時區的規則換算），不是照時鐘相減：
    夏令時間切換那晚時鐘會跳一小時（資安審查 2026-11-22）。now 給 naive 的＝這台的本地時間（測試用）。"""
    anchor = setting("plan_window_anchor") if anchor is None else anchor
    hm = anchor_hm(anchor)
    if not hm:
        return None
    now = now or owner_now()
    for day in (0, 1):                 # anchor 在 05:00 以前時，安靜時段從前一天開始
        end = (now + timedelta(days=day)).replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        if 0 < end.timestamp() - now.timestamp() <= PLAN_WINDOW.total_seconds():
            return end
    return None


def set_config(key: str, value) -> None:
    data = config()
    data[key] = value
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(CONFIG_FILE)


def owner_discord_id() -> str:
    """Discord 白名單裡唯一的那個人。hubd 的每個指令都要對過這個 ID。"""
    allow = load_json(DISCORD_ACCESS, {}).get("allowFrom") or []
    return str(allow[0]) if len(allow) == 1 else ""


def tmux_session(name: str) -> str:
    """tmux 的 -t 預設做前綴比對：s-proj 不在時會比對到 s-proj-a1b2，訊息貼錯人、kill 錯人。= 才是完全相符。"""
    return f"={name}"


def tmux_pane(name: str) -> str:
    """同上，給 send-keys、capture-pane 這種要 pane 的指令（session 的目前 pane）。"""
    return f"={name}:"


def transcript_dir(cwd: Path) -> Path:
    """Claude Code 存對話紀錄的資料夾：cwd 裡英數以外的字元都換成 -（todo_app → todo-app）。"""
    return CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def alex_transcript() -> Path | None:
    files = sorted(transcript_dir(SESSION_DIR).glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
    return files[0] if files else None


ALEX_TRANSCRIPT_LIMIT = 50 * 1024 * 1024


def alex_transcript_oversized() -> bool:
    """對話檔太大就開新對話（bin/alex-session）：--continue 每次都要整份讀回來。現在約 0.6MB／天，大約三個月一次。"""
    path = alex_transcript()
    try:
        return bool(path) and path.stat().st_size > ALEX_TRANSCRIPT_LIMIT
    except OSError:
        return False


def transcript_usage(path: Path) -> dict | None:
    """讀一份對話紀錄：最後一次呼叫的 context 大小、整段累計的 token。

    context＝input＋cache_creation＋cache_read（最後一次呼叫送進去的量）；
    「未快取」＝input＋cache_creation。
    壓縮完、下一輪之前紀錄裡沒有新的 usage，只有一筆 compact_boundary（compactMetadata.postTokens）：
    那時 context 用 postTokens（以前會一直報壓縮前的 425k，hubd 自動壓縮就會再壓一次；2026-11-22）。"""
    last, total = None, {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0, "calls": 0}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        boundary = '"compact_boundary"' in line
        if '"usage"' not in line and not boundary:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if boundary and row.get("subtype") == "compact_boundary":
            post = (row.get("compactMetadata") or {}).get("postTokens")
            if isinstance(post, int) and post > 0:
                last = {"context": post, "uncached": post, "model": (last or {}).get("model", "")}
            continue
        msg = row.get("message") or {}
        usage = msg.get("usage")
        if msg.get("role") != "assistant" or not usage or msg.get("model") == "<synthetic>":
            continue                    # <synthetic>＝Claude Code 自己寫的錯誤訊息（沒登入、API 錯），usage 全是 0
        inp = int(usage.get("input_tokens") or 0)
        cw = int(usage.get("cache_creation_input_tokens") or 0)
        cr = int(usage.get("cache_read_input_tokens") or 0)
        total["input"] += inp
        total["cache_write"] += cw
        total["cache_read"] += cr
        total["output"] += int(usage.get("output_tokens") or 0)
        total["calls"] += 1
        last = {"context": inp + cw + cr, "uncached": inp + cw, "model": msg.get("model", "")}
    if last is None:
        return None
    return {**last, "total": total}


def fmt_k(n: int | float) -> str:
    return f"{n / 1000:.1f}k" if n < 100_000 else f"{n / 1000:.0f}k"


def projects() -> dict:
    """projects.json 統一成新格式（hub/projects.py 說明每個欄位）。"""
    from hub import projects as _projects
    return _projects.load()


def allowed_repos() -> set[str]:
    """有 issue 流程的 repo：claim_issue、start_worker、Merge 按鈕只認這些。"""
    from hub import projects as _projects
    return _projects.issue_repos()


def event_token() -> str:
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def run(argv: list[str], *, input_text: str | None = None, timeout: int = 60,
        cwd: Path | None = None) -> str:
    env = dict(os.environ, PATH=PATH)
    try:
        proc = subprocess.run(argv, input=input_text, capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout, env=env, cwd=cwd)
    except subprocess.TimeoutExpired as exc:     # gh 卡住：跟其他失敗一樣是 RuntimeError，呼叫的人才接得到
        raise RuntimeError(f"{' '.join(argv[:3])} 逾時（{timeout} 秒）") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(argv[:3])} 失敗：{proc.stderr.strip()[:400]}")
    return proc.stdout


def gh_issue(repo: str, number: int, timeout: int = 60) -> dict:
    return json.loads(run(["gh", "issue", "view", str(number), "-R", repo, "--json",
                           "number,title,body,comments,labels,url,state"], timeout=timeout))


def gh_set_labels(repo: str, number: int, *, add=(), remove=(), current: set[str] | None = None,
                  timeout: int = 60) -> None:
    args = ["gh", "issue", "edit", str(number), "-R", repo]
    for name in add:
        args += ["--add-label", name]
    for name in remove:
        # 拿掉不存在的標籤 GitHub 會回 404，所以只拿掉真的掛著的
        if current is None or name in current:
            args += ["--remove-label", name]
    if len(args) > 6:
        run(args, timeout=timeout)


def _discord_token() -> str:
    try:
        for line in DISCORD_ENV.read_text(encoding="utf-8").splitlines():
            if line.startswith("DISCORD_BOT_TOKEN="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


_UA = "DiscordBot (alex-hub, 0.1)"     # Discord 前面的 Cloudflare 會擋 Python 預設 UA


def discord_api(method: str, path: str, body: dict | None = None) -> dict | None:
    """bot 身分打 Discord REST（path 從 /channels/... 開始）。失敗回 None，成功回 JSON（204＝{}）。"""
    token = _discord_token()
    if not token:
        return None
    req = urllib.request.Request(
        f"https://discord.com/api/v10{path}", method=method,
        # 沒有 body 的 POST／PUT 也要送 Content-Length: 0，不然會被回 411
        data=(b"" if method in ("POST", "PUT", "PATCH") else None) if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json", "User-Agent": _UA})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            # 429＝發太快（session 一次回很長、切成 6 段以上）：照 Discord 說的秒數等一次再送，不然那幾段就丟了
            if exc.code != 429 or attempt:
                return None
            try:
                wait = float(json.loads(exc.read() or b"{}").get("retry_after") or 1)
            except (ValueError, AttributeError, OSError):
                wait = 1.0
            time.sleep(min(max(wait, 0.5), 10))
        except Exception:
            return None
    return None


def ping_owner_only() -> dict:
    """只有 <@owner> 會真的通知（owner 2026-11-11：「要我注意就 @我，不然會被洗掉」）；
    @everyone、@here、身分組、別人照舊不通知——session 講的話會原樣轉貼過來，不能讓它亂 @。"""
    owner = owner_discord_id()
    return {"parse": [], "users": [owner]} if owner else {"parse": []}


TAILSCALE_CANDIDATES = ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",   # Mac App Store／官網的 App
                        "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale")   # Homebrew 的 CLI


def tailscale_bin() -> str:
    """Tailscale 的 CLI：App 版優先，其次 Homebrew／PATH。都找不到就回 App 的路徑（呼叫會失敗＝身分查不到＝拒絕）。"""
    import shutil
    for path in (*TAILSCALE_CANDIDATES, shutil.which("tailscale", path=PATH)):
        if path and os.path.exists(path):
            return path
    return TAILSCALE_CANDIDATES[0]


def dashboard_url() -> str:
    """給人看的儀表板網址：config 的 dashboard_extra_binds 第一個（通常是這台的 Tailscale IP），沒設就是本機。"""
    binds = config().get("dashboard_extra_binds") or []
    host = str(binds[0]) if binds else "127.0.0.1"
    return f"http://{host}:{DASHBOARD_PORT}"


def owner_mention() -> str:
    owner = owner_discord_id()
    return f"<@{owner}> " if owner else ""


def headline_pings_owner(text: str) -> bool:
    """hub 自己組的訊息：第一行有 owner_mention() 才算要 @他（後面的內文可能是轉貼的，不算）。"""
    mention = owner_mention().strip()
    return bool(mention) and mention in (text.splitlines() or [""])[0]


def discord_post(text: str, channel_id: str | None = None, components: list | None = None,
                 ping_owner: bool = False, reply_to: str | None = None) -> str | None:
    """用 bot 身分發一則訊息（沒給頻道＝Alex 頻道），回傳訊息 id（失敗 None）。給「一定要送到」的
    通知用（報告貼好了、session 掛了）；平常的對話由 session 自己用 Discord plugin 的 reply。
    components＝按鈕列（hub/verdict.py 組的）；按下去由 hubd 的 on_interaction 接。"""
    channel_id = channel_id or config().get("notify_channel_id")
    if not channel_id:
        return None
    body = {"content": scrub(text)[:1990], "allowed_mentions": ping_owner_only() if ping_owner else {"parse": []}}
    if components:
        body["components"] = components
    if reply_to:                              # 掛在那則下面（不 @ 原作者）；那則不見了就照樣發
        body["message_reference"] = {"message_id": str(reply_to), "fail_if_not_exists": False}
        body["allowed_mentions"]["replied_user"] = False
    msg = discord_api("POST", f"/channels/{channel_id}/messages", body)
    return str(msg["id"]) if msg and msg.get("id") else None


def discord_edit(channel_id: str, message_id: str, *, text: str | None = None,
                 components: list | None = None) -> bool:
    """改一則 bot 發過的訊息（只改有給的欄位；components=[] 是拿掉按鈕）。"""
    body: dict = {"allowed_mentions": {"parse": []}}
    if text is not None:
        body["content"] = scrub(text)[:1990]
    if components is not None:
        body["components"] = components
    return discord_api("PATCH", f"/channels/{channel_id}/messages/{message_id}", body) is not None


def discord_channel_named(name: str) -> str | None:
    """伺服器裡叫這個名字的文字頻道（#status 是 owner 自己開的：bot 沒有開頻道的權限）。"""
    notify = config().get("notify_channel_id")
    here = discord_api("GET", f"/channels/{notify}") if notify else None
    if not here or not here.get("guild_id"):
        return None
    for ch in discord_api("GET", f"/guilds/{here['guild_id']}/channels") or []:
        if ch.get("type") == 0 and ch.get("name") == name:
            return str(ch["id"])
    return None


def discord_thread(parent_id: str, name: str, starter: str) -> str | None:
    """在 parent 頻道發 starter、從它開一個公開討論串，把 owner 拉進去（他才會收到通知）。回傳討論串 id。"""
    msg_id = discord_post(starter, parent_id)
    if not msg_id:
        return None
    thread = discord_api("POST", f"/channels/{parent_id}/messages/{msg_id}/threads",
                         {"name": name[:100], "auto_archive_duration": 10080})
    if not thread or not thread.get("id"):
        return None
    owner = owner_discord_id()
    if owner:
        discord_api("PUT", f"/channels/{thread['id']}/thread-members/{owner}")
    return str(thread["id"])


def discord_typing(channel_id: str) -> None:
    """「輸入中…」，維持 10 秒。失敗就算了。"""
    if channel_id:
        discord_api("POST", f"/channels/{channel_id}/typing")


def append_event(record: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(EVENTS_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def recent_events(limit: int = 50) -> list[dict]:
    try:
        lines = EVENTS_FILE.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
