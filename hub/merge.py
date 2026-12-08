"""owner 在 Discord 按「Merge 並部署」→ hub 檢查、（需要時）跟上 main、merge、刪分支、看部署。

為什麼是 hub 做、不是 worker：worker／Alex 是 LLM，deny 規則擋著 `gh pr merge`，這裡不放寬。
merge 只會從這支程式、只在 owner 本人按了按鈕之後發生；按鈕綁住 worker 報告當下的 head commit
（報告之後分支又被推過＝owner 沒看過的東西，不 merge）。

一次按鈕（run）：
  1. gh pr view：要 OPEN、base main、autofix/ 分支、不是 draft、head 還是按鈕綁的那個 commit、沒有衝突
  2. 落後 main（compare API 的 behind_by）→ `gh pr update-branch`（GitHub 用 merge 把 main 合進來，不 rebase），
     綁定改成這個新 head（hub 自己做的 commit），等 CI 重跑；最多跟 3 次
  3. CI 每一項都跑完而且都過才往下；任何一項沒過 → 停，不 merge
  4. `gh pr merge --merge --match-head-commit <綁定的 sha>`（中途 head 被動過，GitHub 會拒絕）
  5. 再查一次、確認 MERGED 才刪分支（批在一起曾毀掉一個 PR）
  6. 看 merge commit 上部署的 commit status（projects.json 的 merge.deploy_status，例如 Vercel）：
     success／failure／Ignored Build Step，最多等 deploy_wait_min；專案沒寫 deploy_status 就不等
GitHub 的 branch protection（verify 必過、要跟上 main、admin 也擋）是最後一道：這裡漏了它也會拒絕。

自動 merge（owner 11/2：「我 10 分鐘沒回就讓它自己 merge」）——~/.config/alex-hub/merges.json，一個 PR 一筆：
    pending  報告附了 Merge 按鈕、Discord 確定發出去了（發不出去就不倒數：沒通知到 owner 不准自己 merge）
    held     owner 按了「先不要」：不會自己 merge，owner 按 Merge 照樣可以
    running  正在 merge（owner 按的 how=manual／倒數到了 how=auto）；同一個 PR 不會跑兩次
    done     跑完（result＝merged／done／stop／retry）。retry 不會自己再試，按鈕回來等 owner
倒數到了由 hubd 的迴圈（take_due）接手，跑的是同一個 run()，檢查一樣、一個都不少。
"""
from __future__ import annotations

import fcntl
import json
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable

from hub import common, verdict

PR_FIELDS = ("number,state,isDraft,baseRefName,headRefName,headRefOid,mergeable,"
             "statusCheckRollup,url,title,mergeCommit")
POLL_S = 20
MAX_UPDATES = 3
PENDING_FILE = common.STATE_DIR / "merges.json"
PENDING_LOCK = common.STATE_DIR / "merges.lock"
GH_RETRIES = 3               # gh 連續失敗幾次才放棄（每次隔 POLL_S）
STALE_RUNNING_S = 3600       # running 超過一小時＝hubd 半路掛了；owner 再按可以重跑（自動的不會）
KEEP_DONE_S = 7 * 86400


@dataclass
class Result:
    state: str            # merged／done／stop（按鈕拿掉）／retry（按鈕留著、綁 head）
    why: str = ""
    merge_sha: str = ""
    deploy: str = ""      # success／failure／ignored／unknown
    head: str = ""        # retry 時按鈕要綁的 sha（跟過 main 就是新的）

    def headline(self, pr: int) -> str:
        return verdict.after_merge(self.state, pr, self.why, self.merge_sha, self.deploy)


def pr_view(repo: str, pr: int) -> dict:
    return json.loads(common.run(["gh", "pr", "view", str(pr), "-R", repo, "--json", PR_FIELDS]))


def behind_by(repo: str, head: str) -> int:
    out = common.run(["gh", "api", f"repos/{repo}/compare/main...{head}", "--jq", ".behind_by"])
    return int(out.strip() or 0)


def vercel_status(repo: str, sha: str, context: str = "Vercel") -> tuple[str, str]:
    """merge commit 上部署的 commit status（context 例如 Vercel）→ (state, description)；還沒有就是 ("", "")。"""
    data = json.loads(common.run(["gh", "api", f"repos/{repo}/commits/{sha}/status"]))
    st = next((s for s in data.get("statuses") or [] if s.get("context") == context), {})
    return st.get("state") or "", st.get("description") or ""


