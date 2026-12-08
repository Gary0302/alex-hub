"""範例的用戶回饋 plugin（projects.json 的 feedback.plugin = "projects.example.feedback"）。

hub 留著所有的關卡（reply worker 的隔離、untrusted 包裝、次數、稽核、審稿卡、自動回覆的條件）；
plugin 只回答「這個專案才知道」的事：回饋存在哪、怎麼讀一則、留回饋的人有哪幾種固定資料可以查、回覆要怎麼送。

讀資料一律跑**專案自己的 watcher 腳本**（它自己讀 DB 連線字串，模型碰不到），argv 直接給、不經過 shell。
watcher 要支援這幾個子指令，stdout 最後一行印 JSON：

    feedback <回饋 id>
        → {"ok": true, "created_at": "...", "code": "<用戶 id 後 6 碼>", "message": "<原文>", "flags": [...]}
    feedback-context <回饋 id> <種類> --limit N
        → {"ok": true, "columns": [...], "rows": [[...], ...]}
        每一種都是固定 SQL，用戶由回饋 id 在 SQL 裡綁定：模型只能選種類和筆數，查不到別人
    query "<SELECT ...>"（舊版相容，可省略）
        → 第一行欄名、之後每列 tab 分隔

發送：PUSH_SCRIPT 用 PUSH_PYTHON 跑，stdin 一則 JSON、stdout 最後一行一則 JSON（協定見 hub/user_reply.py）。
檔名一定要含 reply_push：guard_secrets 靠這個字串擋 session 直接跑它。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from hub import common

NAME = "範例專案"
SOURCE_NOTE = "用戶留的回饋原文"
PUSH_PYTHON = "/usr/bin/python3"                      # 跑發送程式的 python（通常是專案自己的 venv：它才 import 得到專案的程式）
PUSH_SCRIPT = "projects/example/reply_push.py"        # 相對 hub，或絕對路徑
NO_AUTO_SENDERS: tuple[str, ...] = ()               # resolve 回的 oa 含這些字的用戶一律審稿卡（例如某個發送帳號不能主動推播）
WATCHER_TOO_OLD = "專案的 watcher 還沒有 feedback-context，查不了；用 read_feedback 和程式碼收尾"

# 種類 → 給 reply worker 看的說明。要跟 watcher 的 feedback-context 一致（兩邊一起改）
CONTEXT_KINDS = {
    "recent": "最近 14 天的使用紀錄（只有時間和類別）",
    "settings": "這位用戶的設定（語言、方案）",
    "feedback_history": "這位用戶留過的回饋（含這一則）",
}


def reply_brief(entry: dict) -> str:
    """reply worker 開場那句裡，這則回饋在專案裡的位置。"""
    return f"feedback.id={entry['issue']}，回覆代碼 {entry.get('code', '')}"


def run_watcher(root: Path, args: list[str], timeout: float) -> subprocess.CompletedProcess:
    env = {"PATH": common.PATH, "HOME": str(Path.home()), "PYTHONUTF8": "1", "LANG": "en_US.UTF-8"}
    return subprocess.run([str(root / ".venv" / "bin" / "python"), str(root / "scripts" / "watcher.py"), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=env, cwd=str(root))


def fallback_sql(fid: int) -> str:
    """watcher 沒有 `feedback <id>` 子指令時的固定查詢。"""
    return f"SELECT created_at, right(user_id, 6), message FROM feedback WHERE id = {int(fid)}"
