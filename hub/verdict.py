"""issue 訊息的第一行：解決了沒有＋Merge 按鈕（owner 2026-11-02：「Discord 訊息第一眼就要看到解決了沒，
然後我給它 merge 的權限，不然修好了還是要等我」）。

    🟢 沒壞，不用修／已解決・已上線
    🟡 修好了，等你按 Merge（下面有「Merge 並部署」按鈕）
    🔴 還沒解決（要修／卡住了／CI 沒過／部署失敗）

全部是純函式（有測試）：event_channel（貼報告）、workers（結算）、hubd（按了 Merge 之後改那則訊息）共用。
按鈕按下去由 hubd.on_interaction 接，真正 merge 的是 hub/merge.py——worker／Alex 的 deny 規則照舊擋著 merge。
自動 merge（owner 11/2：「我 10 分鐘沒回就讓它自己 merge」）：報告附按鈕時開始倒數 auto_merge_after_min 分鐘，
owner 沒按「Merge」也沒按「先不要」，hubd 就自己跑同一套 merge.run（檢查一樣、一個都不少）。
"""
from __future__ import annotations

OUTCOMES = ("no_action", "diagnosed", "fixed", "failed")
CODEX = ("approve", "nits_only", "not_approved")
CODEX_TEXT = {"approve": "Codex APPROVE", "nits_only": "Codex 只剩 nit", "not_approved": "Codex 沒過"}
MERGE_PREFIX = "hub:merge"       # Discord plugin 只認 perm:…，hub: 開頭的按鈕只有 hubd 會接
HOLD_PREFIX = "hub:hold"         # 「先不要」：取消自動 merge 的倒數
COUNTDOWN = "-# ⏱️ "            # 報告訊息裡講自動 merge 倒數的那一行（狀態變了就換掉它）
BRANCH_PREFIX = "autofix/"       # 按鈕只 merge worker 開的分支（預設；各專案在 projects.json 的 issues.branch_prefix）


def ci_state(rollup: list[dict]) -> tuple[str, list[str]]:
    """PR 的 statusCheckRollup → ("pass"|"pending"|"fail"|"none", 沒過的名字)。
    CheckRun 看 status／conclusion；StatusContext（Vercel）看 state。任何一項沒過都算沒過。"""
    if not rollup:
        return "none", []
    failed: list[str] = []
    pending = False
    for c in rollup:
        name = c.get("name") or c.get("context") or "?"
        if c.get("__typename") == "StatusContext":
            state = (c.get("state") or "").upper()
            if state in ("", "PENDING", "EXPECTED"):
                pending = True
            elif state != "SUCCESS":
                failed.append(name)
        elif (c.get("status") or "").upper() != "COMPLETED":
            pending = True
        elif (c.get("conclusion") or "").upper() not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            failed.append(name)
    return ("fail" if failed else "pending" if pending else "pass"), failed


def pr_facts(pr: dict) -> dict:
    """gh pr view 的 JSON → 報告要的幾個欄位。"""
    ci, failed = ci_state(pr.get("statusCheckRollup") or [])
    return {"number": pr.get("number"), "url": pr.get("url", ""), "head": pr.get("headRefOid", ""),
            "branch": pr.get("headRefName", ""), "state": pr.get("state", ""), "ci": ci, "ci_failed": failed}


def report_headline(outcome: str, pr: dict | None = None, codex: str | None = None,
                    rounds: int | None = None, prefix: str = BRANCH_PREFIX) -> tuple[str, str, bool]:
    """(第一行, 第二行小字（可能是空的）, 要不要給 Merge 按鈕)。pr＝pr_facts 或 {"error": "..."}。"""
    if outcome == "no_action":
        return "🟢 **沒壞，不用修**", "", False
    if outcome == "diagnosed":
        return "🔴 **還沒解決：要修**", "", False
    if outcome == "failed":
        tail = f" · PR #{pr['number']}" if pr and pr.get("number") else ""
        return f"🔴 **還沒解決：卡住了**{tail}", "", False
    if not pr or pr.get("error"):
        return "🔴 **報告說修好了，但找不到 PR**", f"-# {(pr or {}).get('error') or '報告沒給 PR 編號'}", False
    n = pr["number"]
    if pr.get("state") == "MERGED":
        return f"🟢 **已解決** · PR #{n} 已經 merge 了", "", False
    if pr.get("state") != "OPEN":
        return f"🔴 **還沒解決：PR #{n} 被關掉了**", "", False
    ci = {"pass": "CI ✅", "pending": "CI 跑中（按了會等它跑完）", "none": "CI 還沒開始（按了會等它跑完）",
          "fail": f"CI ❌ {', '.join(pr.get('ci_failed') or [])}"}[pr.get("ci", "none")]
    review = CODEX_TEXT.get(codex or "", "沒寫 Codex 結果") + (f"（{rounds} 輪）" if rounds else "")
    detail = f"-# {ci} · {review}"
    if not str(pr.get("branch", "")).startswith(prefix):
        return f"🟡 **PR #{n} 開好了，但不是 {prefix} 分支**", detail + "\n-# 按鈕只 merge worker 開的分支，這個請到 GitHub 看", False
    if pr.get("ci") == "fail":
        return f"🔴 **還沒解決：PR #{n} 的 CI 沒過**", detail, False
    if codex not in ("approve", "nits_only"):
        return (f"🟡 **PR #{n} 開好了，但 Codex 沒有 APPROVE**",
                detail + "\n-# 要它再改就在這裡講；硬要 merge 請到 GitHub", False)
    return f"🟡 **修好了，等你按 Merge** · PR #{n}", detail, True


