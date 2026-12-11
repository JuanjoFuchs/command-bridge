"""A lane's past sessions, as entries filtered by kind: what `command-bridge history` prints.

JJ: agents now start NEW sessions instead of resuming old ones, so each needs
"a way ... per lane, per agent, to show a structured way to filter prompts, agent responses, and filter out tool
calls, tool responses" and to wake "with history without filling up its context window dramatically". Built on the
fleet view's reader, not a second one ("reuse as much as possible all the logic that we have done for the
gatherer"): the registry maps a lane to its sessions, and a tool call is read with the fleet's own command parser
(`normalize_command`), result text (`_result_text`) and session-ended note (`SESSION_ENDED`). The fleet COUNTS each
line; this keeps the line. Deterministic, no model (AGENTS.md); a model over it is the caller's own tooling.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import Any

from . import fleet

KINDS = ("prompts", "text", "tools", "results")
DEFAULT_KINDS = frozenset({"prompts", "text"})
_KIND_OF = {"prompts": "prompt", "text": "text", "tools": "tool", "results": "result"}
DEFAULT_LAST = 3
DEFAULT_MAX_BYTES = 4000
"""About 1,000 tokens: enough for a boot to see what each recent session was about, small enough to read whole."""
DEFAULT_WIDTH = 400
"""Characters per entry; a longer one is cut and says by how much (`cut_chars`)."""

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_PASTED = re.compile(r"<pasted_content[^>]*>(.*?)</pasted_content[^>]*>", re.S)
# What the harness writes as a user message: not something he or a launcher typed.
_INJECTED = ("This session is being continued from a previous conversation", "Caveat: The messages below",
             "[Request interrupted")


def _prompt_text(content: Any) -> str | None:
    """His (or a launcher's) typed prompt from a user message's content, or None for harness text."""
    if isinstance(content, list):
        content = "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    t = _PASTED.sub(lambda m: m.group(1), _REMINDER.sub("", content)).strip()
    if not t or t.startswith("<") or t.startswith(_INJECTED):
        return None
    return t


def _call_text(name: str, inp: dict) -> str:
    """One line for a tool call: the file, the command or the pattern it was given."""
    if name in fleet.FILE_TOOLS:
        return str(inp.get(fleet.FILE_TOOLS[name][1]) or "")
    if name in ("Bash", "PowerShell"):
        return str(inp.get("command") or "")
    if name in ("Grep", "Glob"):
        return str(inp.get("pattern") or "")
    if name in ("Agent", "Task"):
        return f"{inp.get('subagent_type') or ''}: {inp.get('description') or ''}".strip(": ")
    return json.dumps(inp, ensure_ascii=False)


def _matches_tool(want: str, name: str, call: str) -> bool:
    """`--tool git` is the tool's name or, for a shell call, a command it runs, read as the fleet view reads it."""
    want = want.lower()
    if name.lower() == want:
        return True
    return name in ("Bash", "PowerShell") and any(c == want for c, _ in fleet.normalize_command(call))


def _clock(ts: str | None) -> str | None:
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def entries(log_path: str, kinds: set[str] | frozenset[str] = DEFAULT_KINDS, grep: str | None = None,
            tool: str | None = None, width: int = DEFAULT_WIDTH) -> list[dict[str, Any]]:
    """The session log as entries in order: `prompt` (his typed text), `text` (the agent's reply), `tool` (a call),
    `result` (what a call returned). Thinking, harness text and the request copies are never entries."""
    want = {_KIND_OF[k] for k in kinds}
    calls: dict[str, tuple[str, str]] = {}       # tool_use id -> (name, call text), for the result that answers it
    out: list[dict[str, Any]] = []
    needle = grep.lower() if grep else None

    def add(kind: str, text: str, ts: str | None, name: str | None = None, call: str = "") -> None:
        if kind not in want or not text.strip():
            return
        if tool and not (name and _matches_tool(tool, name, call)):
            return
        if needle and needle not in text.lower():
            return
        e: dict[str, Any] = {"t": _clock(ts), "kind": kind}
        if name:
            e["tool"] = name
        if len(text) > width:
            e["text"], e["cut_chars"] = text[:width], len(text) - width
        else:
            e["text"] = text
        out.append(e)

    try:
        fh = open(log_path, encoding="utf-8", errors="replace")
    except OSError:
        return out
    with fh:
        for line in fh:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            typ = o.get("type")
            if typ not in ("user", "assistant") or o.get("isMeta") or o.get("isSidechain"):
                continue
            ts = o.get("timestamp")
            content = (o.get("message") or {}).get("content")
            if typ == "user":
                blocks = content if isinstance(content, list) else []
                results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
                for b in results:
                    text = fleet._result_text(b.get("content"))
                    if text.lstrip().startswith(fleet.SESSION_ENDED):
                        continue                     # the harness's "session ended" note: no output
                    name, call = calls.get(b.get("tool_use_id") or "", ("", ""))
                    add("result", text, ts, name or None, call)
                if not results:
                    p = _prompt_text(content)
                    if p:
                        add("prompt", p, ts)
                continue
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    add("text", b.get("text") or "", ts)
                elif b.get("type") == "tool_use":
                    name, inp = str(b.get("name") or ""), b.get("input") or {}
                    call = _call_text(name, inp if isinstance(inp, dict) else {})
                    if b.get("id"):
                        calls[b["id"]] = (name, call)
                    add("tool", call, ts, name, call)
    return out


def _title(log_path: str) -> str | None:
    """The recap Claude Code stored for the session (its last `ai-title`), read off the log's lines."""
    title = None
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"ai-title"' in line[:80]:
                    try:
                        title = json.loads(line).get("aiTitle") or title
                    except ValueError:
                        pass
    except OSError:
        return None
    return title


TITLE_SCAN_DAYS = 14
"""How far back the title scan looks. The registry holds older sessions; this catches the ones it never got."""
TITLE_SCAN_BYTES = 256 * 1024
"""`/rename` writes the title near a log's start (the launcher sends it before the boot prompt) and repeats it."""


def _config_dirs() -> list[str]:
    """Every Claude Code account on this machine (`~/.claude`, `~/.claude-<profile>`, ...) that holds session logs."""
    home = os.path.expanduser("~")
    try:
        names = os.listdir(home)
    except OSError:
        return []
    return [os.path.join(home, n) for n in sorted(names)
            if n.startswith(".claude") and os.path.isdir(os.path.join(home, n, "projects"))]


def _titled(lane: str, config_dirs: list[str], now: float) -> dict[str, str]:
    """{session id: log} for recent logs whose `/rename` title is the lane. The registry misses a session that never
    registered (procyon's 11-17 morning session, found 2026-11-17); every session herdr-grid starts is renamed."""
    marks = (f'"customTitle":"{lane}"'.encode(), f'"customTitle": "{lane}"'.encode())
    out: dict[str, str] = {}
    cut = now - TITLE_SCAN_DAYS * 86400
    for cfg in config_dirs:
        root = os.path.join(cfg, "projects")
        try:
            projects = [e.path for e in os.scandir(root) if e.is_dir()]
        except OSError:
            continue
        for proj in projects:
            try:
                logs = [e for e in os.scandir(proj) if e.name.endswith(".jsonl") and e.is_file()]
            except OSError:
                continue
            for e in logs:
                try:
                    if e.stat().st_mtime < cut:
                        continue
                    with open(e.path, "rb") as fh:
                        head = fh.read(TITLE_SCAN_BYTES)
                except OSError:
                    continue
                if any(m in head for m in marks):
                    out[e.name[: -len(".jsonl")]] = e.path
    return out


def lane_sessions(lane: str, registry: list | None = None, exclude: str | None = None,
                  config_dirs: list[str] | None = None) -> list[dict[str, Any]]:
    """The lane's sessions, once each, newest log first: every one the fleet registry maps to the lane, plus any
    recent log `/rename`d to it that never registered. A registration with no log path (a launcher registers before
    the session writes one) is found by its account; one whose log doesn't exist yet is left out. `exclude` is the
    asking session itself."""
    import time
    logs: dict[str, str] = {}
    for reg in fleet._load_registry(include_past=True) if registry is None else registry:
        sid = reg.get("session_id")
        if reg.get("lane") != lane or not sid:
            continue
        log = reg.get("log_path") or fleet._resolve_claude_log(reg.get("config_dir"), sid)
        if log:
            logs[sid] = log
    for sid, log in _titled(lane, _config_dirs() if config_dirs is None else config_dirs, time.time()).items():
        logs.setdefault(sid, log)
    found = [{"session_id": sid, "log": log, "mtime": os.path.getmtime(log)}
             for sid, log in logs.items() if sid != exclude and os.path.exists(log)]
    return sorted(found, key=lambda s: s["mtime"], reverse=True)


def _size(obj: Any) -> int:
    return len(json.dumps(obj))


def build(lane: str, registry: list | None = None, last: int = DEFAULT_LAST,
          kinds: set[str] | frozenset[str] = DEFAULT_KINDS, grep: str | None = None, tool: str | None = None,
          max_bytes: int = DEFAULT_MAX_BYTES, width: int = DEFAULT_WIDTH, session: str | None = None,
          exclude: str | None = None) -> dict[str, Any]:
    """The answer `command-bridge history` prints: the lane's last `last` sessions (or the one `session`), each with
    its entries, cut to `max_bytes` (0 = no cap) by dropping each session's OLDEST entries first."""
    found = lane_sessions(lane, registry, exclude=exclude)
    if session:
        found = [s for s in found if s["session_id"].startswith(session)]
    else:
        found = found[: max(1, last)]
    if not found:
        return {"lane": lane, "sessions": [], "code": "no_sessions",
                "error": f"no session of {lane}'s with a log on the fleet registry"
                         + (f" matching {session}" if session else ""),
                "remedy": "a lane is registered by the launcher that started its session, "
                          "or by your own fleet register script in the session"}
    sessions = []
    for s in found:
        es = entries(s["log"], kinds, grep=grep, tool=tool, width=width)
        sessions.append({"session_id": s["session_id"], "title": _title(s["log"]),
                         "last": dt.datetime.fromtimestamp(s["mtime"]).astimezone().strftime("%Y-%m-%d %H:%M"),
                         "log": s["log"], "entries": es, "cut_entries": 0})
    out: dict[str, Any] = {"lane": lane, "kinds": sorted(kinds), "sessions": sessions}
    if max_bytes:
        size = _size(out)
        while size > max_bytes:
            fat = max(sessions, key=lambda x: len(x["entries"]))
            if not fat["entries"]:
                break
            gone = fat["entries"].pop(0)
            fat["cut_entries"] += 1
            size -= _size(gone) + 2                  # the entry and its ", " (an estimate while far over)
            if size <= max_bytes:
                size = _size(out)                    # exact once near: the counters' digits, the last separator
    return out