def decide(pr: dict, bound: str, behind: int, prefix: str = verdict.BRANCH_PREFIX) -> tuple[str, str]:
    """純函式（有測試）→ (ok｜update｜wait｜stop｜done, 給 owner 的原因)。"""
    n = pr.get("number")
    if pr.get("state") == "MERGED":
        sha = ((pr.get("mergeCommit") or {}).get("oid") or "")[:7]
        return "done", f"PR #{n} 已經 merge 過了" + (f"（{sha}）" if sha else "")
    if pr.get("state") != "OPEN":
        return "stop", f"PR #{n} 已經被關掉了"
    if pr.get("baseRefName") != "main":
        return "stop", f"PR #{n} 不是要進 main 的"
    branch = str(pr.get("headRefName") or "")
    if not branch.startswith(prefix):
        return "stop", f"只 merge worker 開的 {prefix} 分支（這個是 `{branch}`）"
    if pr.get("isDraft"):
        return "stop", f"PR #{n} 還是 draft"
    head = str(pr.get("headRefOid") or "")
    if head != bound:
        return "stop", (f"報告之後分支又有新的 commit（{bound[:7]} → {head[:7]}），不是你看過的那版。"
                        "等 worker 重新報告，按新的按鈕")
    if pr.get("mergeable") == "CONFLICTING":
        return "stop", "跟 main 有衝突。在這個討論串講「跟上 main」，worker 會接回來處理"
    if behind > 0:
        return "update", f"分支落後 main {behind} 個 commit"
    ci, failed = verdict.ci_state(pr.get("statusCheckRollup") or [])
    if ci == "fail":
        return "stop", f"CI 沒過：{', '.join(failed)}"
    if ci in ("pending", "none"):
        return "wait", "CI 還在跑"
    if pr.get("mergeable") == "UNKNOWN":
        return "wait", "GitHub 還在算能不能 merge"
    return "ok", ""


def deploy_state(state: str, desc: str) -> str | None:
    """純函式（有測試）：Vercel commit status → success／failure／ignored，還在跑（或還沒出現）＝None。"""
    if "Ignored" in (desc or ""):
        return "ignored"
    if state == "success":
        return "success"
    if state in ("failure", "error"):
        return "failure"
    return None


def _wait_new_head(repo: str, pr: int, old: str, sleep: Callable) -> str:
    for _ in range(12):
        sleep(5)
        try:
            head = pr_view(repo, pr).get("headRefOid") or ""
        except (RuntimeError, ValueError):
            continue
        if head and head != old:
            return head
    return ""


def wait_deploy(repo: str, sha: str, *, sleep: Callable = time.sleep, now: Callable = time.time) -> str:
    """none＝這個專案沒登記部署（不等）。"""
    from hub import projects
    context = projects.deploy_status(repo)
    if not context:
        return "none"
    limit = now() + int(common.setting("deploy_wait_min")) * 60
    while True:
        try:
            got = deploy_state(*vercel_status(repo, sha, context))
        except RuntimeError:
            got = None
        if got:
            return got
        if now() > limit:
            return "unknown"
        sleep(POLL_S)


def delete_branch(repo: str, branch: str) -> str:
    try:
        common.run(["gh", "api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}"])
        return "，分支刪了"
    except RuntimeError as exc:
        if "Reference does not exist" in str(exc):
            return ""
        return f"（分支沒刪掉：{str(exc)[:120]}）"


def run(repo: str, pr: int, bound: str, say: Callable[[str], object], *,
        sleep: Callable = time.sleep, now: Callable = time.time) -> Result:
    """owner 按了一次 Merge。say＝把進度貼回討論串。途中任何例外都回 retry，按鈕綁「現在的」head
    （跟過 main 之後是新的那個；以前由 hubd 接住、綁回最早的 sha，之後怎麼按都是「分支又有新的 commit」）。"""
    cur = {"bound": bound}
    try:
        return _run(repo, pr, cur, say, sleep=sleep, now=now)
    except Exception as exc:  # noqa: BLE001
        return Result("retry", f"途中出錯（{type(exc).__name__}: {str(exc)[:200]}）", head=cur["bound"])


def rebind(repo: str, pr: int, sha: str) -> None:
    """merge 途中跟過 main、head 換了：記下來（hubd 半路重開時放回去的按鈕要綁新的）。"""
    if not PENDING_FILE.exists():
        return
    with _pending() as reg:
        entry = reg.get(pending_key(repo, pr))
        if entry and entry.get("state") == "running":
            entry["sha"] = sha