def merge_custom_id(project: str, pr: int, sha: str) -> str:
    return f"{MERGE_PREFIX}:{project}:{int(pr)}:{sha}"


def hold_custom_id(project: str, pr: int, sha: str) -> str:
    return f"{HOLD_PREFIX}:{project}:{int(pr)}:{sha}"


def parse_button(custom_id: str) -> tuple[str, str, int, str] | None:
    """hub 的按鈕 → ("merge"|"hold", 專案, PR, sha)；別人的（Discord plugin 的 perm:…）→ None。"""
    parts = (custom_id or "").split(":")
    if len(parts) != 5 or ":".join(parts[:2]) not in (MERGE_PREFIX, HOLD_PREFIX):
        return None
    project, pr, sha = parts[2], parts[3], parts[4]
    if not (project and pr.isdigit() and len(sha) == 40 and all(ch in "0123456789abcdef" for ch in sha)):
        return None
    return parts[1], project, int(pr), sha


def buttons(project: str, repo: str, pr: int | None, sha: str = "", *, merge: str = "off",
            hold: bool = False) -> list:
    """按鈕列。merge＝"on"（可以按）／"busy"（按了、正在跑，灰掉）／"off"（不放）；
    hold＝自動 merge 倒數中，多一顆「先不要」。最後一顆一定是「看 PR」連結。"""
    if not pr:
        return []
    row = []
    if merge in ("on", "busy") and sha:
        row.append({"type": 2, "style": 3, "custom_id": merge_custom_id(project, pr, sha),
                    "label": "merge 中…" if merge == "busy" else "Merge 並部署", "disabled": merge == "busy"})
        if hold and merge == "on":
            row.append({"type": 2, "style": 2, "custom_id": hold_custom_id(project, pr, sha), "label": "先不要"})
    row.append({"type": 2, "style": 5, "label": f"看 PR #{pr}", "url": f"https://github.com/{repo}/pull/{int(pr)}"})
    return [{"type": 1, "components": row}]


def countdown_line(hhmm: str, minutes: int) -> str:
    return f"{COUNTDOWN}{hhmm} 前（{minutes} 分鐘）沒等到你，hub 會自己 merge；不要就按「先不要」"


def replace_countdown(content: str, line: str) -> str:
    """把倒數那一行換成 line（空字串＝拿掉）。沒有那一行就原樣回傳。"""
    out = []
    for row in content.split("\n"):
        if row.startswith(COUNTDOWN):
            if line:
                out.append(line)
        else:
            out.append(row)
    return "\n".join(out)


def report_message(head: str, detail: str, ref: str, title: str, conclusion: str, link: str, nxt: str = "") -> str:
    """報告那則 Discord 訊息：第一行一定是結論燈號（after_merge 會換掉它）。"""
    lines = [head, detail, f"**{ref}** {title}".rstrip(), conclusion, f"<{link}>" if link else "", nxt]
    return "\n".join(line for line in lines if line)


def replace_headline(content: str, head: str) -> str:
    rest = content.split("\n", 1)
    return head + ("\n" + rest[1] if len(rest) > 1 else "")


HELD_LINE = f"{COUNTDOWN}自動 merge 取消了（你按了「先不要」），要 merge 就按按鈕"
AUTO_LINE = f"{COUNTDOWN}倒數到了沒等到你，這次是 hub 自己 merge 的"
AUTO_FAILED_LINE = f"{COUNTDOWN}倒數到了沒等到你，hub 試著自己 merge，但沒有 merge 成（原因在下面）"
INTERRUPTED_LINE = f"{COUNTDOWN}merge 到一半 hubd 重開了，不知道做到哪：先去 GitHub 看，還沒 merge 就再按一次"
STALE_LINE = f"{COUNTDOWN}這則作廢了：有更新的報告（同一個 PR 或同一張 issue），看最新那則，不會自己 merge"


def after_merge(state: str, pr: int, why: str = "", merge_sha: str = "", deploy: str = "") -> str:
    """按了 Merge 之後，那則訊息新的第一行（也當成發在討論串的結果）。
    state：merged／done／stop（不會再試，按鈕拿掉）／retry（可以再按一次）。"""
    sha = merge_sha[:7]
    if state == "merged":
        return {
            "success": f"🟢 **已解決・已上線** · PR #{pr}（{sha}）",
            "ignored": f"🟢 **已解決・已 merge** · PR #{pr}（{sha}，這次不用部署：Ignored Build Step）",
            "none": f"🟢 **已解決・已 merge** · PR #{pr}（{sha}）",
            "failure": f"🔴 **merge 了，但部署失敗** · PR #{pr}（{sha}），`/check` 看一下",
        }.get(deploy, f"🟡 **已 merge，還沒看到部署完成** · PR #{pr}（{sha}），`/check` 看一下")
    if state == "done":
        return f"🟢 **已解決** · {why}"
    if state == "retry":
        return f"🟡 **修好了，還沒 merge**：{why}（可以再按一次）"
    return f"🔴 **沒 merge**：{why}"
