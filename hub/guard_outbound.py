#!/usr/bin/env python3
"""PreToolUse hook：Alex 不能自己對外動作。

Alex 跑在 --dangerously-skip-permissions，而且沒開 --strict-mcp-config：帳號層的連接器（Gmail、Notion、Vercel…）
和 plugin 的 MCP 全部載入，呼叫時沒有任何確認框。2026-11-05 盤點時實測：它真的找得到 Gmail 的 send_message 和
Vercel 的 create_deployment，而 deny 只擋了 vercel CLI。這跟「對外信件先審、不准部署」直接矛盾。

規則（預設擋，新的連接器不用改這裡就是安全的）：
- hub 自己的工具、Discord、Codex：照常（TRUSTED）
- 操作 owner 機器的（瀏覽器、電腦、遠端裝置）：全擋（REMOTE_CONTROL）
- 其他 MCP：名字是唯讀動作（get、list、search…）才放行；碰到密鑰、權限的讀取也擋（Vercel 的 get_project_env 能讀環境變數）

跟 guard_secrets 一樣擋的是意外，不是處心積慮的繞路。具名 session 和 worker 用 --strict-mcp-config，本來就沒有這些工具。
"""
from __future__ import annotations

import json
import re
import sys

TRUSTED = ("mcp__alex_events__", "mcp__alex_tools__", "mcp__plugin_discord_discord__",
           "mcp__plugin_connect_connect__", "mcp__connect__")
REMOTE_CONTROL = ("mcp__remote-devices", "mcp__claude-in-chrome", "mcp__computer-use", "mcp__Claude_Browser")
READ_VERB = re.compile(r"^(notion-)?(get|list|search|read|query|fetch|count|aggregate|filter|view|suggest)([-_]|$)")
NOT_JUST_READING = re.compile(r"create|env|token|secret|key|credential|access|bypass|auth|cert", re.I)


def problem(tool: str) -> str | None:
    """純函式（有測試）。回傳擋下的理由；None＝放行。"""
    if not tool.startswith("mcp__") or tool.startswith(TRUSTED):
        return None
    if tool.startswith(REMOTE_CONTROL):
        return "這會操作 owner 的機器"
    name = tool.rsplit("__", 1)[-1]
    if READ_VERB.match(name) and not NOT_JUST_READING.search(name):
        return None
    return "這不是單純的讀取（可能寄信、發文、部署、改設定，或讀到密鑰）"


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    reason = problem(str(payload.get("tool_name") or ""))
    if not reason:
        return 0
    print(f"🛑 {payload.get('tool_name')}：{reason}，Alex 不能自己做。"
          "把要做的事和內容告訴 owner，由他決定；不要換別的方式繞。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
