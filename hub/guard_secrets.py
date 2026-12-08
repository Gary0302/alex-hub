#!/usr/bin/env python3
"""PreToolUse hook：任何工具呼叫只要碰到密鑰檔的路徑就擋下（exit 2）。

Alex 跑在 `--dangerously-skip-permissions`（owner 2026-10-26 決定：信任它、不要逐一確認）。
那個模式下 deny 規則仍然有效，但 `Read(...)` 的 deny 擋不住 `head`、`python -c open(...)`
這種換個指令去讀的寫法。這支 hook 用最笨的方法補上：工具輸入裡出現這些路徑片段就拒絕。

它擋的是**意外**（除錯時順手 cat 一下 env、把內容貼到 Discord），不是處心積慮的繞路。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

SECRET_FRAGMENTS = (
    ".config/alex-hub/event_token",
    ".claude/channels/discord/.env",    # Discord bot token
    "reply_push",                       # 專案 plugin 真正發給用戶的程式（命名慣例 *reply_push*）：只有 hubd 在 owner 按了「送出」之後才跑
    ".config/alex-hub/user_replies",    # 審稿中的回覆（用戶 id、內文）
    "notify_forwards",                  # 代轉紀錄：只有 hubd 在 owner 按了「轉給」之後才寫
    "notify_cli.forward",               # 寫那份紀錄的函式（同上）
    ".config/alex-hub/workers.json",    # reply worker 記著留回饋那位用戶的完整 id
    ".config/alex-hub/workers/",        # 每個 worker 的 MCP 設定、reply worker 的受限 --settings（改了＝放寬下一次接回的權限）
    ".config/alex-hub/merges.json",     # 自動 merge 的倒數帳本：寫一筆進去＝hub 會自己 merge（2026-11-20）
    ".config/alex-hub/reply_audit",     # reply worker 的稽核紀錄：只能由 hook 和 hub 寫
)

# 只看 Bash：在 shell 裡 import 回覆模組、直接呼叫發送或改倒數（2026-11-11 Codex 審查：
# 「LLM 可以從 Bash 匯入 hub.user_reply 自己 propose(auto=…)／改 auto_at」）。
# 用編輯工具改程式碼不受影響；pytest 照跑（指令裡沒有這些字）。
# 跟上面一樣是字串比對：寫一支檔案再執行就繞得過去。擋的是意外和照抄，不是邊界（2026-11-11 owner 知道並接受）。
BASH_PATTERNS = (
    re.compile(r"\bimport\s+user_reply\b|\bfrom\s+hub\s+import\b[^\n;]*\buser_reply\b|\bhub\.user_reply\b"),
    re.compile(r"\buser_reply\s*\.\s*(send|claim|take_one|propose|finish|disable_pending|_call|_locked|_write)\b"),
)


PROJECTS_FILE = Path(__file__).resolve().parent.parent / "projects.json"


def project_fragments(path: Path = PROJECTS_FILE) -> tuple[str, ...]:
    """各專案在 projects.json 宣告的密鑰路徑（"secrets": ["~/.config/x/env", …]）。**只加不減**：上面寫死的照擋，
    這裡讀不到、格式不對就當沒有。太短、不像路徑的片段不收（寫錯成 "" 會讓每個動作都被擋）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        out = []
        for proj in data.values():
            for frag in (proj.get("secrets") or []) if isinstance(proj, dict) else []:
                frag = str(frag).strip().removeprefix("~/")
                if len(frag) >= 6 and "/" in frag:
                    out.append(frag)
        return tuple(out)
    except Exception:  # noqa: BLE001
        return ()


def hits(payload: dict) -> list[str]:
    blob = json.dumps(payload.get("tool_input") or {}, ensure_ascii=False)
    found = [frag for frag in (*SECRET_FRAGMENTS, *project_fragments()) if frag in blob]
    if payload.get("tool_name") == "Bash":
        command = str((payload.get("tool_input") or {}).get("command") or "")
        found += ["回覆模組（發送只能由 hubd 做）" for r in BASH_PATTERNS if r.search(command)][:1]
    return found


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    found = hits(payload)
    if not found:
        return 0
    print("🛑 這個動作碰到密鑰檔（" + "、".join(found) + "），已擋下。\n"
          "需要裡面的值就請 owner 自己處理；查 DB 照那個專案 guide 寫的唯讀查詢。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
