#!/usr/bin/env python3
"""Discord plugin 的小補丁：owner 對 discord-notify 請求按「回覆」寫的話，不送進 Alex（owner 2026-11-22：省用量）。

那句話是給等那則請求的 session 的（它在背景跑 wait_reply，經 hub.notify_cli replies 讀）。Alex 收到也只會回
「不用轉」（event_channel.tool_offer_forward），卻要花一整輪。plugin 的 access.json 只能設「要不要 @ 才收」，
沒有「回覆某種訊息就不收」，所以直接改 plugin 的 gate()：被回覆的那則是 bot 發的、開頭是請求的格式
（notify_cli.REQUEST_HEAD）就丟掉。沒有 session 在等的話，hubd 會在他那句底下說一聲（hubd.watch_heard）。

plugin 更新會換一個版本資料夾、補丁就沒了：bin/alex-session 每次開 Alex 前跑一次（補過的不動）。
plugin 的程式改到認不出要補的地方：不補、在 Alex 頻道講一次（同一版只講一次），Alex 照開——只是又會被這種回覆叫醒。

用法：python hub/plugin_patch.py [--check]（--check：只看補了沒，沒補 exit 1）
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

PLUGIN_KEY = "discord@claude-plugins-official"
INSTALLED = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
MARK = "alex-hub: hub-request-reply"
VERSION = 2               # 改了 PATCHED 就加一：舊版的補丁整段換掉（不加的話補過的永遠停在舊版，資安審查 2026-11-22）

GATE_HEAD = """\
  if (requireMention && !(await isMentioned(msg, access.mentionPatterns))) {
    return { action: 'drop' }
  }
"""
GATE_TAIL = """\
  return { action: 'deliver', access }
}
"""
ANCHOR = GATE_HEAD + GATE_TAIL

# 跟 hub/notify_cli.py 的 REQUEST_HEAD 同一個開頭（tests/test_quiet_replies.py 拿兩邊對過）。
# JS 要加 u：不然 {1,40} 數的是 UTF-16 單位，跟 Python 數字元不一樣（資安審查 2026-11-22）
REQUEST_HEAD_TS = r"^\*\*[^*\n]{1,40}\*\*｜來自 [^｜\n]{1,40}｜PID [^\n]"

# 補的那段從 >>> 到 <<<（整段換掉就是還原：>>> 前面是 GATE_HEAD，換回 GATE_TAIL）
BEGIN = (f"  // >>> {MARK} v{VERSION}：owner 回覆 discord-notify 請求的話給等那則的 session，不叫醒 Alex"
         "（~/code/alex-hub/hub/plugin_patch.py）\n")
END = f"// <<< {MARK}\n"
PATCHED = GATE_HEAD + BEGIN + "  if (await isHubRequestReply(msg)) return { action: 'drop' }\n" + GATE_TAIL + f"""
const HUB_REQUEST_HEAD = /{REQUEST_HEAD_TS}/u
async function isHubRequestReply(msg: Message): Promise<boolean> {{
  if (!msg.reference?.messageId) return false
  try {{
    const ref = await msg.fetchReference()
    return ref.author.bot && HUB_REQUEST_HEAD.test(ref.content)
  }} catch {{
    return false
  }}
}}
""" + END
_BLOCK = re.compile(r"  // >>> " + re.escape(MARK) + r"[^\n]*\n.*?// <<< " + re.escape(MARK) + r"\n", re.S)


def patch_text(src: str) -> str | None:
    """純函式（有測試）：已經是這一版就原樣回傳；舊版的補丁先整段拿掉再補；認得要補的地方就回傳補好的；
    認不出（plugin 改版了、或補丁被改過）回 None。"""
    if PATCHED in src:
        return src
    if MARK in src:
        src = _BLOCK.sub(lambda m: GATE_TAIL, src, count=1)
        if MARK in src:
            return None
    if src.count(ANCHOR) != 1:
        return None
    return src.replace(ANCHOR, PATCHED)


def installed() -> list[tuple[str, Path]]:
    """[(版本, server.ts)]：installed_plugins.json 記的那一份（Claude Code 開 plugin 用的就是它）。"""
    try:
        data = json.loads(INSTALLED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for entry in (data.get("plugins") or {}).get(PLUGIN_KEY) or []:
        path = Path(str(entry.get("installPath") or "")) / "server.ts"
        if path.is_file():
            out.append((str(entry.get("version") or "?"), path))
    return out


def _warn_once(version: str, why: str) -> None:
    """同一版只在 Alex 頻道講一次：Alex 一天可能重開好幾次。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from hub import common
    if common.config().get("plugin_patch_warned") == version:
        return
    common.discord_post(f"⚠️ Discord plugin {version}：{why}。你回覆 session 請求的話會又叫醒 Alex"
                        "（要改 hub/plugin_patch.py 的 ANCHOR）")
    common.set_config("plugin_patch_warned", version)


def main(argv: list[str]) -> int:
    check = "--check" in argv
    targets = installed()
    if not targets:
        print("plugin_patch：找不到 Discord plugin（installed_plugins.json）", file=sys.stderr)
        return 1 if check else 0
    status = 0
    for version, path in targets:
        src = path.read_text(encoding="utf-8")
        new = patch_text(src)
        if check:
            ok = PATCHED in src
            print(f"plugin_patch：{version} {'已補' if ok else '沒補'}")
            status |= 0 if ok else 1
            continue
        if new is None:
            print(f"plugin_patch：{version} 認不出 gate() 要補的地方，沒補", file=sys.stderr)
            try:
                _warn_once(version, "認不出要補的地方，請求回覆的過濾沒裝上")
            except Exception as exc:  # noqa: BLE001 — 補不上也不能擋 Alex 開
                print(f"plugin_patch：通知失敗 {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if new == src:
            continue
        tmp = path.with_name(f".{path.name}.{os.getpid()}")
        tmp.write_text(new, encoding="utf-8")
        os.chmod(tmp, path.stat().st_mode & 0o777)
        tmp.replace(path)
        print(f"plugin_patch：{version} 補好了（下次 plugin 啟動生效）")
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
