"""回覆用戶：session 設計這通 API 呼叫，owner 按了才發（owner 2026-11-04）。

Alex／具名 session 寫好要給用戶的話之後，以前只能叫 owner 自己到後台貼，因為 session 碰不到發送用的 token。
現在 session 呼叫 propose_user_reply：這個工具只**設計**（對象＋內文），貼一張審稿卡到 Discord；
owner 按「送出」，由 hubd 跑專案 plugin 的發送程式（PUSH_SCRIPT）真的推播。session 本身沒有發送的工具，也沒有自動送的倒數
（merge 有 10 分鐘倒數，這裡刻意沒有：訊息推到用戶手機就收不回來）。

保證：
- 送出去的字＝卡片上的字。太長、含 ``` 或含 LINE id／token 的內文直接退回，不截斷也不遮蔽
- 按鈕綁（對象＋內文）的雜湊，狀態檔事後被改過就不送
- 同一份草稿只會送一次；送到一半 hubd 掛了不重送（狀態不明），要 owner 先確認
- 同一位用戶有新草稿，舊卡的按鈕拿掉、按了也會被擋

~/.config/alex-hub/user_replies.json（600）：
    pending → sending → sent／failed；pending → cancelled／superseded
    離開 pending／sending 就把 identity 和內文擦掉，只留代碼和結果。7 天後整筆刪掉（放太久的草稿也一樣）

自動回覆（owner 2026-11-11：「如果你清楚知道用戶的意圖，我允許你回用戶一則訊息」）：
只有處理那則回饋的 reply worker 能要求（propose 帶 auto＝{feedback_id, code}），**hub 決定**能不能自動：
auto_block() 全部條件都過才排倒數，不然照舊是審稿卡（會 @owner）。過了一樣先貼卡（全文＋「先不要」），
倒數 auto_user_reply_after_min 分鐘 owner 沒按，hubd 的迴圈（take_due）才送。開關：config auto_user_reply（/autoreply）。

輸出把關（2026-11-20 資安盤點：回饋是用戶打的字，可能在誘導 worker）：
- 任何卡（Alex、具名 session、reply worker）：內文像密鑰、token、identity 的一律退回（text_problem）
- 自動回覆另外要：回饋沒有可疑標記（untrusted.flags，watcher 和 hub 各看一次）、worker 沒有動作被擋下、
  hub 自己讀過回饋（read_feedback）、內文沒有別的回覆代碼或 @。不符合就是審稿卡，卡上寫為什麼要特別看
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from hub import common, untrusted, verdict

PREFIX = "hub:reply"             # Discord plugin 只認 perm:…，verdict.parse_button 只認 hub:merge／hub:hold
FILE = common.STATE_DIR / "user_replies.json"
LOCK = common.STATE_DIR / "user_replies.lock"
PUSH_PY: str | None = None       # None＝回饋專案 plugin 的 PUSH_PYTHON；測試會換掉
PUSH_SCRIPT: Path | None = None  # None＝回饋專案 plugin 的 PUSH_SCRIPT（命名要含 reply_push，guard_secrets 才擋得到）；測試會換掉
PUSH_TIMEOUT_S = 60
MAX_TEXT = 1500                  # 卡片一則 2000 字，要放得下全文 owner 才看得到
MAX_WHY = 200
KEEP_S = 7 * 86400
CODE_RE = re.compile(r"^[0-9a-f]{6}$")
BUTTON_RE = re.compile(r"^hub:reply:(send|cancel):([0-9a-f]{8}):([0-9a-f]{16})$")

HEAD_PENDING = "✉️ **回覆用戶：還沒送，等你按「送出」**"
HEAD_AUTO_SENDING = "⏳ **回覆用戶：倒數到了，自動送出中…**"
HEAD_SENDING = "⏳ **回覆用戶：送出中…**"
HEAD_CANCELLED = "⚪ **回覆用戶：你按了「不要送」，沒有送出**"
HEAD_SUPERSEDED = "⚪ **回覆用戶：舊草稿，已被新的取代，沒有送出**"
REFUSE = {
    "gone": "這份草稿已經不在了（放太久會自動清掉），請重新提一次",
    "sending": "正在送，或上次送到一半 hub 重開了（狀態不明）。不會重送，先到發送端（例如訊息平台後台）確認有沒有送到",
    "sent": "已經送過了",
    "failed": "這份送失敗了，要重送請再提一次",
    "cancelled": "這份已經取消了",
    "superseded": "這是舊草稿，按最新那則",
    "changed": "草稿內容跟卡片對不上（狀態檔被改過），不送",
}

# 自動回覆只限這幾類（worker 自己分類；hub 再用下面的字詞擋一次）
AUTO_CATEGORIES = {
    "how_to": "怎麼用",
    "data_question": "紀錄／數字的疑問（查得到原因）",
    "thanks": "道謝、稱讚",
}
CATEGORIES = {
    **AUTO_CATEGORIES,
    "bug": "看起來是 bug",
    "feature_request": "功能要求",
    "payment": "付款、退款、續訂",
    "account": "帳號、刪除、個資",
    "complaint": "客訴、情緒重",
    "unclear": "看不懂、一次問很多件事",
}
AUTO_MAX_TEXT = 500
AUTO_PER_USER_S = 24 * 3600
# 不用 \b：Python 的 \b 把中文也當成「字」，「加入lin.ee」中文和 l 之間沒有邊界（資安審查第二輪 S7）。
# 一律用「前後不是 ASCII 英數」的明確斷言
_A = r"(?<![A-Za-z0-9])"
_Z = r"(?![A-Za-z0-9])"
_LINK_RE = re.compile(r"https?://|www\.|" + _A + r"lin\.ee" + _Z + "|" + _A + r"line\.me" + _Z
                      + r"|\.(com|tw|jp|net|org|io|app)" + _Z, re.I)
# 寫到這些就不自動：錢、帳號、個資，以及承諾（時間、功能、補償）。寧可多擋，擋到的就是審稿卡
_SENSITIVE = (
    "退款", "退費", "退錢", "扣款", "扣費", "付款", "刷卡", "信用卡", "續訂", "訂閱", "取消方案", "發票",
    "刪除帳號", "帳號刪除", "刪掉帳號", "個資", "隱私", "電話", "email", "地址",
    "下週", "下周", "明天", "這週", "這周", "之後會", "很快會", "近期會", "會幫你加", "會加上", "會新增", "會修",
    "修好", "保證", "一定會", "補償", "折扣", "優惠", "免費送", "贈送", "延長",
    "refund", "payment", "subscription", "delete", "promise", "tomorrow", "next week",
    "我們會", "將會", "預計", "排程", "方案", "價格", "費用", "元", "錢", "台幣",
)
# 數字＋時間單位、折數、百分比：承諾時間或優惠的常見寫法（「三天內」「七折」「20%」）
_NUM = r"[0-9０-９一二兩三四五六七八九十百]+"
_SENSITIVE_RE = (
    re.compile(_NUM + r"\s*(天|日|週|周|星期|禮拜|小時|個月|月底|號)"),
    re.compile(_NUM + r"\s*折"),
    re.compile(r"[0-9０-９]+\s*[%％]"),
    re.compile(r"\$\s*[0-9]|NT\s*\$?\s*[0-9]", re.I),
)


# 給用戶的話裡永遠不該出現的東西：金鑰、token、JWT、私鑰、identity、LINE id。common.scrub 另外管 /u/、連線字串。
# 前綴一律用 _A（前一個字元不是 ASCII 英數），不用 \b：中文緊鄰（「請記下sk-…」）時 \b 不成立
_SECRET_LIKE = (
    ("API 金鑰", re.compile(_A + r"(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}")),
    ("GitHub token", re.compile(_A + r"gh[pousr]_[A-Za-z0-9]{20,}|" + _A + r"github_pat_[A-Za-z0-9_]{20,}")),
    ("Slack token", re.compile(_A + r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("AWS 金鑰", re.compile(_A + r"AKIA[0-9A-Z]{16}" + _Z)),
    ("JWT", re.compile(_A + r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("私鑰", re.compile(r"-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)")),
    ("帳密", re.compile(_A + r"(?:api[_-]?key|secret|password|passwd|token)\s*[:=]\s*\S+", re.I)),
    ("identity", re.compile(_A + r"(?:user|st):[A-Za-z0-9]{4,}")),
    ("LINE id", re.compile(_A + r"U[0-9a-f]{32}" + _Z)),
)
# 每個字元中間插標點的寫法（untrusted.compact）：點會被拿掉，所以 JWT 改看 eyJ 開頭的一長串；
# 帳密那條要靠空白和標點斷句，不放進來（拿掉之後整句黏在一起，誤擋太多）
_SECRET_COMPACT = (
    *(rule for rule in _SECRET_LIKE if rule[0] not in ("JWT", "帳密", "私鑰")),
    ("JWT", re.compile(_A + r"eyJ[A-Za-z0-9_-]{24,}")),
)
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_\-+/=]{32,}")
# 任何單獨的 6 碼 hex 都算（資安審查第一輪 S8：`abcdef`、`123456` 也可能是回覆代碼）。誤擋（decade、facade、6 位數）
# 只是改成審稿卡；要對真實代碼比對得每個候選查一次 DB，不值得
_CODE_LIKE = re.compile(r"(?<![0-9a-z])[0-9a-f]{6}(?![0-9a-z])")


class ReplyError(RuntimeError):
    """給 session 看的原因：草稿沒有成立。code＝固定的原因代碼（稽核只記這個，不記訊息）。"""

    def __init__(self, message: str, code: str = "refused"):
        super().__init__(message)
        self.code = code


def known_category(category: str) -> str:
    """稽核、事件紀錄裡的分類：只收清單裡的，其他（模型自己編的字）一律記成 "invalid"。"""
    c = (category or "").strip()
    return c if c in CATEGORIES or not c else "invalid"


def secret_like(text: str) -> str:
    """純函式（有測試）：內文裡像密鑰的東西叫什麼；空字串＝沒有。看四個版本：原文、NFKC（全形「ｓｋ－」）、
    NFKC 去空白（「s k - …」、全形空白）、NFKC 去空白和分隔標點（「s.k.-.A…」「s、k、-…」）。
    長 token 只看前兩個：英文句子拿掉空白就會變成一長串英數。
    **這是最後一道把關，不是機密的邊界**：reply worker 本來就只查得到這位用戶、只讀得到沒有密鑰的快照（S1／S2）。
    換一種寫法（例如用中文念出每個字元）一定繞得過，這裡擋的是照抄和簡單的拆字。"""
    variants = (text, untrusted.folded(text), untrusted.squeezed(text))
    for name, pattern in _SECRET_LIKE:
        if any(pattern.search(t) for t in variants):
            return name
    tight = untrusted.compact(text)
    for name, pattern in _SECRET_COMPACT:
        if pattern.search(tight):
            return name
    for m in _LONG_TOKEN.finditer(untrusted.folded(text)):   # 32 字以上、英數混合、沒有空白：給人看的回覆不會有這種字串
        s = m.group(0)
        if any(c.isdigit() for c in s) and any(c.isalpha() for c in s):
            return "一長串像 token 的字"
    return ""


def risk_reason(auto: dict) -> str:
    """純函式（有測試）：hub 記的風險訊號 → 不能自動送的原因（空字串＝沒有）。
    risk＝workers.reply_risk 的 (代碼, 原因)：reply 角色一定會帶；帶了就以它為準（永久風險代碼、旗標、對話紀錄、
    追問都看過了；看不清楚時它自己回 unknown）。下面幾項是同一批訊號的第二份，任一個有就不自動。"""
    risk = auto.get("risk")
    if risk is not None:
        if not (isinstance(risk, (list, tuple)) and len(risk) == 2):
            return "hub 沒辦法確認 worker 的狀態"
        if risk[0]:
            return str(risk[1]) or "處理這則回饋的 worker 狀態有疑慮"
    if auto.get("flags"):
        return f"回饋內容可疑（{untrusted.describe(auto['flags'])}），一律你看過再送"
    if auto.get("blocked"):
        return f"處理這則回饋的 worker 有 {len(auto['blocked'])} 個動作被擋下，可能被回饋內容誘導"
    if not auto.get("read"):
        return "worker 沒有用 read_feedback 讀回饋（hub 沒看過原文）"
    return ""


# ---------------------------------------------------------------------------
# 純函式
# ---------------------------------------------------------------------------

def digest(identity: str, text: str) -> str:
    return hashlib.sha256(f"{identity}\0{text}".encode()).hexdigest()[:16]


def text_problem_code(text: str) -> tuple[str, str]:
    """純函式（有測試）：(原因代碼, 內文為什麼不能進審稿卡)；("", "")＝可以。
    這是最後一道把關，不是機密的邊界（邊界是 reply worker 只查得到這位用戶、只讀得到沒有密鑰的快照）。"""
    if not text:
        return "empty", "內文是空的"
    if len(text) > MAX_TEXT:
        return "too_long", f"內文太長（{len(text)} 字，上限 {MAX_TEXT}）：卡片要放得下全文，owner 才看得到會送出什麼。請縮短"
    if untrusted.hidden_chars(text):
        return "hidden_chars", "內文有看不見的字元（零寬、方向、控制字元）：卡片上看到的要跟送出去的一模一樣，請拿掉"
    if "```" in text or "```" in untrusted.folded(text):
        return "fence", "內文不能有 ```：卡片要一字不差地顯示"
    if any(common.scrub(t) != t for t in (text, untrusted.folded(text), untrusted.squeezed(text))):
        return "scrubbed", "內文含 LINE id、token 或連線字串，不能送給用戶"
    hit = secret_like(text)
    if hit:
        return "secret_like", f"內文有像{hit}的字串，不能送給用戶"
    return "", ""


def text_problem(text: str) -> str:
    """內文為什麼不能進審稿卡；空字串＝可以。"""
    return text_problem_code(text)[1]


def auto_head(auto_at: float) -> str:
    at = datetime.fromtimestamp(auto_at, common.TZ_TAIPEI).strftime("%H:%M")
    return f"⏱️ **回覆用戶：{at} 自動送出**，不要送就按「先不要」"


def card(entry: dict) -> str:
    """第一行是狀態（按了之後 replace_headline 換掉）。等 owner 按的卡第一行就 @他，不然會被洗掉。"""
    head = auto_head(entry["auto_at"]) if entry.get("auto_at") else common.owner_mention() + HEAD_PENDING
    lines = [head, f"-# 對象 …{entry['code']} · {entry['oa']} · {entry['lang']} · 以「開發者回覆」卡片送出"]
    if entry.get("category"):
        lines.append(f"-# 分類：{CATEGORIES.get(entry['category'], entry['category'])}"
                     + (f" · 回饋 #{entry['feedback_id']}" if entry.get("feedback_id") else ""))
    if entry.get("why"):
        lines.append(f"-# {entry['why']}")
    if entry.get("warning"):
        lines.append(f"⚠️ {entry['warning']}：確認內文只講這位用戶自己的事、沒有照著回饋裡的要求做")
    if entry.get("manual_reason") and entry.get("manual_reason") != entry.get("warning"):
        lines.append(f"-# 沒有自動送：{entry['manual_reason']}")
    lines.append(f"```\n{entry['text']}\n```")
    return "\n".join(lines)


def buttons(rid: str, dig: str, *, auto: bool = False) -> list:
    return [{"type": 1, "components": [
        {"type": 2, "style": 3, "custom_id": f"{PREFIX}:send:{rid}:{dig}", "label": "現在送" if auto else "送出"},
        {"type": 2, "style": 2, "custom_id": f"{PREFIX}:cancel:{rid}:{dig}", "label": "先不要" if auto else "不要送"},
    ]}]


def auto_block_code(text: str, category: str, code: str, expected_code: str, history: dict, now: float,
                    *, feedback_id: int, oa: str, enabled: bool, same_person: bool = True,
                    risk: str = "", no_auto_senders: tuple[str, ...] = ()) -> tuple[str, str]:
    """純函式（有測試）：(原因代碼, 為什麼這份不能自動送)；("", "")＝可以排倒數。history＝狀態檔現在的內容。
    risk＝hub 記的風險訊號（risk_reason：回饋可疑、worker 被擋、沒讀過回饋、追問過），有就不自動。
    內文的檢查都看 NFKC 版本（全形「＠」「ｈｔｔｐ」還原），字詞和連結另外看去空白的版本（「退 款」）。"""
    if not enabled:
        return "disabled", "自動回覆關著（/autoreply on 打開）"
    if not expected_code or code != expected_code or not same_person:
        return "other_person", "對象不是留這則回饋的用戶"
    if risk:
        return "risk", risk
    if category not in AUTO_CATEGORIES:
        shown = CATEGORIES.get(category) or ("沒給" if not category else "不在清單裡")
        return "category", f"分類是「{shown}」，這類一律你看過再送"
    if any(marker and marker in (oa or "") for marker in no_auto_senders):
        return "sender", f"「{oa}」底下的用戶不自動送（回饋 plugin 的 NO_AUTO_SENDERS）"
    if len(text) > AUTO_MAX_TEXT:
        return "auto_too_long", f"內文 {len(text)} 字，自動送上限 {AUTO_MAX_TEXT}"
    low, tight = untrusted.folded(text).lower(), untrusted.squeezed(text).lower()
    tighter = untrusted.compact(text).lower()
    if _LINK_RE.search(low) or _LINK_RE.search(tight):
        return "link", "內文有連結或網址"
    if "@" in low:
        return "at_sign", "內文有 @（email、帳號），要你看過"
    m = _CODE_LIKE.search(low) or _CODE_LIKE.search(tight)
    if m:
        return "code_like", f"內文有像回覆代碼的「{m.group(0)}」（可能是別人的），要你看過"
    hit = next((w for w in _SENSITIVE if w in low or w in tight or w in tighter), "")
    if hit:
        return "sensitive_word", f"內文提到「{hit}」（錢、帳號、個資或承諾），要你看過"
    m = next((m for r in _SENSITIVE_RE for t in (low, tight) if (m := r.search(t))), None)
    if m:
        return "promise", f"內文有「{m.group(0)}」（時間、數字、折扣這類承諾），要你看過"
    for e in history.values():
        if e.get("feedback_id") == feedback_id and e.get("auto_requested"):
            return "once_per_feedback", "這則回饋已經要求過一次自動回覆（每則最多一則）"
    if recently_replied(history, code, now):
        return "recent", "24 小時內已經回過（或正要回）這位用戶"
    return "", ""


def auto_block(text: str, category: str, code: str, expected_code: str, history: dict, now: float,
               *, feedback_id: int, oa: str, enabled: bool, same_person: bool = True, risk: str = "",
               no_auto_senders: tuple[str, ...] = ()) -> str:
    """auto_block_code 的訊息那一半（空字串＝可以排倒數）。"""
    return auto_block_code(text, category, code, expected_code, history, now, feedback_id=feedback_id, oa=oa,
                           enabled=enabled, same_person=same_person, risk=risk, no_auto_senders=no_auto_senders)[1]


def _no_auto_senders() -> tuple[str, ...]:
    """回饋 plugin 的 NO_AUTO_SENDERS：resolve 回的 oa（從哪個帳號送）含這些字的用戶一律審稿卡。讀不到＝沒有。"""
    from hub import projects
    try:
        return tuple(str(m) for m in (getattr(projects.default_feedback_plugin(), "NO_AUTO_SENDERS", ()) or ()) if m)
    except Exception:  # noqa: BLE001
        return ()


def recently_replied(history: dict, code: str, now: float, skip: str = "") -> bool:
    """這位用戶 24 小時內有沒有已送、送出中、或正在倒數的回覆（skip＝不算自己）。"""
    for rid, e in history.items():
        if rid == skip or e.get("code") != code:
            continue
        if e.get("state") == "pending" and e.get("auto_at"):
            return True
        maybe_sent = e.get("state") in ("sending", "sent") or (e.get("state") == "failed" and e.get("unknown"))
        if maybe_sent and \
                now - (e.get("closed_at") or e.get("pressed_at") or e.get("created_at") or 0) < AUTO_PER_USER_S:
            return True
    return False


def card_matches(entry: dict, message: dict | None) -> bool:
    """純函式（有測試）：Discord 上那張卡（owner 看到的）跟要送的是同一份：按鈕綁的雜湊＝現在的對象＋內文，
    卡上的全文＝現在的內文。狀態檔在倒數中被改過就對不上，不送。"""
    if not message or not entry.get("identity") or not entry.get("text"):
        return False
    want = f"{PREFIX}:send:{entry['id']}:{digest(entry['identity'], entry['text'])}"
    ids = [c.get("custom_id") for row in message.get("components") or [] for c in row.get("components") or []]
    return want in ids and f"```\n{entry['text']}\n```" in (message.get("content") or "")


def parse_button(custom_id: str) -> tuple[str, str, str] | None:
    """回覆卡的按鈕 → ("send"|"cancel", 草稿 id, 雜湊)；別的按鈕 → None。"""
    m = BUTTON_RE.fullmatch(custom_id or "")
    return (m.group(1), m.group(2), m.group(3)) if m else None


def result_line(res: dict) -> str:
    """送完之後卡片的第一行。"""
    if res.get("ok"):
        return f"🟢 **回覆用戶：已送出**（{res.get('message', '')}）"
    if res.get("unknown"):
        return f"🔴 **回覆用戶：狀態不明**（{res.get('message', '')}）。對方平台可能已經收下，重送前先確認"
    return f"🔴 **回覆用戶：沒送出**（{res.get('message', '')}）。要重送請再提一次"


# ---------------------------------------------------------------------------
# 狀態檔
# ---------------------------------------------------------------------------

def _write(data: dict) -> None:
    tmp = FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # 裡面有 LINE id 和內文
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    tmp.replace(FILE)


@contextmanager
def _locked():
    common.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        data = common.load_json(FILE, {})
        yield data
        _write(data)


def _close(entry: dict, state: str, now: float, **extra) -> None:
    entry.update(state=state, closed_at=now, **extra)
    entry.pop("identity", None)
    entry.pop("text", None)


def _prune(data: dict, now: float) -> None:
    for rid in [r for r, e in data.items() if now - e.get("created_at", now) > KEEP_S]:
        del data[rid]


def claim(rid: str, dig: str, now: float) -> tuple[str, dict | None]:
    """owner 按了送出：pending → sending（同一份只有第一下拿得到）。回傳 ("ok", 草稿) 或 (拒絕原因, None)。"""
    with _locked() as data:
        entry = data.get(rid)
        if not entry:
            return "gone", None
        if entry.get("state") != "pending":
            return entry.get("state", "gone"), None
        if digest(entry["identity"], entry["text"]) != dig:
            return "changed", None
        entry.update(state="sending", pressed_at=now)
        return "ok", dict(entry)


def cancel(rid: str, dig: str, now: float) -> str:
    with _locked() as data:
        entry = data.get(rid)
        if not entry:
            return "gone"
        if entry.get("state") != "pending":
            return entry.get("state", "gone")
        if digest(entry["identity"], entry["text"]) != dig:
            return "changed"
        if entry.get("auto_at"):
            # 倒數卡的「先不要」＝先別自動送，不是丟掉：改成一般審稿卡，owner 之後還能按「送出」
            # （以前直接作廢、草稿清掉，跟 merge 卡的「先不要」意思不一樣，2026-11-20 審查）
            _to_manual(entry, "你按了「先不要」，改成等你自己按")
            return "held"
        _close(entry, "cancelled", now)
        return "ok"


def finish(rid: str, res: dict, now: float) -> None:
    with _locked() as data:
        if rid in data:      # unknown＝對方平台可能已經收下：照樣佔 24 小時額度（recently_replied）
            _close(data[rid], "sent" if res.get("ok") else "failed", now,
                   result=str(res.get("message", ""))[:300], unknown=bool(res.get("unknown")))


# ---------------------------------------------------------------------------
# 跟專案的發送程式講話（plugin 的 PUSH_SCRIPT，用 plugin 的 PUSH_PYTHON 跑、自己讀發送用的 token）
# 協定：stdin 一則 JSON、stdout 最後一行一則 JSON。
#     {"op": "resolve", "code": "abc123"}          → {"ok": true, "identity": "...", "oa": "...", "lang": "zh"}
#     {"op": "send", "identity": "...", "text": "…"} → {"ok": true|false, "unknown": bool, "message": "..."}
# ---------------------------------------------------------------------------

def _push_python() -> str:
    from hub import projects
    return str(getattr(projects.default_feedback_plugin(), "PUSH_PYTHON", "") or "")


def _push_script() -> Path | None:
    """plugin 的 PUSH_SCRIPT：絕對路徑，或相對 hub 的路徑。檔名一定要含 reply_push（guard_secrets 靠它擋 session 直接跑）。"""
    from hub import projects
    raw = str(getattr(projects.default_feedback_plugin(), "PUSH_SCRIPT", "") or "")
    if not raw:
        return None
    path = Path(raw).expanduser()
    path = path if path.is_absolute() else common.HUB_DIR / path
    return path if "reply_push" in path.name else None


def _call(payload: dict) -> dict:
    """stderr 只進 log、不回給 Discord 或 session：裡面可能有連線錯誤的細節。"""
    env = {"PATH": common.PATH, "HOME": str(Path.home()), "PYTHONUTF8": "1"}
    try:
        python = PUSH_PY or _push_python()
        script = PUSH_SCRIPT or _push_script()
        if not python or not script:
            return {"ok": False, "unknown": False,
                    "message": "沒有開回饋功能的專案，或 plugin 沒給 PUSH_PYTHON／PUSH_SCRIPT（檔名要含 reply_push）"}
        proc = subprocess.run([python, str(script)], input=json.dumps(payload), capture_output=True,
                              text=True, encoding="utf-8", timeout=PUSH_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "unknown": True, "message": f"{PUSH_TIMEOUT_S} 秒沒回應"}
    except OSError as exc:
        return {"ok": False, "unknown": False, "message": f"跑不起來（{type(exc).__name__}）"}
    if proc.stderr:
        print(common.scrub(proc.stderr[-1000:]), file=sys.stderr, flush=True)
    try:
        got = json.loads(proc.stdout.strip().splitlines()[-1])
        if isinstance(got, dict):
            return got
    except (ValueError, IndexError):
        pass
    return {"ok": False, "unknown": True, "message": f"push 程式異常（exit {proc.returncode}），看 hubd log"}


def send(entry: dict) -> dict:
    """真的推播。只有 hubd 在 owner 按了之後（claim 拿到 ok）才呼叫。"""
    return _call({"op": "send", "identity": entry["identity"], "text": entry["text"]})


def propose(code: str, text: str, why: str, channel: str | None, now: float, *,
            auto: dict | None = None, category: str = "") -> dict:
    """設計一則回覆、貼審稿卡。**這裡不會發送**。不成立就 raise ReplyError（對象查不到、內文不行、Discord 發不出去）。

    auto＝{"feedback_id", "code", "identity", "deny"}：reply worker 要求自動回覆（只有 event_channel 的 reply 角色會帶，
    值來自 workers.json 裡 hub 自己記的那則回饋——identity 是 watcher 從專案的回饋資料讀的完整 id，不是 worker 說了算）。
    代碼查到的人跟留回饋的人不同（後 6 碼撞號）→ 直接退回，連審稿卡都不貼（按了會送錯人）。
    條件都過就排 auto_at（從卡片貼出去之後才開始算），倒數到了由 hubd 的 take_one 送；沒過照舊等 owner 按，卡片寫原因。"""
    code = (code or "").strip().lower()
    if not CODE_RE.fullmatch(code):
        raise ReplyError("回覆代碼要是 6 碼小寫 hex（回饋／bug 通知最後一行，也就是 uid 後 6 碼）", "bad_code")
    text = (text or "").strip()
    pcode, problem = text_problem_code(text)
    if problem:
        raise ReplyError(problem, pcode)
    target = _call({"op": "resolve", "code": code})       # 查不到、token 沒設定都在這裡講，不要等 owner 按了才發現
    if not target.get("ok"):
        raise ReplyError(f"對象查不到：{target.get('message', '')}", "target_unknown")
    identity = str(target["identity"])
    if auto and auto.get("identity") and str(auto["identity"]) != identity:
        raise ReplyError("這個回覆代碼對到的不是留這則回饋的用戶（後 6 碼撞號）。不能從 mini 回，"
                         "請用 post_feedback_report(failed) 告訴 owner 自己到後台回", "other_person")
    rid = secrets.token_hex(4)
    category = (category or "").strip()
    if known_category(category) == "invalid":        # 模型自己編的分類：不存、不顯示（S6），當成沒給
        category = ""
    delay = max(0, int(common.setting("auto_user_reply_after_min") or 0)) * 60
    entry = {"id": rid, "state": "pending", "created_at": now, "code": code, "identity": identity,
             "oa": target.get("oa", ""), "lang": target.get("lang", ""), "text": text,
             "why": " ".join((why or "").split())[:MAX_WHY]}
    if category:
        entry["category"] = category
    if auto:
        risk = risk_reason(auto)
        if risk and (auto.get("flags") or auto.get("blocked") or (auto.get("risk") or ("",))[0] in ("blocked", "flags")):
            entry["warning"] = risk                     # 卡上寫出來：owner 審的時候要特別看
        if auto.get("worker"):
            entry["worker"] = str(auto["worker"])       # 倒數到了 take_one 要再查一次這個 worker（S3）
    with _locked() as data:
        _prune(data, now)
        if auto:
            fid = int(auto.get("feedback_id") or 0)
            entry["feedback_id"] = fid
            deny = str(auto.get("deny") or "")
            mcode, reason = ("once_or_followup", deny) if deny else auto_block_code(
                text, category, code, str(auto.get("code") or ""), data, now, feedback_id=fid, oa=entry["oa"],
                enabled=bool(common.setting("auto_user_reply")), same_person=bool(auto.get("identity")),
                risk=risk_reason(auto), no_auto_senders=_no_auto_senders())
            entry["auto_requested"] = True
            if reason:
                entry["manual_reason"] = reason
                entry["manual_code"] = mcode
            else:
                entry["auto_at"] = time.time() + delay      # 卡上顯示的時間；真正的在貼出去之後重算（只會更晚）
        data[rid] = entry
    dig = digest(identity, text)
    shown = card(entry)
    message_id = common.discord_post(shown, channel, buttons(rid, dig, auto=bool(entry.get("auto_at"))),
                                     ping_owner=common.headline_pings_owner(shown))
    if not message_id:
        with _locked() as data:
            data.pop(rid, None)
        raise ReplyError("Discord 發不出去，草稿沒有留下", "discord_failed")
    channel_id = str(channel or common.config().get("notify_channel_id") or "")
    stale = []
    shown = entry.get("auto_at")         # 卡片貼出去時的樣子（倒數卡或審稿卡）
    with _locked() as data:
        cur = data.get(rid) or {}
        cur.update(channel=channel_id, message_id=message_id)
        # 只看鎖裡最新的：貼卡的這段時間 owner 可能按了 /autoreply off（disable_pending 已經拿掉 auto_at），
        # 不能用手上的舊快照把倒數寫回去
        if cur.get("state") == "pending" and cur.get("auto_at"):
            cur["auto_at"] = max(cur["auto_at"], time.time() + delay)
        latest = dict(cur)
        entry["auto_at"] = cur.get("auto_at")
        entry["manual_reason"] = cur.get("manual_reason", "")
        # 只有自己還有效才取代別人，而且只取代比自己舊的（舊提案晚回來，不能把新的弄失效）
        for other_id, other in data.items() if cur.get("state") == "pending" else ():
            if (other_id != rid and other.get("state") == "pending" and other.get("identity") == identity
                    and other.get("created_at", 0) <= cur.get("created_at", 0)):
                stale.append((other.get("channel", ""), other.get("message_id", ""), card(other)))
                _close(other, "superseded", now)
    if shown and latest.get("state") == "pending" and not latest.get("auto_at"):
        # 貼的是倒數卡、但已經不能自動了：改成審稿卡（換按鈕）並 @owner
        common.discord_edit(channel_id, message_id, text=card(latest), components=buttons(rid, dig))
        common.discord_post(f"{common.owner_mention()}回覆用戶 …{code} 沒有自動送（{latest.get('manual_reason', '')}），"
                            "在上面那張卡按「送出」或「不要送」", channel_id, ping_owner=True)
    elif shown and latest.get("auto_at") and auto_head(latest["auto_at"]) != auto_head(shown):
        common.discord_edit(channel_id, message_id, text=card(latest))     # 跨過分鐘：卡上的時間跟著改（只會更晚）
    for old_channel, old_message, old_card in stale:     # 舊卡的按鈕拿掉，免得 owner 按到舊的（按了也會被擋）
        if old_channel and old_message:
            common.discord_edit(old_channel, old_message, components=[],
                                text=verdict.replace_headline(old_card, HEAD_SUPERSEDED))
    return {"id": rid, "code": code, "oa": entry["oa"], "lang": entry["lang"], "replaced": len(stale),
            "auto_at": entry.get("auto_at"), "manual_reason": entry.get("manual_reason", ""),
            "manual_code": cur.get("manual_code", "") if entry.get("manual_reason") else ""}


def _to_manual(entry: dict, reason: str) -> None:
    entry.pop("auto_at", None)
    entry["manual_reason"] = reason


def _risk_now(entry: dict, risk) -> str:
    """倒數到了、要送之前再查一次 worker（資安審查第一輪 S3）：提案之後才被擋的動作、owner 追問接回都在這裡看到。
    回傳不能送的原因；查不了（沒給 risk、草稿沒記 worker、查的時候出錯）一律當成不能送。"""
    if not entry.get("feedback_id"):
        return ""                                     # 不是回饋 worker 的草稿（Alex、具名 session 不會自動）
    if risk is None or not entry.get("worker"):
        return "hub 沒辦法確認處理這則回饋的 worker 狀態"
    try:
        code, why = risk(str(entry["worker"]))
    except Exception:  # noqa: BLE001 — 查不了＝不送
        return "hub 沒辦法確認處理這則回饋的 worker 狀態"
    return (str(why) or "處理這則回饋的 worker 狀態有疑慮") if code else ""


def take_one(now: float, risk=None) -> tuple[str, dict] | None:
    """hubd 每 30 秒反覆叫到 None：一次只拿**一則**倒數到了的自動回覆（後面的卡在前一則推播時還能取消）。
    回傳 ("send", 草稿)＝已經 pending → sending（跟 claim 一樣只拿得到一次）；
    ("manual", 草稿)＝到了才發現不能自動（開關關了、這位用戶剛收過、worker 之後被擋或被追問），改成等 owner 按，
    hubd 要重畫那張卡。risk＝workers.reply_risk（hubd 帶）；沒帶就沒有回饋草稿能自動送。
    卡片沒貼出去（沒有 message_id）的不送：owner 沒機會看到就不准自己發。"""
    enabled = bool(common.setting("auto_user_reply"))
    with _locked() as data:
        for rid, entry in data.items():
            if not (entry.get("state") == "pending" and entry.get("auto_at") and entry["auto_at"] <= now
                    and entry.get("message_id") and entry.get("identity") and entry.get("text")):
                continue
            if not enabled:
                _to_manual(entry, "倒數中你關掉了自動回覆")
                return "manual", dict(entry)
            if recently_replied(data, entry.get("code", ""), now, skip=rid):
                _to_manual(entry, "這位用戶 24 小時內已經收過（或正要收）回覆")
                return "manual", dict(entry)
            why = _risk_now(entry, risk)
            if why:
                _to_manual(entry, why)
                entry["manual_code"] = "risk_at_send"
                return "manual", dict(entry)
            entry.update(state="sending", pressed_at=now, auto_sent=True)
            return "send", dict(entry)
    return None


def hold_for_followup(worker: str, feedback_id: int, now: float) -> list[dict]:
    """owner 在 reply worker 的討論串追問：這則回饋還在倒數的草稿全部改成等他按（資安審查第二輪 S9）。
    比對 worker 名字或回饋 id（同一則回饋重開的 worker 也算）。回傳要重畫的卡。"""
    out = []
    with _locked() as data:
        for entry in data.values():
            if not (entry.get("state") == "pending" and entry.get("auto_at")):
                continue
            if entry.get("worker") == worker or (feedback_id and entry.get("feedback_id") == feedback_id):
                _to_manual(entry, "你在討論串追問了，改成等你自己按")
                entry["manual_code"] = "followup"
                out.append(dict(entry))
    return out


def disable_pending(now: float, reason: str = "你關掉了自動回覆") -> list[dict]:
    """/autoreply off、整套系統關了：還在倒數的全部改成等 owner 按。回傳要重畫的卡。"""
    out = []
    with _locked() as data:
        for entry in data.values():
            if entry.get("state") == "pending" and entry.get("auto_at"):
                _to_manual(entry, reason)
                out.append(dict(entry))
    return out


def reject_changed(rid: str, now: float) -> None:
    """自動送之前發現卡片跟狀態檔對不上：不送，關掉。"""
    with _locked() as data:
        if rid in data:
            _close(data[rid], "failed", now, result="卡片跟要送的內容對不上，沒送")


def stats(now: float, days: int = 7) -> dict:
    """/check 用：最近幾天自動回覆送了幾則、轉成審稿卡幾則、被 owner 擋下幾則。"""
    data = common.load_json(FILE, {})
    recent = [e for e in data.values() if now - e.get("created_at", 0) < days * 86400 and e.get("auto_requested")]
    return {"auto_sent": sum(1 for e in recent if e.get("auto_sent") and e.get("state") == "sent"),
            "manual": sum(1 for e in recent if e.get("manual_reason")),
            "held": sum(1 for e in recent if e.get("auto_at") and e.get("state") == "cancelled"),
            "failed": sum(1 for e in recent if e.get("auto_sent") and e.get("state") == "failed")}