def _run(repo: str, pr: int, cur: dict, say: Callable[[str], object], *,
         sleep: Callable = time.sleep, now: Callable = time.time) -> Result:
    from hub import projects
    bound = cur["bound"]
    prefix = projects.branch_prefix(repo)
    limit = now() + int(common.setting("merge_ci_wait_min")) * 60
    updates, said_wait, gh_fails = 0, False, 0
    while True:
        try:
            info = pr_view(repo, pr)
            head = str(info.get("headRefOid") or "")
            behind = behind_by(repo, head) if info.get("state") == "OPEN" and head == bound else 0
            gh_fails = 0
        except (RuntimeError, ValueError) as exc:
            # GitHub 一下 502／逾時：等一下再看。以前直接丟出去，跟過 main 之後留下的按鈕綁舊的 sha，永遠按不成（2026-11-20 審查）
            gh_fails += 1
            if gh_fails >= GH_RETRIES:
                return Result("retry", f"GitHub 連續 {gh_fails} 次查不到 PR 狀態（{str(exc)[:120]}），等一下再按", head=bound)
            sleep(POLL_S)
            continue
        action, why = decide(info, bound, behind, prefix)
        if action == "done":
            return Result("done", why)
        if action == "stop":
            return Result("stop", why)
        if action == "ok":
            break
        if action == "update":
            if updates >= MAX_UPDATES:
                return Result("retry", f"main 一直在動，跟了 {MAX_UPDATES} 次還是落後，等一下再按", head=bound)
            common.run(["gh", "pr", "update-branch", str(pr), "-R", repo], timeout=120)
            updates += 1
            new = _wait_new_head(repo, pr, bound, sleep)
            if not new:
                return Result("retry", "幫分支跟上 main 之後一分鐘都沒看到新的 commit", head=bound)
            say(f"-# 分支落後 main {behind} 個 commit，已經把 main 合進來（{new[:7]}），等 CI 重跑（約 3 分鐘）")
            bound, said_wait = new, True
            cur["bound"] = new
            rebind(repo, pr, new)
            continue
        if now() > limit:                               # wait
            return Result("retry", f"等了 {common.setting('merge_ci_wait_min')} 分鐘 {why}", head=bound)
        if not said_wait:
            say(f"-# {why}，跑完就 merge")
            said_wait = True
        sleep(POLL_S)

    try:
        common.run(["gh", "pr", "merge", str(pr), "-R", repo, "--merge", "--match-head-commit", bound],
                   timeout=120)
    except RuntimeError as exc:
        return Result("retry", f"GitHub 不讓 merge：{str(exc)[:300]}", head=bound)
    info: dict = {}
    for _ in range(6):
        try:
            info = pr_view(repo, pr)
        except (RuntimeError, ValueError):
            info = {}
        if info.get("state") == "MERGED":
            break
        sleep(5)
    if info.get("state") != "MERGED":
        return Result("retry", "送出 merge 了，但 GitHub 還沒顯示 MERGED，分支先不刪；去 GitHub 看一下", head=bound)
    sha = str((info.get("mergeCommit") or {}).get("oid") or "")
    note = delete_branch(repo, str(info.get("headRefName") or ""))
    context = projects.deploy_status(repo)
    say(f"-# ✅ 已 merge（{sha[:7]}）{note}" + (f"，等 {context} 部署…" if context else ""))
    return Result("merged", merge_sha=sha, deploy=wait_deploy(repo, sha, sleep=sleep, now=now))


# ---------------------------------------------------------------------------
# 自動 merge 的倒數（merges.json）
# ---------------------------------------------------------------------------

def pending_key(repo: str, pr: int) -> str:
    return f"{repo}#{int(pr)}"


