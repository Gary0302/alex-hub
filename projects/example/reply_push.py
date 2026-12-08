#!/usr/bin/env python3
"""範例的發送程式（plugin 的 PUSH_SCRIPT）。真正碰發送 token 的地方；hub 只在 owner 按了「送出」（或自動回覆的倒數到了）才跑它。

stdin 一則 JSON，stdout 最後一行一則 JSON：

    {"op": "resolve", "code": "abc123"}            → {"ok": true, "identity": "<完整用戶 id>", "oa": "<從哪個帳號送>", "lang": "zh"}
    {"op": "send", "identity": "...", "text": "…"} → {"ok": true|false, "unknown": bool, "message": "..."}

unknown=true＝送出去了但不知道對方收到沒有（逾時之類）：hub 不會重送，請 owner 先確認。
token 自己從檔案讀（例如 ~/.config/your-app/env），不要放在環境變數或參數裡。
這個範例什麼都不送：resolve 和 send 都回失敗。換成你的訊息平台（LINE、Telegram、email…）的實作。
"""
import json
import sys


def main() -> int:
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        req = {}
    op = req.get("op")
    if op == "resolve":
        print(json.dumps({"ok": False, "message": "範例 plugin：還沒實作 resolve"}))
    elif op == "send":
        print(json.dumps({"ok": False, "unknown": False, "message": "範例 plugin：還沒實作 send"}))
    else:
        print(json.dumps({"ok": False, "unknown": False, "message": f"不認得的 op：{op!r}"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
