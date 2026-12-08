#!/usr/bin/env python3
"""Discord 的狀態面板：mini 與各 session 的即時狀態。一則訊息（幾個 embed），hubd 每 30 秒改一次。

放在名字叫 `status` 的頻道（owner 10/27：「另開一個只放狀態的頻道」、樣式照 Uptime Kuma 的 embed、少用 emoji）：
hubd 找到那個頻道就自己把面板開在那裡；被刪掉會再開一則。沒有那個頻道時 /status 開在打指令的頻道。

不花 token、不查 DB：只看 tmux 畫面、對話紀錄的 usage、supervisor／watcher 的狀態檔、
上一次巡檢存下來的燈號（巡檢本身由 supervisor 每 patrol_min 分鐘跑）。時間用 Discord 的
<t:…:R>，不用改訊息也會自己走。「更新」那個時間停住不動＝hubd 掛了。

    status.py     印一次（跟 Discord 上的一樣）
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import claude_state, common, named, projects, session_ctl, supervisor, system, workers  # noqa: E402
from hub import issues as issues_mod  # noqa: E402  （issues() 是這裡收集用的函式名，模組換個名字）

GREEN = "🟢"
DOTS = {"ok": "🟢", "warn": "🟡", "bad": "🔴", "busy": "🔵", "off": "⚪"}
MARK_LEVEL = {"🟢": "ok", "🟡": "warn", "🔴": "bad"}
COLORS = {"ok": 0x5865F2, "warn": 0xF0B232, "bad": 0xED4245}      # 全綠是藍色（跟 Uptime Kuma 一樣），有黃／紅就變色
LABELS = {"site": "網站", "deploy": "部署", "db": "DB", "alerts": "告警", "watcher": "watcher"}   # 其他 key 原樣顯示
# supervisor 會自己按的是黃；要 owner 動手的是紅
SCREEN_NOTE = {"dev_warning": ("warn", "開發 channel 警告（supervisor 一分鐘內會按掉）"),
               "trust_dialog": ("bad", "卡在資料夾信任框，要你自己按"),
               "permission_prompt": ("bad", "在等權限確認")}
ISSUES_TTL_S = 300
THREAD_LOOKUPS_PER_ROUND = 5      # 面板每輪最多查幾個討論串開不開（每個最多等 10 秒）

_usage_cache: dict[str, tuple[tuple, dict | None]] = {}
_issues_cache: dict[str, tuple[float, list | None]] = {}


# ---------------------------------------------------------------------------
# 收集
# ---------------------------------------------------------------------------

def _sh(*argv: str) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


_last_cache: dict[str, tuple[tuple, float]] = {}


def _last(path: Path | None) -> float | None:
    """對話最後真的有動靜的時間（supervisor.last_activity）。不能用 mtime：閒著的 Claude Code 也會一直
    往檔案補中繼資料，實測 mtime 82 小時前、真的最後講話是 195～527 小時前（2026-11-20 審查）。沒變就用上次的。"""
    if not path:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    key = (st.st_size, st.st_mtime)
    hit = _last_cache.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    last = supervisor.last_activity(path) or st.st_mtime
    _last_cache[str(path)] = (key, last)
    return last


def _usage(path: Path | None) -> dict | None:
    """transcript_usage 要讀整份對話紀錄（Alex 的有好幾 MB），沒變就用上次的。"""
    if not path:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    key = (st.st_size, st.st_mtime)
    hit = _usage_cache.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    use = common.transcript_usage(path)
    _usage_cache[str(path)] = (key, use)
    return use


def _iso_ts(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value)).timestamp() if value else None
    except ValueError:
        return None


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def host() -> dict:
    boot = re.search(r"sec = (\d+)", _sh("/usr/sbin/sysctl", "-n", "kern.boottime"))
    mem = re.search(r"(\d+)%", _sh("/usr/bin/memory_pressure", "-Q"))
    return {"boot": int(boot.group(1)) if boot else None, "load": os.getloadavg()[0],
            "cores": os.cpu_count() or 1, "mem_free": int(mem.group(1)) if mem else None,
            "disk_free_gb": shutil.disk_usage(Path.home()).free / 2**30,   # 跟 named.MIN_FREE_DISK_GB 同單位
            "claude": len(_sh("/usr/bin/pgrep", "-a", "-x", "claude").split())}


def _session(kind: str, name: str, tmux: str | None, alive: bool, path: Path | None, model: str,
             effort: str, *, window: int | None = None, since: float | None = None, extra: str = "") -> dict:
    busy, doing = False, ""
    if alive:
        busy, tail = session_ctl.peek(tmux, lines=8)
        doing = doing_line(tail) if busy else ""
    use = _usage(path)
    snap = claude_state.snapshot(path.stem if path else None)
    return {"kind": kind, "name": name, "alive": alive, "busy": busy, "doing": doing,
            "last": _last(path), "context": use["context"] if use else None,
            "window": claude_state.context_window(path.stem if path else None, window),
            "model": model, "effort": effort, "since": since, "extra": extra,
            "cache": claude_state.cache_state(snap, time.time()), "goal": claude_state.goal(path)}


def doing_line(tail: str) -> str:
    """輸入框上面幾行裡的 spinner 那一行（「✳ Fiddle-faddling… (1m 3s · …)」）；沒有就最後一行，但不要 Tip。"""
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip() and not ln.strip().startswith("⎿  Tip:")]
    for line in reversed(lines):
        if session_ctl._SPINNER.search(line) or any(m in line for m in session_ctl.BUSY_MARKERS):
            return line
    return lines[-1] if lines else ""


def sessions() -> list[dict]:
    # 畫面要當下看：supervisor.json 的 screen 是它上一輪（最多 1 分鐘前）的，重開後會短暫停在 dev_warning
    alive = supervisor.alive()
    screen = supervisor.screen_state(supervisor.pane_text(40)) if alive else "down"
    sv = supervisor.load_state()
    extra = "" if screen in ("ok", "down") else screen
    sid = sv.get("alex_session_id")
    path = common.transcript_dir(common.SESSION_DIR) / f"{sid}.jsonl" if isinstance(sid, str) else None
    out = [_session("alex", "Alex", None, alive, path if path and path.exists() else common.alex_transcript(),
                    common.setting("alex_model"), common.setting("alex_effort"),
                    window=int(common.setting("alex_context_window")), extra=extra)]
    out[0]["discord_down"] = alive and sv.get("discord_ok") is False   # supervisor 每分鐘看一次；兩分鐘後還不在會重開 Alex
    out[0]["system_off"] = system.is_off()
    for w in sorted(workers.load().values(), key=lambda w: w.get("started_at", 0)):
        if w.get("state") != workers.RUNNING:
            continue
        what = ("追問" if w.get("resumed_at") else {"fix": "修", "reply": "回饋"}.get(w["mode"], "診斷"))
        where = f" <#{w['channel_id']}>" if w.get("channel_id") else ""
        out.append(_session("worker", w["name"], w["name"], workers._alive(w["name"]), workers.transcript(w),
                            w["model"], w["effort"], since=w.get("resumed_at") or w["started_at"],
                            extra=f"{workers.ref(w)} {what}{where}"))
    for s in sorted(named.load().values(), key=lambda s: s.get("started_at", 0)):
        if s.get("state") != named.ACTIVE:
            continue
        tmux = named.tmux_name(s["name"])
        out.append(_session("session", s["name"], tmux, named._alive(tmux), named.transcript(s),
                            s["model"], s["effort"], extra=f"<#{s['channel_id']}>"))
    return out


def services() -> dict:
    sv = supervisor.load_state()
    watchers, patrols = [], []
    for key, proj in common.projects().items():
        name = proj.get("name", key)
        state_path = projects.watcher_state_path(proj)
        if not state_path:
            continue
        ws = common.load_json(state_path, {})
        watchers.append({"name": name, "last_ok": _iso_ts(ws.get("last_ok_tick")),
                         "failures": int(ws.get("consecutive_failures") or 0)})
    for key in projects.checks():
        ps = (sv.get("patrol") or {}).get(key, {})
        patrols.append({"name": common.projects().get(key, {}).get("name", key), "items": ps.get("items"),
                        "ok_at": ps.get("ok_at"), "offline_at": ps.get("offline_at"),
                        "broken": bool(ps.get("broken_notified"))})
    try:
        with urllib.request.urlopen(f"http://{common.EVENT_HOST}:{common.INTAKE_PORT}/health", timeout=2) as resp:
            hubd = json.loads(resp.read() or b"{}")
    except Exception:  # noqa: BLE001
        hubd = {}
    return {"hubd": bool(hubd.get("ok")), "discord": bool(hubd.get("discord")),
            "supervisor_at": sv.get("checked_at"), "channel_ok": sv.get("channel_ok"),
            "dashboard": _port_open(common.DASHBOARD_PORT), "watchers": watchers, "patrols": patrols,
            "patrol_min": int(common.setting("patrol_min") or 0), "system": system.state()}


def _issue_rows(repo: str) -> list | None:
    hit = _issues_cache.get(repo)
    if hit and time.time() - hit[0] < ISSUES_TTL_S:
        return hit[1]
    rows = issues_mod.open_issues(repo)       # 讀不到＝None：面板顯示讀不到，照樣更新
    _issues_cache[repo] = (time.time(), rows)
    return rows


def issues() -> list[dict]:
    reg = workers.load()
    now = time.time()
    fetched = 0
    out = []
    for key, proj in projects.having("issues").items():
        rows = _issue_rows(proj["repo"]) if proj.get("repo") else None
        items = None
        if rows is not None:
            items = issues_mod.panel(rows, proj["repo"], reg, now)
            for item in items:            # 藏起來的討論串連過去是 unknown：只附還開著的（GitHub 連結一定有）
                if not item["thread"] or item["old"]:
                    item["thread"] = None
                    continue
                fetch = fetched < THREAD_LOOKUPS_PER_ROUND
                fetched += 0 if issues_mod.thread_cached(item["thread"], now) else 1
                if not issues_mod.thread_open(item["thread"], now, fetch=fetch):
                    item["thread"] = None
        out.append({"name": proj.get("name", key), "items": items})
    return out


def _waiting() -> list[dict]:
    from hub import threads            # 在這裡才 import：threads 要 Discord 和 merge，面板的其他部分不需要
    return threads.waiting_items()


def collect() -> dict:
    data: dict = {}
    for key, fn in (("host", host), ("sessions", sessions), ("services", services), ("issues", issues),
                    ("waiting", _waiting), ("plan", lambda: claude_state.plan(claude_state.snapshots()))):
        try:
            data[key] = fn()
        except Exception as exc:  # noqa: BLE001 — 一塊壞掉不能讓整個面板停
            data[key] = {"error": f"{type(exc).__name__}: {exc}"[:120]}
    return data


# ---------------------------------------------------------------------------
# 排版（純函式，有測試）：每一塊一個 embed，一行一項「● | 名稱 — 細節」
# ---------------------------------------------------------------------------

def _dur(seconds: float) -> str:
    seconds = max(0, seconds)
    if seconds >= 86400:
        return f"{seconds / 86400:.0f} 天"
    if seconds >= 3600:
        return f"{seconds / 3600:.0f} 小時"
    return f"{seconds / 60:.0f} 分"


def _rel(ts: float | None) -> str:
    return f"<t:{int(ts)}:R>" if ts else "—"


def _row(level: str, name: str, detail: str = "") -> tuple[str, str]:
    return level, f"{DOTS[level]} | {name}" + (f" — {detail}" if detail else "")


def _embed(title: str, rows: list[tuple[str, str]], now: float) -> dict:
    levels = {lvl for lvl, _ in rows}
    worst = "bad" if "bad" in levels else "warn" if "warn" in levels else "ok"
    desc = "\n".join(text for _, text in rows) or "—"
    return {"title": title, "description": desc[:4000], "color": COLORS[worst],
            "footer": {"text": "最後更新"},
            "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat()}


def _broken(title: str, block, now: float) -> dict | None:
    if isinstance(block, dict) and "error" in block:
        return _embed(title, [_row("bad", "讀不到", block["error"])], now)
    return None


def _host_rows(h: dict, now: float) -> list[tuple[str, str]]:
    return [
        _row("warn" if h["load"] > h["cores"] * 1.5 else "ok", "負載", f"{h['load']:.1f} / {h['cores']} 核"),
        _row("ok" if h.get("mem_free") is None or h["mem_free"] >= named.MIN_FREE_MEM_PCT else "warn", "記憶體",
             f"剩 {h['mem_free']}%" if h.get("mem_free") is not None else "?"),
        _row("ok" if h["disk_free_gb"] >= 2 * named.MIN_FREE_DISK_GB else "warn", "磁碟", f"剩 {h['disk_free_gb']:.0f} GB"),
        _row("ok", "開機", (f"{_dur(now - h['boot'])}" if h.get("boot") else "?") + f" · Claude Code {h['claude']} 個"),
    ]


def _service_rows(s: dict, now: float) -> list[tuple[str, str]]:
    sup_ok = bool(s.get("supervisor_at")) and now - s["supervisor_at"] < 180
    off = s.get("system") or {}
    rows = [_row("off", "系統", f"關著（{_rel(off.get('since'))}，{off.get('by') or '?'}）· `/system on` 打開")] if off.get("off") else []
    rows += [
        _row("ok" if s.get("discord") else "warn" if s.get("hubd") else "bad", "hubd",
             "Discord 連著" if s.get("discord") else "活著、Discord 沒連上" if s.get("hubd") else "沒回應"),
        _row("ok" if sup_ok else "bad", "supervisor", f"上次 {_rel(s.get('supervisor_at'))}"),
        _row("off", "alex_events", "系統關著") if off.get("off") else
        _row("ok" if s.get("channel_ok") else "bad", "alex_events", "通" if s.get("channel_ok") else "不通"),
        _row("ok" if s.get("dashboard") else "bad", "儀表板", common.dashboard_url()),
    ]
    for w in s.get("watchers", []):
        fresh = w["last_ok"] and now - w["last_ok"] < supervisor.WATCHER_STALE_S
        # 一次網路抖動（gh 503、DB 逾時）不變色：連續失敗到 WATCHER_WARN_FAILURES 才黃，太久沒成功才紅
        level = "bad" if not fresh else "warn" if w["failures"] >= supervisor.WATCHER_WARN_FAILURES else "ok"
        rows.append(_row(level, f"{w['name']} watcher", f"上次 {_rel(w['last_ok'])}"
                         + (f" · 連續失敗 {w['failures']}" if w["failures"] else "")))
    return rows


def _session_row(x: dict, now: float) -> tuple[str, str]:
    name = "Alex" if x["kind"] == "alex" else x["name"]
    tail = []
    if x["kind"] != "alex" and x["extra"]:
        tail.append(x["extra"])
    if x["kind"] == "worker" and x.get("since"):
        tail.append(f"開了 {_dur(now - x['since'])}")
    if x["context"] is not None:
        ctx = common.fmt_k(x["context"])
        if x.get("window"):
            ctx += f" / {common.fmt_k(x['window'])}（{x['context'] / x['window']:.0%}）"
        tail.append(ctx)
    tail.append(f"{x['model']}／{x['effort']}")
    if x.get("cache"):
        tail.append(x["cache"][1])
    goal = claude_state.goal_text(x.get("goal"))
    if goal:
        tail.insert(0, goal.replace("`", "'"))
    if not x["alive"]:
        level, state = (("off", "沒開（下一則訊息會接回）") if x["kind"] == "session"
                        else ("off", "系統關著") if x.get("system_off") else ("bad", "沒在跑"))
    elif x["kind"] == "alex" and x["extra"]:
        level, state = SCREEN_NOTE.get(x["extra"], ("bad", f"畫面卡在 {x['extra']}"))
    elif x["busy"]:
        doing = x["doing"].replace("`", "'")
        doing = doing if len(doing) <= 60 else doing[:59] + "…"
        level, state = "busy", "執行中" + (f"「{doing}」" if doing else "")
    else:
        level, state = "ok", f"閒置，{_rel(x['last'])}" if x["last"] else "閒置"
    if x.get("discord_down"):
        level = "bad"
        tail.insert(0, "Discord plugin 不在：收不到 Discord（supervisor 會重開）")
    return _row(level, name, " · ".join([state, *tail]))


def _project_rows(p: dict, every_min: int, issues_block: dict | None) -> list[tuple[str, str]]:
    rows = []
    if p["broken"]:
        rows.append(_row("bad", "巡檢", "跑不起來（看 supervisor.log）"))
    elif not p["items"]:
        rows.append(_row("off", "巡檢", f"還沒跑過（每 {every_min} 分鐘）" if every_min else "關著（patrol_min＝0）"))
    else:
        rows += [_row(MARK_LEVEL.get(mark, "warn"), text) for _key, mark, text in p["items"]]
        offline = (p.get("offline_at") or 0) > (p.get("ok_at") or 0)
        rows.append(_row("warn" if offline else "ok", "巡檢", f"上次 {_rel(p['ok_at'])}"
                         + (f" · {_rel(p['offline_at'])} 外網不通，沒判定" if offline else "")))
    if issues_block is not None:
        items = issues_block["items"]
        if items is None:
            rows.append(_row("warn", "autofix issue", "讀不到（gh）"))
        elif not items:
            rows.append(_row("ok", "autofix issue", "沒有開著的"))
        for i in [i for i in items or [] if not i["old"]]:
            rows.append(_row(i["level"], f"{issues_mod.link(i)} {i['state']}",
                             " · ".join(x for x in (f"<#{i['thread']}>" if i["thread"] else "",
                                                    _rel(i["since"]) if i["decide"] else "") if x)))
        old = [i for i in items or [] if i["old"]]
        if old:
            rows.append(_row("warn", f"{len(old)} 張舊單等你決定",
                             "、".join(issues_mod.link(i) for i in old) + "（每天的清單有按鈕）"))
    return rows


def render(data: dict, now: float) -> list[dict]:
    """→ Discord embed（dict）清單：Mac mini、Hub、Claude Code、各專案。"""
    h, sv, ss, iss = data.get("host"), data.get("services"), data.get("sessions"), data.get("issues")
    out = []
    waiting = data.get("waiting")
    urgent = [w for w in waiting if w.get("urgent")] if isinstance(waiting, list) else []
    if urgent:                          # 只有真的該他動手才出現：沒有這一塊＝不用看任何討論串
        out.append(_embed("等你", [_row("warn", f"<#{w['thread']}>", w["reason"]) for w in urgent], now))
    out.append(_broken("Mac mini", h, now) or _embed("Mac mini", _host_rows(h, now), now))
    sv_bad = _broken("Hub", sv, now)
    out.append(sv_bad or _embed("Hub", _service_rows(sv, now), now))
    plan = data.get("plan") if isinstance(data.get("plan"), dict) and "error" not in data["plan"] else None
    plan_line = claude_state.plan_text(plan, now)
    head = [_row(claude_state.plan_level(plan, now), "方案用量", plan_line)] if plan_line else []
    out.append(_broken("Claude Code", ss, now) or _embed("Claude Code", head + [_session_row(x, now) for x in ss], now))
    if not sv_bad:
        by_name = {} if isinstance(iss, dict) else {b["name"]: b for b in iss}
        for p in sv["patrols"]:
            out.append(_embed(p["name"], _project_rows(p, sv["patrol_min"], by_name.get(p["name"])), now))
    return out[:10]


def as_text(embeds: list[dict]) -> str:
    return "\n\n".join(f"**{e['title']}**\n{e['description']}" for e in embeds)


def embeds() -> list[dict]:
    out = render(collect(), time.time())
    for e in out:
        e["description"] = common.scrub(e["description"])
    return out


if __name__ == "__main__":
    print(as_text(embeds()))
