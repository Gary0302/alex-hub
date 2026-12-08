#!/usr/bin/env python3
"""alex-hub 儀表板：127.0.0.1:8780，經 `tailscale serve` 只開給自己的 tailnet。

    /            Alex 狀態（畫面改看遙控器）、worker、事件、各專案 issue、launchd；可傳訊息、重開、一鍵安全重載
    /sessions    這台機器上所有 Claude Code session
    /session     單一 session 的對話紀錄
    /logs        alex-hub 與 watcher 的 log：預設只看最近 24 小時、每行標時間、錯誤標紅（?all=1 看最後 150 行）
    /remote      終端遙控器（hub/remote.py）：看、操作 tmux 裡的 session；只給同一個 Tailscale 帳號的其他裝置
    /healthz     活著就回 ok（bin/reload 驗收、supervisor 看門狗用）

安全重載（POST /api/reload）跟遙控器同一套關卡：同一個 Tailscale 帳號的另一台裝置（remote.authorize）、
同源 Origin＋X-Alex-Remote＋JSON，再加次數限制。bin/reload 開在獨立的 tmux（hub-reload）裡跑，
它會重開儀表板自己，不能是這個行程的子行程。

誰能看（2026-12-03 第三批）：除了 /healthz 和 favicon，每一頁都跟遙控器同一套 remote.authorize——
同一個 Tailscale 帳號的**另一台**裝置；mini 自己的程式（Alex、worker、具名 session）一律拒絕，
不然它們讀得到這台所有 Claude 的對話紀錄（/session）、能往 Alex 送話（/send）、能重開 Alex（/restart）。
身分看 `tailscale whois`，不看 `Tailscale-User-Login` header（直接連進來的人可以自己帶）。
config.json 的 `dashboard_allowed_logins` 有設的話，whois 查到的帳號還要在名單裡。
POST 要同源 Origin（擋掉別的網頁偷送表單）。Host 不是這台機器的名字一律 403（remote.host_ok，擋 DNS rebinding）。
HTML 頁都帶 CSP（不載入外部的東西、不准被嵌、表單只能送回這裡）。
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import common, projects, reload as hub_reload, remote, sessions, supervisor, system, workers  # noqa: E402

_cache: dict[str, tuple[float, object]] = {}
HUB_ICON = Path(__file__).resolve().parent / "favicon-hub.png"     # owner 2026-12-03 給的圖（儀表板）
TERM_ICON = Path(__file__).resolve().parent / "favicon.svg"        # 終端機圖示（遙控器）
RELOAD_MIN_GAP_S = 180.0
RELOAD_PER_HOUR = 6
SYSTEM_MIN_GAP_S = 20.0             # 整套系統關／開：防連點
SYSTEM_PER_HOUR = 10
ENDED_WORKERS_SHOWN = 20
LOG_TAIL = 150
LOG_RECENT_H = 24
PAGE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
HUB_AGENTS = (supervisor.SUPERVISOR_LABEL, supervisor.DASHBOARD_LABEL, supervisor.HUBD_LABEL)

CSS = """
:root{color-scheme:light dark;--fg:#1d1d1f;--bg:#fafafa;--card:#fff;--mut:#6e6e73;--ok:#1a7f37;--bad:#cf222e;--warn:#9a6700;--line:#e5e5ea}
@media(prefers-color-scheme:dark){:root{--fg:#f2f2f7;--bg:#111;--card:#1c1c1e;--mut:#98989d;--line:#2c2c2e}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"PingFang TC",sans-serif;color:var(--fg);background:var(--bg)}
nav{display:flex;gap:16px;padding:12px 16px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg)}
nav a{color:var(--fg);text-decoration:none;font-weight:600}nav .who{margin-left:auto;color:var(--mut);font-weight:400;font-size:13px}
main{max-width:1100px;margin:0 auto;padding:16px;display:grid;gap:16px}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
h2{font-size:16px;margin:0 0 10px}table{width:100%;border-collapse:collapse;font-size:14px}
td,th{text-align:left;padding:6px 8px;border-top:1px solid var(--line);vertical-align:top}th{color:var(--mut);font-weight:500}
pre .err{color:#ff8a80}pre .old{color:#8b8b90}
details summary{cursor:pointer;color:var(--mut);margin-top:8px}
.big{display:inline-block;padding:10px 16px;border-radius:10px;border:1px solid var(--line);font-weight:600;text-decoration:none;margin:4px 8px 4px 0}
pre{margin:0;padding:10px;border-radius:8px;background:#000;color:#e6e6e6;font:12px/1.4 ui-monospace,Menlo,monospace;white-space:pre-wrap;word-break:break-all;max-height:520px;overflow:auto}
.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}.mut{color:var(--mut)}
form{display:flex;gap:8px;margin-top:10px}input[type=text]{flex:1;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font-size:15px}
button{padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg);font-weight:600}
.msg{border-top:1px solid var(--line);padding:8px 0}.msg .r{font-size:12px;color:var(--mut)}.tool{color:var(--warn);font:12px ui-monospace,Menlo,monospace}
.result{color:var(--mut);font:12px ui-monospace,Menlo,monospace;white-space:pre-wrap}.text{white-space:pre-wrap}
a{color:#0a66c2}
"""


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def cached(key: str, ttl: float, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        value = fn()
    except Exception as exc:
        value = {"error": f"{type(exc).__name__}: {exc}"}
    _cache[key] = (time.time(), value)
    return value


def fmt_ts(ts) -> str:
    if not ts:
        return ""
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, common.TZ_TAIPEI).strftime("%m-%d %H:%M")
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(common.TZ_TAIPEI).strftime("%m-%d %H:%M:%S")
    except ValueError:
        return str(ts)


def agent_state(label: str) -> str:
    proc = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return "沒裝"
    state = next((ln.split("=", 1)[1].strip() for ln in proc.stdout.splitlines()
                  if ln.strip().startswith("state =")), "?")
    last = next((ln.split("=", 1)[1].strip() for ln in proc.stdout.splitlines()
                 if ln.strip().startswith("last exit code =")), "")
    return f"{state}" + (f"（上次結束碼 {last}）" if last else "")


def project_issues(repo: str):
    out = common.run(["gh", "issue", "list", "-R", repo, "--label", projects.issue_label(repo), "--state", "open",
                      "--json", "number,title,labels,url,updatedAt", "--limit", "30"])
    return json.loads(out)


def page(title: str, body: str, who: str = "") -> bytes:
    return (f"<!doctype html><html lang=zh-Hant><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{esc(title)}</title>"
            f"<link rel=icon type=image/png href='/favicon.png'><link rel=apple-touch-icon href='/favicon.png'>"
            f"<style>{CSS}</style><nav><a href='/'>Alex Hub</a><a href='/sessions'>Sessions</a>"
            f"<a href='/logs'>Logs</a><a href='/remote'>Remote</a><span class=who>{esc(who)}</span></nav><main>{body}</main></html>").encode()


def overview() -> str:
    st = supervisor.status()
    ch = st["channel"]
    screen_label = {"ok": ("ok", "正常"), "dev_warning": ("warn", "卡在開發 channel 警告（supervisor 會按）"),
                    "trust_dialog": ("bad", "卡在資料夾信任確認，要人工處理"),
                    "permission_prompt": ("warn", "等權限確認（Discord 上也有按鈕）"),
                    "down": ("bad", "沒在跑")}.get(st["screen"], ("mut", st["screen"]))
    alive = "<span class=ok>● 活著</span>" if st["alive"] else "<span class=bad>● 沒在跑</span>"
    rows = [
        ("Session", f"{alive}　pid {esc(st['pid'])}　已跑 {esc(st['uptime_min'])} 分　30 分內重開 {st['restarts_30m']} 次"),
        ("畫面", f"<span class={screen_label[0]}>{esc(screen_label[1])}</span>"),
        ("alex_events", (f"<span class=ok>● 通</span>　自 {esc(fmt_ts(ch.get('since')))} 收到 {esc(ch.get('events'))} 則"
                         if ch.get("ok") else f"<span class=bad>● 不通</span> {esc(ch.get('error', ''))}")),
        ("進去看", "<a href='/remote?s=alex'>遙控器</a>　<code>ssh mini -t /opt/homebrew/bin/tmux attach -t alex</code>"),
    ]
    status_tbl = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)

    events = common.recent_events(25)
    ev_rows = "".join(
        f"<tr><td class=mut>{esc(fmt_ts(e.get('ts')))}</td><td>{esc(e.get('source'))}</td>"
        f"<td>{esc(e.get('kind'))}</td><td>{esc(e.get('title'))}</td></tr>" for e in events) \
        or "<tr><td class=mut>還沒有事件</td></tr>"

    proj_html = ""
    for key, proj in projects.having("issues").items():
        issues = cached(f"issues:{proj['repo']}", 60, lambda r=proj["repo"]: project_issues(r))
        if isinstance(issues, dict):
            issue_rows = f"<tr><td class=bad>{esc(issues.get('error'))}</td></tr>"
        else:
            issue_rows = "".join(
                f"<tr><td><a href='{esc(i['url'])}'>#{i['number']}</a></td>"
                f"<td>{esc(', '.join(sorted(lab['name'] for lab in i['labels'] if lab['name'] != proj['issues']['label'])) or '排隊中')}</td>"
                f"<td>{esc(i['title'])}</td></tr>" for i in issues) or f"<tr><td class=mut>沒有開著的 {esc(proj['issues']['label'])} issue</td></tr>"
        state_path = projects.watcher_state_path(proj)
        wstate = common.load_json(state_path, {}) if state_path else {}
        watcher = (f"上次正常 tick {esc(fmt_ts(wstate.get('last_ok_tick')))}　連續失敗 {esc(wstate.get('consecutive_failures', 0))}"
                   if wstate else "<span class=mut>watcher 還沒跑過</span>")
        proj_html += (f"<section><h2>{esc(proj.get('name', key))} <span class=mut>{esc(proj['repo'])}</span></h2>"
                      f"<p>{watcher}</p><table>{issue_rows}</table></section>")

    agents = "".join(f"<tr><td>{esc(lbl)}</td><td>{esc(agent_state(lbl))}</td></tr>"
                     for lbl in (*HUB_AGENTS, *projects.watcher_labels()))
    worker_html = workers_section()
    return f"""
{system_section()}
<section><h2>Alex 常駐 session</h2><table>{status_tbl}</table>
<form method=post action=/send><input type=text name=text placeholder="傳訊息給 Alex（經 alex_events）" required><button>送出</button></form>
<form method=post action=/restart onsubmit="return confirm('重開 Alex session？（會用 --continue 接回對話）')"><button>重開 session</button></form>
</section>
<section><h2>遙控器 <span class=mut>（看畫面、打字、開新的 session；要從自己的另一台裝置開）</span></h2>
<a class=big href='/remote?s=alex'>Alex 的遙控器</a><a class=big href='/remote'>全部 session</a>
</section>
{worker_html}
<section><h2>最近事件</h2><table>{ev_rows}</table></section>
{proj_html}
<section><h2>launchd</h2><table>{agents}</table></section>
{reload_section()}"""


def _worker_row(w: dict) -> str:
    return (f"<tr><td><a href='/worker?name={urllib.parse.quote(w['name'])}'>{esc(w['name'])}</a></td>"
            f"<td>#{esc(w.get('issue'))} {esc(w.get('mode'))}</td><td>{esc(w.get('model'))}／{esc(w.get('effort'))}</td>"
            f"<td class={'ok' if w.get('state') == workers.RUNNING else 'mut'}>{esc(w.get('state'))}</td>"
            f"<td class=mut>{esc(workers.usage_line(w))}</td></tr>")


def split_workers(reg: dict) -> tuple[list[dict], list[dict]]:
    """(在跑的, 結束的)，各自新的在前。結束的（做完、逾時、被關掉）收進預設摺起來的「已結束」。"""
    rows = sorted(reg.values(), key=lambda w: w.get("started_at", 0), reverse=True)
    running = [w for w in rows if w.get("state") == workers.RUNNING]
    return running, [w for w in rows if w.get("state") != workers.RUNNING]


def workers_section() -> str:
    running, ended = split_workers(workers.load())
    rows = "".join(_worker_row(w) for w in running) or "<tr><td class=mut>現在沒有 worker 在跑</td></tr>"
    old = ""
    if ended:
        shown = ended[:ENDED_WORKERS_SHOWN]
        more = f"（只列最近 {len(shown)} 個）" if len(ended) > len(shown) else ""
        old = (f"<details><summary>已結束 {len(ended)} 個{more}</summary>"
               f"<table>{''.join(_worker_row(w) for w in shown)}</table></details>")
    return (f"<section><h2>Worker <span class=mut>（每張 issue 一個全新 session；Discord /workers）</span></h2>"
            f"<table>{rows}</table>{old}</section>")


def reload_section() -> str:
    # 結果只寫 textContent；POST 跟遙控器一樣帶 X-Alex-Remote＋JSON（別的網頁送不出這種請求）
    return """<section><h2>安全重載 <span class=mut>（跟 bin/reload、Discord /reload 一樣：檢查程式碼 → 備份 → 重開 hubd、儀表板 → 驗收，結果貼 Alex 頻道）</span></h2>
<p class=mut>程式碼檢查沒過就不會重開。worker、具名 session 不受影響。儀表板會斷線幾秒，一分鐘後重新整理。要從自己的另一台裝置按。</p>
<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap"><button id=reload type=button>安全重載</button>
<label><input id=reloadAlex type=checkbox> 連 Alex 也重開（接回對話；它在跑會等它做完）</label><span id=reloadOut class=mut></span></div>
<script>
document.getElementById('reload').addEventListener('click',async()=>{
  const alex=document.getElementById('reloadAlex').checked, out=document.getElementById('reloadOut')
  if(!confirm(alex?'安全重載，連 Alex 也重開？':'安全重載 hub？'))return
  out.textContent='送出中…'
  try{const r=await fetch('/api/reload',{method:'POST',headers:{'Content-Type':'application/json','X-Alex-Remote':'1'},body:JSON.stringify({alex})})
      out.textContent=(await r.text()).slice(0,300)}catch(e){out.textContent='連不到儀表板（可能已經在重開）'}
})
</script></section>"""


def system_section() -> str:
    """整套系統一鍵關／開（hub/system.py）。關著的時候放最上面、大大的「開啟」。"""
    st = system.state()
    if st.get("off"):
        head = f"<span class=bad>關著</span> <span class=mut>（{esc(fmt_ts(st.get('since')))}，{esc(st.get('by') or '?')}）</span>"
        body = "<button id=sysOn type=button>開啟整套系統</button>"
    else:
        head = "<span class=ok>開著</span>"
        body = ("<button id=sysOff type=button>關閉整套系統</button>"
                "<label><input id=sysShutdown type=checkbox> 關完讓 mini 關機</label>")
    # 結果只寫 textContent；POST 跟遙控器一樣帶 X-Alex-Remote＋JSON
    return f"""<section><h2>整套系統 {head}</h2>
<p class=mut>關閉＝收掉 Alex、具名 session、worker（對話都留著），supervisor 不再自己開；hubd、儀表板照開，watcher 的事件排隊。要拔電、搭飛機前按。開機後按「開啟」（或 Discord <code>/system on</code>）。要從自己的另一台裝置按。</p>
<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">{body}<span id=sysOut class=mut></span></div>
<script>
async function sysPost(action, shutdown){{
  const out=document.getElementById('sysOut'); out.textContent='送出中…'
  try{{const r=await fetch('/api/system',{{method:'POST',headers:{{'Content-Type':'application/json','X-Alex-Remote':'1'}},body:JSON.stringify({{action,shutdown}})}})
      out.textContent=(await r.text()).slice(0,600); if(r.ok)setTimeout(()=>location.reload(),4000)}}catch(e){{out.textContent='連不到儀表板'}}
}}
const on=document.getElementById('sysOn'), off=document.getElementById('sysOff')
if(on)on.addEventListener('click',()=>sysPost('on',false))
if(off)off.addEventListener('click',()=>{{
  const sd=document.getElementById('sysShutdown').checked
  if(!confirm(sd?'關閉整套系統並讓 mini 關機？做到一半的 session 會被停（對話留著）':'關閉整套系統？做到一半的 session 會被停（對話留著）'))return
  sysPost('off',sd)
}})
</script></section>"""


def worker_page(name: str) -> str:
    w = workers.load().get(name)
    if not w:
        return "<section class=bad>沒有這個 worker</section>"
    live = w.get("state") == workers.RUNNING
    pane = supervisor.pane_text(80, target=name) if live else "（已結束）"
    return f"""
<section><h2>{esc(name)} <span class=mut>#{esc(w['issue'])} {esc(w['mode'])} · {esc(w['model'])}／{esc(w['effort'])} · {esc(w.get('state'))}</span></h2>
<p class=mut>{esc(workers.usage_line(w))}{' · 進去看：<code>ssh mini -t /opt/homebrew/bin/tmux attach -t ' + esc(name) + '</code>' if live else ''}</p>
<pre id=pane>{esc(pane)}</pre></section>
<script>
const live={'true' if live else 'false'};
if(live)setInterval(async()=>{{try{{const r=await fetch('/api/pane?s={urllib.parse.quote(name)}');if(r.ok){{const p=document.getElementById('pane');const atBottom=p.scrollTop+p.clientHeight>=p.scrollHeight-20;p.textContent=await r.text();if(atBottom)p.scrollTop=p.scrollHeight;}}}}catch(e){{}}}},5000);
document.getElementById('pane').scrollTop=1e9;
</script>"""


def sessions_page() -> str:
    rows = "".join(
        f"<tr><td class=mut>{esc(fmt_ts(s['mtime']))}</td>"
        f"<td><a href='/session?p={urllib.parse.quote(s['project'])}&id={urllib.parse.quote(s['id'])}'>"
        f"{esc(s['title'] or '（無標題）')}</a><div class=mut>{esc(s['cwd'] or s['project'])}</div></td>"
        f"<td class=mut>{s['size'] // 1024} KB</td></tr>" for s in sessions.list_sessions())
    return f"<section><h2>這台機器上的 Claude Code session</h2><table>{rows}</table></section>"


def session_page(project: str, sid: str) -> str:
    entries = sessions.read_transcript(project, sid)
    if not entries:
        return "<section>找不到這個 session。</section>"
    parts = []
    for e in entries:
        inner = []
        for b in e["blocks"]:
            cls = {"text": "text", "tool": "tool", "result": "result"}[b["kind"]]
            prefix = "🔧 " if b["kind"] == "tool" else ("↳ " if b["kind"] == "result" else "")
            inner.append(f"<div class={cls}>{esc(prefix + b['text'])}</div>")
        who = "owner／事件" if e["role"] == "user" else "Claude"
        parts.append(f"<div class=msg><div class=r>{esc(who)} · {esc(fmt_ts(e['ts']))}</div>{''.join(inner)}</div>")
    return f"<section><h2>{esc(sid)}</h2>{''.join(parts)}</section><script>window.scrollTo(0,1e9)</script>"


# 各 log 的時間戳：[2026-12-03T06:22:48+08:00]、[hubd 2026-12-03T06:20:06+08:00]、[11-30 05:53:31 台北]（watcher）
_ISO_TS = re.compile(r"^\[(?:[\w-]+ )?(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z)?)\]")
_MD_TS = re.compile(r"^\[(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2}) 台北\]")
_ERROR = re.compile(r"Traceback|Error\b|Exception\b|失敗|錯誤|✗|🔴|timed? ?out", re.I)


def line_time(line: str, now: float) -> float | None:
    """這一行開頭的時間（epoch）。沒有時間戳回 None。watcher 的格式沒有年份：比現在晚一天以上就是去年。"""
    m = _ISO_TS.match(line)
    if m:
        try:
            dt = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=common.TZ_TAIPEI)).timestamp()
    m = _MD_TS.match(line)
    if not m:
        return None
    mo, d, hh, mm, ss = (int(x) for x in m.groups())
    year = datetime.fromtimestamp(now, common.TZ_TAIPEI).year
    try:
        ts = datetime(year, mo, d, hh, mm, ss, tzinfo=common.TZ_TAIPEI).timestamp()
        if ts > now + 86400:
            ts = datetime(year - 1, mo, d, hh, mm, ss, tzinfo=common.TZ_TAIPEI).timestamp()
    except ValueError:
        return None
    return ts


def log_entries(lines: list[str], now: float) -> list[tuple[float | None, list[str], bool]]:
    """把 log 切成一筆一筆：有時間戳的那行＋後面沒時間戳的（traceback）。回傳 [(時間, 行, 是不是錯誤)]。
    最前面沒有時間戳的那幾行屬於更早的一筆，時間是 None（不知道多舊就當舊的）。"""
    out: list[tuple[float | None, list[str], bool]] = []
    for line in lines:
        ts = line_time(line, now)
        if ts is not None or not out:
            out.append((ts, [line], False))
        else:
            out[-1][1].append(line)
    return [(ts, rows, any(_ERROR.search(r) for r in rows)) for ts, rows, _ in out]


def _ago(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} 分鐘前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小時前"
    return f"{int(seconds // 86400)} 天前"


def log_section(path: Path, now: float, show_all: bool) -> tuple[str, int, float | None]:
    """一個 log 的區塊。預設只留最近 LOG_RECENT_H 小時（舊的錯誤不會一直掛著，看起來像現在壞了）。
    回傳 (html, 最近的錯誤筆數, 最近一筆錯誤的時間)。"""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL:]
    entries = log_entries(lines, now)
    cutoff = now - LOG_RECENT_H * 3600
    recent_errors = [ts for ts, _, err in entries if err and ts is not None and ts >= cutoff]
    last_error = max((ts for ts, _, err in entries if err and ts is not None), default=None)
    has_ts = any(ts is not None for ts, _, _ in entries)
    keep = entries if show_all or not has_ts else [e for e in entries if e[0] is not None and e[0] >= cutoff]
    body = []
    for ts, rows, err in keep:
        cls = "err" if err else ("old" if ts is None or ts < cutoff else "")
        text = esc("\n".join(rows))
        body.append(f"<span class={cls}>{text}</span>" if cls else text)
    mtime = path.stat().st_mtime
    head = f"最後寫入 {esc(fmt_ts(mtime))}（{_ago(now - mtime)}）"
    if last_error is not None:
        head += f"・最近一筆錯誤 {esc(fmt_ts(last_error))}（{_ago(now - last_error)}）"
    hidden = len(entries) - len(keep)
    if hidden:
        head += f"・更早的 {hidden} 筆沒顯示"
    if not has_ts:
        head += "・這個 log 沒有時間戳，照原樣列最後幾行"
    content = "\n".join(body) or f"（最近 {LOG_RECENT_H} 小時沒有新的紀錄）"
    return (f"<section><h2>{esc(path.name)} <span class=mut>{head}</span></h2><pre>{content}</pre></section>",
            len(recent_errors), last_error)


def logs_page(show_all: bool = False, now: float | None = None) -> str:
    now = time.time() if now is None else now
    files = sorted(common.LOG_DIR.glob("*.log")) + projects.watcher_logs()
    parts, summary = [], []
    for f in files:
        if not f.exists():
            continue
        block, n_err, _ = log_section(f, now, show_all)
        parts.append(block)
        summary.append(f"<span class={'bad' if n_err else 'ok'}>{esc(f.name)} {n_err}</span>")
    if not parts:
        return "<section>還沒有 log。</section>"
    switch = ("<a href='/logs'>只看最近</a>" if show_all
              else f"<a href='/logs?all=1'>看每個 log 最後 {LOG_TAIL} 行（含舊的）</a>")
    top = (f"<section><h2>最近 {LOG_RECENT_H} 小時的錯誤筆數</h2><p>{'　'.join(summary)}</p>"
           f"<p class=mut>紅字＝錯誤（traceback、失敗、Error…），灰字＝{LOG_RECENT_H} 小時以前。{switch}</p></section>")
    return top + "".join(parts)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _who(self) -> str:
        """authorize 剛查過的 Tailscale 帳號（快取裡的，不多打一次 whois）。"""
        hit = remote._whois_cache.get(self.client_address[0])
        return (hit[1] or "") if hit else ""

    def _allowed(self) -> bool:
        return remote.host_ok(self.headers.get("Host"))

    def _deny(self) -> str | None:
        """None＝可以看；否則是拒絕的理由。"""
        why = remote.authorize(self.client_address[0], self.connection.getsockname()[0])
        if why:
            return why
        allow = common.config().get("dashboard_allowed_logins")
        if allow and remote.whois(self.client_address[0]) not in allow:
            return "這個 Tailscale 帳號不在 dashboard_allowed_logins"
        return None

    def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", PAGE_CSP)
        self.end_headers()
        self.wfile.write(body)

    def _static(self, path: Path, ctype: str) -> None:
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _reload(self) -> None:
        """一鍵安全重載。關卡跟遙控器一樣（authorize＋同源＋自訂 header＋JSON），再加次數限制。"""
        why = self._deny()
        if why:
            return self._send(403, why.encode(), "text/plain; charset=utf-8")
        if not remote._browser_post_ok(self):
            return self._send(403, b"cross-site request refused", "text/plain")
        try:
            data = remote.read_json(self, 1024)
            alex = data.get("alex") is True
            remote.rate_gate("reload", RELOAD_MIN_GAP_S, RELOAD_PER_HOUR)
        except ValueError as exc:
            return self._send(400, str(exc).encode(), "text/plain; charset=utf-8")
        except remote.RateLimited as exc:
            return self._send(429, str(exc).encode(), "text/plain; charset=utf-8")
        print(f"[{common.now_taipei()}] 儀表板按了安全重載 來源={self.client_address[0]}{' 連 Alex' if alex else ''}",
              flush=True)
        self._send(200, hub_reload.start_detached(alex, "").encode(), "text/plain; charset=utf-8")

    def _system(self) -> None:
        """整套系統關／開。關卡跟安全重載一樣（authorize＋同源＋自訂 header＋JSON＋次數限制）。"""
        why = self._deny()
        if why:
            return self._send(403, why.encode(), "text/plain; charset=utf-8")
        if not remote._browser_post_ok(self):
            return self._send(403, b"cross-site request refused", "text/plain")
        try:
            data = remote.read_json(self, 1024)
            action = data.get("action")
            if action not in ("on", "off"):
                raise ValueError("action 只能是 on／off")
            remote.rate_gate("system", SYSTEM_MIN_GAP_S, SYSTEM_PER_HOUR)
        except ValueError as exc:
            return self._send(400, str(exc).encode(), "text/plain; charset=utf-8")
        except remote.RateLimited as exc:
            return self._send(429, str(exc).encode(), "text/plain; charset=utf-8")
        who = self._who() or self.client_address[0]
        print(f"[{common.now_taipei()}] 儀表板按了整套系統 {action} 來源={self.client_address[0]}", flush=True)
        if action == "off":
            text = system.turn_off(f"儀表板（{who}）", shutdown=data.get("shutdown") is True)
        else:
            text = system.turn_on(f"儀表板（{who}）", announce=True)
        self._send(200, text.replace("**", "").encode(), "text/plain; charset=utf-8")

    def _redirect(self, to: str) -> None:
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def do_GET(self):
        if not self._allowed():
            return self._send(403, b"forbidden", "text/plain")
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path in ("/favicon.png", "/favicon.ico", "/apple-touch-icon.png"):
            return self._static(HUB_ICON, "image/png")
        if url.path == "/favicon.svg":
            return self._static(TERM_ICON, "image/svg+xml")
        if url.path == "/healthz":
            return self._send(200, b"ok", "text/plain; charset=utf-8")
        if url.path == "/remote" or url.path.startswith("/remote/"):
            return remote.handle_get(self, url.path, q)
        why = self._deny()
        if why:
            return self._send(403, why.encode(), "text/plain; charset=utf-8")
        try:
            if url.path == "/":
                body = overview()
            elif url.path == "/api/pane":
                target = q.get("s", [""])[0]
                if target not in workers.running_names():   # 只給看在跑的 worker；Alex 的畫面改走遙控器（有身分檢查）
                    return self._send(404, b"no such worker", "text/plain")
                text = supervisor.pane_text(80, target=target)
                return self._send(200, text.rstrip().encode(), "text/plain; charset=utf-8")
            elif url.path == "/worker":
                body = worker_page(q.get("name", [""])[0])
            elif url.path == "/sessions":
                body = sessions_page()
            elif url.path == "/session":
                body = session_page(q.get("p", [""])[0], q.get("id", [""])[0])
            elif url.path == "/logs":
                body = logs_page(show_all=q.get("all", [""])[0] == "1")
            else:
                return self._send(404, b"not found", "text/plain")
        except Exception as exc:
            body = f"<section class=bad>出錯了：{esc(type(exc).__name__)}: {esc(exc)}</section>"
        self._send(200, page("Alex Hub", body, self._who()))

    def do_POST(self):
        if not self._allowed():
            return self._send(403, b"forbidden", "text/plain")
        if self.path.startswith("/remote/"):
            return remote.handle_post(self, urllib.parse.urlparse(self.path).path)
        if self.path == "/api/reload":
            return self._reload()
        if self.path == "/api/system":
            return self._system()
        why = self._deny()
        if why:
            return self._send(403, why.encode(), "text/plain; charset=utf-8")
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        host = self.headers.get("Host", "")
        # 一定要有同源的 Origin（或 Referer）：沒帶的不是瀏覽器表單（以前沒帶就放行）
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin") or not origin or \
                urllib.parse.urlparse(origin).netloc != host:
            return self._send(403, b"cross-site request refused", "text/plain")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._send(400, b"bad length", "text/plain")
        form = urllib.parse.parse_qs(self.rfile.read(min(length, 20_000)).decode("utf-8", "replace"))
        if self.path == "/send":
            text = (form.get("text") or [""])[0].strip()
            if text:
                who = self._who() or "dashboard"
                supervisor.send(f"（{who} 從 dashboard 傳來）{text}", source="dashboard")
        elif self.path == "/restart":
            supervisor.stop()
            time.sleep(1)
            supervisor.start()
        self._redirect("/")


def _serve_extra(host: str) -> None:
    """額外聽 Tailscale IP（tailnet 裡的裝置才連得到）。開機時 Tailscale 可能還沒起來，重試到成功。"""
    while True:
        try:
            httpd = ThreadingHTTPServer((host, common.DASHBOARD_PORT), Handler)
        except OSError as exc:
            print(f"[{common.now_taipei()}] 還不能聽 {host}:{common.DASHBOARD_PORT}（{exc}），30 秒後重試", flush=True)
            time.sleep(30)
            continue
        print(f"[{common.now_taipei()}] dashboard on http://{host}:{common.DASHBOARD_PORT}", flush=True)
        httpd.serve_forever()


def main() -> None:
    remote.start_background()
    for host in common.config().get("dashboard_extra_binds", []):
        threading.Thread(target=_serve_extra, args=(host,), daemon=True).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", common.DASHBOARD_PORT), Handler)
    print(f"[{common.now_taipei()}] dashboard on http://127.0.0.1:{common.DASHBOARD_PORT}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
