#!/usr/bin/env python3
"""範例 check（projects.json 的 check.script）。hub 用專案自己的 python 跑它，不經過 shell。

    check.py          → 給人看的 Discord 格式摘要（/check、Alex 的「檢查」）
    check.py --json   → {"items": [[key, 燈號, 一行字], ...], "offline": bool}（supervisor 的外部巡檢，每 patrol_min 分鐘）

燈號是 🟢／🟡／🔴。key 要固定：巡檢靠它認「同一項」變紅（連兩次才發）和恢復。
offline=true＝連外面都連不上（多半是這台自己斷網），這次巡檢不判定。
只放彙總數字，不要印出密鑰、用戶個資。
"""
from __future__ import annotations

import json
import sys
import urllib.request

SITE = "https://example.com/"
GREEN, YELLOW, RED = "🟢", "🟡", "🔴"


def site() -> tuple[str, str, str]:
    try:
        with urllib.request.urlopen(SITE, timeout=15) as resp:
            code = resp.status
    except Exception as exc:  # noqa: BLE001
        return ("site", RED, f"網站連不上：{type(exc).__name__}")
    return ("site", GREEN if code == 200 else RED, f"網站 HTTP {code}")


def main() -> int:
    items = [site()]
    offline = items[0][1] == RED        # 範例只有一項；真的專案應該再試一個外部網站（例如 GitHub）才判定斷網
    if "--json" in sys.argv[1:]:
        print(json.dumps({"items": items, "offline": offline}, ensure_ascii=False))
        return 0
    head = RED if any(m == RED for _, m, _ in items) else YELLOW if any(m == YELLOW for _, m, _ in items) else GREEN
    print("\n".join([f"{head} **範例專案 check**"] + [f"{m} {t}" for _, m, t in items]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
