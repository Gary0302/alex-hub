#!/usr/bin/env python3
"""watcher 開的 issue 做完之後怎麼收（owner 2026-12-03）。

以前 hub 只管到「貼報告、標 autofix:done／failed」，之後就沒人收：
- 面板一直掛著早就處理完的單（11-11 的 #445 掛到 12-03），「沒壞」跟「要修」都顯示「有報告」
- 討論串被藏起來以後，面板上的 <#討論串> 在 Discord 顯示成 unknown，點不開
- worker 沒報告就被收掉（逾時、停太久），GitHub 還是 autofix:running，要等 watcher 2 小時後才標 failed，
  留言還說「session 可能中途掛了」；這段時間 watcher 的佇列卡住（一次只交辦一張）

現在：
- 面板：照最後一份報告分「沒壞／要修／修好等 Merge／卡住」，每列都有 GitHub 連結，討論串只在還開著時附上。
  「沒壞」放 1 天、其他放 3 天（卡住 1 天）之後收成一行「N 張舊單等你決定」
- 每天 session_digest_hour 在 Alex 頻道 @owner 列出那些舊單，每張四顆按鈕：關掉／不再追／重跑／7 天後再問。
  只有他按了 hub 才動 GitHub（關單不是 merge、不是部署，但一樣是他決定）
- worker 沒報告就收掉：supervisor 當下把 GitHub 標成 autofix:failed，留言寫真正的原因
"""
from __future__ import annotations

import fcntl
import json
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common, projects, workers  # noqa: E402

DAY = 24 * 3600
SHOW_NO_ACTION_S = 1 * DAY       # 「沒壞」在面板上放多久
SHOW_REPORT_S = 3 * DAY          # 要修、修好等 Merge、有報告
SHOW_FAILED_S = 1 * DAY          # 卡住：該早點決定
SNOOZE_S = 7 * DAY
BUTTON_TTL_S = 3 * DAY           # 清單的按鈕放多久還能按（手動重開、標籤沒換的單，輪次分不出來）
DIGEST_MAX = 5                   # Discord 一則最多 5 列按鈕，一張單一列
UNREPORTED_WINDOW_S = DAY        # 只補標最近一天收掉的 worker（第一次上線不去翻舊帳）
THREAD_TTL_S = 300
LOCK_WAIT_S = 5                  # 補標等 claim 放鎖最多等多久（等不到下一分鐘再看）
LOCKED_GH_TIMEOUT_S = 20         # 拿著鎖時每個 gh 呼叫最多等多久：兩個加起來遠小於 claim 願意等的 CLAIM_LOCK_WAIT_S
CLAIM_LOCK_WAIT_S = 60
STATE_FILE_NAME = "issue_digest.json"

OUTCOME_STATE = {"no_action": ("沒壞", "ok"), "diagnosed": ("要修，等你 /fix", "warn"),
                 "fixed": ("修好了，等你按 Merge", "warn"), "failed": ("卡住", "bad")}
ACTIONS = {"close": ("關掉", 3), "drop": ("不再追", 2), "rerun": ("重跑", 2), "snooze": ("7 天後再問", 2)}
BUTTON_RE = re.compile(r"hub:iss:(close|drop|rerun|snooze):([A-Za-z0-9_-]+):(\d+):([df]\d+)")

_thread_cache: dict[str, tuple[float, bool]] = {}


def state_file() -> Path:
    return common.STATE_DIR / STATE_FILE_NAME


@contextmanager
def issue_lock(repo: str, number: int, wait_s: float):
    """每張單一把檔案鎖：claim_issue（標 running）跟補標 failed 不能交錯（資安審查第 2 輪 S2）。
    拿到 → yield True；等 wait_s 還拿不到 → yield False（呼叫端決定要不要照做）。不用 workers.json 的大鎖：
    裡面要打 gh，reply worker 的 hook 等不了那麼久。"""
    folder = common.STATE_DIR / "issue-locks"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (re.sub(r"[^A-Za-z0-9_.-]", "_", repo) + f"-{int(number)}.lock")
    with open(path, "w") as fh:
        end = time.monotonic() + max(0.0, wait_s)
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    yield False
                    return
                time.sleep(0.1)
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# 一張單現在是什麼狀態（純函式，有測試）
# ---------------------------------------------------------------------------