@contextmanager
def _pending():
    """讀改寫 merges.json（檔案鎖：worker 的 event_channel 寫、hubd 的按鈕和迴圈改）。"""
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(PENDING_LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = common.load_json(PENDING_FILE, {})
        yield data
        tmp = PENDING_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(PENDING_FILE)


def _running(entry: dict | None, now: float) -> bool:
    return bool(entry) and entry.get("state") == "running" and now - entry.get("started_at", 0) < STALE_RUNNING_S


def add_pending(*, project: str, repo: str, pr: int, sha: str, channel: str, message_id: str,
                content: str, now: float, after_min: int, issue: int | None = None) -> tuple[dict | None, dict | None]:
    """報告發出去了、附了 Merge 按鈕：開始倒數。回傳 (新的一筆, 被蓋掉的舊報告)。
    同一個 PR 的新報告蓋掉舊的（新的 head、新的訊息）——舊訊息的按鈕由呼叫的人拿掉；正在 merge 的不動（(None, None)）。"""
    entry = {"project": project, "repo": repo, "pr": int(pr), "sha": sha, "channel": str(channel),
             "message_id": str(message_id), "content": content, "posted_at": now,
             "deadline": now + after_min * 60, "state": "pending", **({"issue": int(issue)} if issue else {})}
    with _pending() as reg:
        for k in [k for k, e in reg.items() if e.get("state") == "done" and now - e.get("ended_at", now) > KEEP_DONE_S]:
            del reg[k]
        key = pending_key(repo, pr)
        old = reg.get(key)
        if _running(old, now):
            return None, None
        reg[key] = entry
    replaced = old if old and old.get("state") in ("pending", "held") and old.get("message_id") != entry["message_id"] else None
    return dict(entry), replaced


def supersede(repo: str, *, pr: int | None, issue: int | None, keep_message_id, now: float) -> list[dict]:
    """新的報告出來了：同一個 PR、或同一張 issue 的別的 PR，還在倒數／按了先不要的舊報告一律作廢，回傳它們
    （呼叫的人拿掉舊卡片的按鈕）。以前只有新報告也能 merge 才會蓋掉舊的：worker 重新報告「沒修好」，
    舊的倒數照樣跑完自己 merge（2026-11-20 審查）。正在 merge 的不動。"""
    out = []
    if not PENDING_FILE.exists():            # 從來沒倒數過：不要為了「沒事」建檔
        return out
    with _pending() as reg:
        for entry in reg.values():
            if entry.get("repo") != repo or entry.get("state") not in ("pending", "held"):
                continue
            if keep_message_id and str(entry.get("message_id")) == str(keep_message_id):
                continue
            same_pr = pr is not None and int(entry.get("pr") or -1) == int(pr)
            same_issue = issue is not None and entry.get("issue") == int(issue)
            if same_pr or same_issue:
                entry.update(state="done", result="superseded", ended_at=now)
                out.append(dict(entry))
    return out


def interrupted(now: float) -> list[dict]:
    """hubd 剛開起來：還寫著 running 的都是上一個 hubd 跑到一半的（/reload、當掉）。改成 interrupted 並回傳，
    hubd 把按鈕放回來、@owner 去 GitHub 看做到哪。以前卡在灰掉的「merge 中…」、面板一直寫按鈕還在。"""
    out = []
    if not PENDING_FILE.exists():
        return out
    with _pending() as reg:
        for entry in reg.values():
            if entry.get("state") == "running":
                entry.update(state="done", result="interrupted", ended_at=now)
                out.append(dict(entry))
    return out


def start_manual(repo: str, pr: int, sha: str, now: float, **card) -> str:
    """owner 按了 Merge → "ok"（開始跑）／"running"（已經在跑）／"stale"（舊報告的按鈕：
    這個 PR 有更新的報告在倒數或被按了先不要，舊按鈕不准動到它）。"""
    with _pending() as reg:
        key = pending_key(repo, pr)
        entry = reg.get(key)
        if _running(entry, now):
            return "running"
        if entry and entry.get("state") in ("pending", "held") and entry.get("sha") != sha:
            return "stale"
        if entry and entry.get("result") == "superseded" and (
                str(card.get("message_id") or "") == str(entry.get("message_id"))
                if card.get("message_id") else entry.get("sha") == sha):
            return "stale"               # 作廢的舊卡片（按鈕沒拿掉成功）：不准拿舊報告 merge
        entry = reg.setdefault(key, {"repo": repo, "pr": int(pr)})
        # 卡片在哪也記下來（自動 merge 關著時這裡是第一次登記）：hubd 半路重開才放得回按鈕
        entry.update(state="running", how="manual", started_at=now, sha=sha, **{k: v for k, v in card.items() if v})
    return "ok"


def hold(repo: str, pr: int, sha: str, now: float) -> str:
    """owner 按了「先不要」→ "held"；不是倒數中就回現在的狀態（running／done／held／none），舊按鈕回 "stale"。"""
    with _pending() as reg:
        entry = reg.get(pending_key(repo, pr))
        if not entry:
            return "none"
        if entry.get("sha") != sha:
            return "stale"
        if entry.get("state") != "pending":
            return str(entry.get("state"))
        entry.update(state="held", held_at=now)
    return "held"


def take_due(now: float) -> list[dict]:
    """倒數到了的：改成 running（how=auto）並回傳，hubd 接著跑 run()。一筆只會被拿走一次。"""
    out = []
    with _pending() as reg:
        for entry in reg.values():
            if entry.get("state") == "pending" and entry.get("deadline", float("inf")) <= now:
                entry.update(state="running", how="auto", started_at=now)
                out.append(dict(entry))
    return out


def hold_all(now: float) -> list[dict]:
    """整套系統關了：還在倒數的全部改成 held（跟按「先不要」一樣，Merge 按鈕還在、要 owner 自己按）。
    回傳要改卡片的。不然關機前 10 分鐘內開始倒數的，開機那一刻 hubd 一起來就 merge 並部署。"""
    out = []
    with _pending() as reg:
        for entry in reg.values():
            if entry.get("state") == "pending":
                entry.update(state="held", held_at=now, held_by="system")
                out.append(dict(entry))
    return out


def finish(repo: str, pr: int, result: str, now: float) -> None:
    with _pending() as reg:
        entry = reg.get(pending_key(repo, pr))
        if entry:
            entry.update(state="done", result=result, ended_at=now)


def pending_list() -> list[dict]:
    return [e for e in common.load_json(PENDING_FILE, {}).values() if e.get("state") in ("pending", "running")]
