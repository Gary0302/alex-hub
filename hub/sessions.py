"""讀這台機器上所有 Claude Code session 的對話紀錄（~/.claude/projects/*/*.jsonl）。"""
from __future__ import annotations

import json
import re
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")


def _first_user_text(path: Path, max_lines: int = 80) -> tuple[str, str]:
    """(標題, cwd)。標題取第一則真正由人打的訊息。"""
    title, cwd = "", ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= max_lines:
                    break
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                cwd = cwd or entry.get("cwd", "")
                if entry.get("type") == "summary" and entry.get("summary"):
                    title = title or entry["summary"]
                if title or entry.get("type") != "user":
                    continue
                content = (entry.get("message") or {}).get("content")
                text = content if isinstance(content, str) else " ".join(
                    b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
                text = text.strip()
                if text and not text.startswith("<"):
                    title = text
    except OSError:
        pass
    return title[:140], cwd


def list_sessions(limit: int = 150) -> list[dict]:
    files = sorted(PROJECTS.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    out = []
    for f in files:
        st = f.stat()
        title, cwd = _first_user_text(f)
        out.append({"project": f.parent.name, "id": f.stem, "mtime": st.st_mtime,
                    "size": st.st_size, "title": title, "cwd": cwd})
    return out


def transcript_path(project: str, sid: str) -> Path | None:
    if not (_SAFE.match(project or "") and _SAFE.match(sid or "")):
        return None
    path = (PROJECTS / project / f"{sid}.jsonl").resolve()
    if PROJECTS.resolve() not in path.parents or not path.exists():
        return None
    return path


def _blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"kind": "text", "text": content}]
    out = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text" and b.get("text", "").strip():
            out.append({"kind": "text", "text": b["text"]})
        elif t == "tool_use":
            inp = json.dumps(b.get("input", {}), ensure_ascii=False)
            out.append({"kind": "tool", "text": f"{b.get('name', '?')} {inp[:600]}"})
        elif t == "tool_result":
            c = b.get("content")
            if isinstance(c, list):
                c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
            out.append({"kind": "result", "text": str(c or "")[:800]})
    return out


def read_transcript(project: str, sid: str, limit: int = 400) -> list[dict]:
    path = transcript_path(project, sid)
    if path is None:
        return []
    entries = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("type") not in ("user", "assistant"):
                continue
            blocks = _blocks((entry.get("message") or {}).get("content"))
            if blocks:
                entries.append({"role": entry["type"], "ts": entry.get("timestamp", ""), "blocks": blocks})
    return entries[-limit:]