def _labels(row: dict) -> set[str]:
    return {lab.get("name", "") for lab in row.get("labels") or []}


def _iso(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() if value else None
    except ValueError:
        return None


def latest_worker(reg: dict, repo: str, number: int) -> dict | None:
    rows = [w for w in reg.values() if w.get("repo") == repo and w.get("issue") == number
            and workers.kind(w) == "issue"]
    return max(rows, key=lambda w: w.get("started_at", 0)) if rows else None


def classify(row: dict, worker: dict | None, now: float) -> dict:
    """GitHub 的一列（number、labels、url、updatedAt）＋hub 記的最後一個 worker → 面板要的樣子。
    since＝從什麼時候開始算「放著沒動」：hub 記得報告時間就用它（GitHub 的 updatedAt 會被「還在發生」的留言刷新）。"""
    labels = _labels(row)
    outcome = (worker or {}).get("outcome") if (worker or {}).get("reported_at") else None
    since = ((worker or {}).get("reported_at") or (worker or {}).get("ended_at")
             or _iso(row.get("updatedAt")) or now)
    if common.LABEL_RUNNING in labels:
        state, level, keep_s = "處理中", "busy", None
    elif common.LABEL_SENT in labels:
        state, level, keep_s = "排隊", "off", None
    elif common.LABEL_FAILED in labels:
        state, level, keep_s = "卡住", "bad", SHOW_FAILED_S
    elif common.LABEL_DONE in labels:
        state, level = OUTCOME_STATE.get(outcome or "", ("有報告", "warn"))
        keep_s = SHOW_NO_ACTION_S if outcome == "no_action" else SHOW_REPORT_S
    else:
        state, level, keep_s = "排隊", "off", None
    return {"number": int(row["number"]), "url": str(row.get("url") or ""), "state": state, "level": level,
            "since": float(since), "old": keep_s is not None and now - float(since) > keep_s,
            "decide": keep_s is not None, "round": round_key(labels, worker)}


def round_key(labels: set[str], worker: dict | None) -> str:
    """這張單現在是哪一輪：done／failed＋最後一個 worker 的開始時間。清單的按鈕綁這個，
    之後單被重開、重查、換了標籤，舊按鈕就不動它（資安審查第 1 輪：舊清單的「不再追」不能關掉新一輪的單）。"""
    code = "f" if common.LABEL_FAILED in labels else "d" if common.LABEL_DONE in labels else ""
    w = worker or {}
    # 開始、接回、報告、收掉任何一個變了都算新的一輪（同一個 worker 被接回、重新報告也要擋，資安審查第 2 輪）
    stamp = max(float(w.get(k) or 0) for k in ("started_at", "resumed_at", "reported_at", "ended_at"))
    return f"{code}{int(stamp)}" if code else ""


def due_for_digest(items: list[dict], snoozed: dict, busy: set[int], now: float) -> list[dict]:
    """每天清單要列的：放太久的報告或卡住的單，沒按過「7 天後再問」（或已經到期），也沒有 worker 正在做。放最久的在前。"""
    rows = [i for i in items if i["old"] and i["number"] not in busy
            and float(snoozed.get(str(i["number"])) or 0) <= now]
    return sorted(rows, key=lambda i: i["since"])


# ---------------------------------------------------------------------------
# 面板
# ---------------------------------------------------------------------------

def thread_open(thread_id: str | None, now: float | None = None, fetch: bool = True) -> bool:
    """討論串還在側欄（沒被藏起來）才值得連：藏起來的 <#id> 在 Discord 顯示成 unknown。查不到＝當作沒開（GitHub 連結一定有）。"""
    if not thread_id:
        return False
    now = time.time() if now is None else now
    hit = _thread_cache.get(str(thread_id))
    if hit and now - hit[0] < THREAD_TTL_S:
        return hit[1]
    if not fetch:                 # 這輪查夠了：先不附，下一輪再查（面板不能被 Discord 拖住）
        return hit[1] if hit else False
    info = common.discord_api("GET", f"/channels/{thread_id}")
    meta = info.get("thread_metadata") if isinstance(info, dict) else None
    ok = isinstance(meta, dict) and not meta.get("archived")
    _thread_cache[str(thread_id)] = (time.time(), ok)        # 從查完算：慢的查詢不會一查完就過期
    return ok


def thread_cached(thread_id: str, now: float) -> bool:
    hit = _thread_cache.get(str(thread_id))
    return bool(hit) and now - hit[0] < THREAD_TTL_S


def panel(rows: list[dict], repo: str, reg: dict, now: float) -> list[dict]:
    """面板上一個專案的 issue 清單（純函式，討論串開不開由 thread_open 查）。"""
    out = []
    for row in sorted(rows, key=lambda r: r["number"]):
        item = classify(row, latest_worker(reg, repo, int(row["number"])), now)
        item["thread"] = workers.issue_thread(reg, repo, item["number"])
        out.append(item)
    return out


def link(item: dict) -> str:
    return f"[#{item['number']}]({item['url']})" if item.get("url") else f"#{item['number']}"


# ---------------------------------------------------------------------------
# 每天的清單＋按鈕
# ---------------------------------------------------------------------------

def _ago(seconds: float) -> str:
    days = seconds / DAY
    return f"{days:.0f} 天" if days >= 1 else f"{seconds / 3600:.0f} 小時"


def digest(project: str, name: str, items: list[dict], now: float, mention: str = "") -> tuple[str, list] | None:
    """純函式（有測試）。沒有要列的 → None（不發）。"""
    if not items:
        return None
    shown = items[:DIGEST_MAX]
    head = f"{mention} " if mention else ""
    out = [f"{head}**{name} 還開著的舊單**（{len(items)} 張）：處理完很久了，要關嗎？"]
    for i in shown:
        out.append(f"• {link(i)} {i['state']} · 放了 {_ago(now - i['since'])}")
    if len(items) > len(shown):
        out.append(f"…還有 {len(items) - len(shown)} 張，明天再列")
    out.append("-# 關掉＝同樣的故障再出現會重開、重查 · 不再追＝同樣的故障以後不開單（告警照樣會到後台）"
               " · 重跑＝重新交給 worker 查 · 7 天後再問")
    return "\n".join(out), buttons(project, [(i["number"], i["round"]) for i in shown])


def buttons(project: str, picks: list[tuple[int, str]]) -> list:
    return [{"type": 1, "components": [
        {"type": 2, "style": style, "custom_id": f"hub:iss:{action}:{project}:{n}:{rnd}", "label": f"#{n} {label}"}
        for action, (label, style) in ACTIONS.items()]} for n, rnd in picks[:DIGEST_MAX]]


def parse_button(custom_id: str) -> tuple[str, str, int, str] | None:
    m = BUTTON_RE.fullmatch(custom_id or "")
    return (m.group(1), m.group(2), int(m.group(3)), m.group(4)) if m else None


def buttons_after(custom_ids: list[str], project: str, number: int) -> list:
    """按過一張之後剩下的按鈕：那張的四顆都拿掉。"""
    left: list[tuple[int, str]] = []
    for p in map(parse_button, custom_ids):
        if p and p[1] == project and p[2] != number and (p[2], p[3]) not in left:
            left.append((p[2], p[3]))
    return buttons(project, left)


def _snoozed() -> dict:
    data = common.load_json(state_file(), {})
    return data if isinstance(data, dict) else {}


def _save_snoozed(data: dict, now: float) -> None:
    data = {k: v for k, v in data.items() if float(v or 0) > now}       # 到期的順手清掉
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = state_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(state_file())


def snoozed_for(repo: str) -> dict:
    return {k.split("#", 1)[1]: v for k, v in _snoozed().items() if k.startswith(f"{repo}#")}


def act(project: str, number: int, action: str, rnd: str, now: float | None = None) -> str:
    """owner 按了清單上的按鈕。回傳一行結果（寫回那則訊息）。rnd＝發清單時那張單是哪一輪（round_key）。"""
    now = time.time() if now is None else now
    proj = projects.having("issues").get(project) or {}
    repo = proj.get("repo")
    if not repo or action not in ACTIONS:
        return f"不認得 `{project}` 的 #{number}"
    issue = common.gh_issue(repo, number)
    if issue.get("state") != "OPEN":
        return f"#{number} 已經關了，沒動"
    labels = {lab["name"] for lab in issue.get("labels") or []}
    if labels & {common.LABEL_SENT, common.LABEL_RUNNING}:
        return f"#{number} 現在有 worker 在處理，沒動"
    if round_key(labels, latest_worker(workers.load(), repo, number)) != rnd:
        return f"#{number} 清單發出後又有新動靜（重開、重查或換了狀態），沒動；看最新的報告再決定"
    if action == "snooze":
        data = _snoozed()
        data[f"{repo}#{number}"] = now + SNOOZE_S
        _save_snoozed(data, now)
        return f"#{number} 7 天後再問"
    if action == "rerun":
        common.gh_set_labels(repo, number, remove=[common.LABEL_DONE, common.LABEL_FAILED], current=labels)
        common.run(["gh", "issue", "comment", str(number), "-R", repo, "--body",
                    "owner 在 Discord 按了「重跑」：拿掉狀態標籤，watcher 下一輪會重新交辦。"])
        return f"#{number} 重新排隊了（watcher 下一輪交辦）"
    reason, note = (("completed", "同一個指紋之後再出現，watcher 會重開") if action == "close"
                    else ("not planned", "同一個指紋以後不會再開單；要恢復就重開這張、再關成 completed"))
    common.run(["gh", "issue", "close", str(number), "-R", repo, "--reason", reason,
                "--comment", f"owner 在 Discord 按了「{ACTIONS[action][0]}」。{note}。"])
    return f"#{number} {'關掉了' if action == 'close' else '關成不再追'}"


def send_digest(now: float) -> bool:
    """supervisor 每天呼叫一次：每個有 issue 流程的專案各發一則（沒有舊單就不發）。發了任何一則回傳 True。"""
    sent_any = False
    reg = workers.load()
    owner = common.owner_discord_id()
    for key, proj in projects.having("issues").items():
        repo = proj.get("repo")
        if not repo:
            continue
        rows = open_issues(repo)
        if rows is None:
            continue
        items = panel(rows, repo, reg, now)
        busy = {int(w["issue"]) for w in reg.values() if w.get("state") == workers.RUNNING
                and w.get("repo") == repo and workers.kind(w) == "issue"}
        built = digest(key, proj.get("name", key), due_for_digest(items, snoozed_for(repo), busy, now), now,
                       f"<@{owner}>" if owner else "")
        if built and common.discord_post(built[0], components=built[1], ping_owner=True):
            sent_any = True
    return sent_any


def open_issues(repo: str) -> list | None:
    try:
        return json.loads(common.run(["gh", "issue", "list", "-R", repo, "--label", projects.issue_label(repo),
                                      "--state", "open", "--json", "number,labels,url,updatedAt",
                                      "--limit", "50"], timeout=20))
    except Exception:  # noqa: BLE001 — 讀不到：面板顯示讀不到、清單明天再發
        return None


# ---------------------------------------------------------------------------
# worker 沒報告就收掉 → GitHub 當下標 failed
# ---------------------------------------------------------------------------

def unreported(reg: dict, now: float) -> list[dict]:
    """純函式（有測試）：最近收掉、沒報告、還沒補標過的 issue worker。同一張單有別的 worker 在跑就不碰。"""
    out = []
    for w in reg.values():
        if (workers.kind(w) != "issue" or w.get("state") not in workers.END_WHAT
                or w.get("label_synced") == w.get("ended_at")        # 同步過的是這一輪（接回再收掉＝新的一輪，要重看）
                or now - float(w.get("ended_at") or 0) > UNREPORTED_WINDOW_S or newer_round(reg, w)):
            continue
        out.append(w)
    return out


def newer_round(reg: dict, w: dict) -> bool:
    """同一張單有別的 worker 在跑，或在這個收掉之後才開的：GitHub 上的 running 可能是新一輪的，不能動。"""
    for other in reg.values():
        if (other.get("name") != w.get("name") and other.get("repo") == w.get("repo")
                and other.get("issue") == w.get("issue") and workers.kind(other) == "issue"
                and (other.get("state") == workers.RUNNING
                     or float(other.get("started_at") or 0) >= float(w.get("ended_at") or 0))):
            return True
    return w.get("state") == workers.RUNNING


def mark_unreported_failed(now: float | None = None) -> list[str]:
    """supervisor 每分鐘（reap 之後）：GitHub 上還掛 autofix:running 的才改，其他（owner 已經關了、別人改過）不動。
    gh 失敗就下一分鐘再試；一直不行 watcher 的逾時還會接住。回傳 log 用的字。"""
    now = time.time() if now is None else now
    done, logs = [], []
    for w in unreported(workers.load(), now):
        repo, number = w["repo"], int(w["issue"])
        if repo not in projects.issue_repos():
            done.append((w["name"], w.get("ended_at")))
            continue
        try:
            with issue_lock(repo, number, wait_s=LOCK_WAIT_S) as locked:
                if not locked:            # claim 正在做：下一分鐘再看
                    continue
                # 鎖裡重讀登記和 GitHub：claim_issue 也拿這把鎖，所以這段時間不會有新的一輪標上 running
                fresh = workers.load()
                if newer_round(fresh, fresh.get(w["name"]) or w):
                    continue
                issue = common.gh_issue(repo, number, timeout=LOCKED_GH_TIMEOUT_S)
                labels = {lab["name"] for lab in issue.get("labels") or []}
                flipped = issue.get("state") == "OPEN" and common.LABEL_RUNNING in labels
                if flipped:
                    common.gh_set_labels(repo, number, add=[common.LABEL_FAILED],
                                         remove=[common.LABEL_SENT, common.LABEL_RUNNING, common.LABEL_DONE],
                                         current=labels, timeout=LOCKED_GH_TIMEOUT_S)
            if flipped:
                logs.append(f"{repo}#{number} 的 worker `{w['name']}` 沒報告就收掉，GitHub 標成 failed")
                try:
                    common.run(["gh", "issue", "comment", str(number), "-R", repo, "--body",
                                f"⚠️ worker `{w['name']}`（{w.get('mode')}）{workers.END_WHAT[w['state']]}，沒有貼報告，"
                                f"hub 標成 `{common.LABEL_FAILED}`。在 Discord 這張單的討論串講話會接回它；"
                                f"拿掉 `{common.LABEL_FAILED}` 會重新排隊。"])
                except Exception as exc:  # noqa: BLE001
                    logs.append(f"{repo}#{number} 的說明留言沒留成：{type(exc).__name__}")
            done.append((w["name"], w.get("ended_at")))
        except Exception as exc:  # noqa: BLE001
            logs.append(f"{repo}#{number} 標 failed 失敗（下一分鐘再試）：{type(exc).__name__}: {str(exc)[:150]}")
    if done:
        with workers._registry() as reg:
            for name, ended in done:      # 只記在同一輪上：這段時間被接回、又收掉的不算同步過
                if name in reg and reg[name].get("ended_at") == ended:
                    reg[name]["label_synced"] = ended
    return logs
