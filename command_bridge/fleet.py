"""command_bridge.fleet — OBJECTIVE per-lane activity, derived from git + the harness session logs.

The turn log (`store.py`) records what each lane SAID; it has no field for what each lane DID —
the files it read, edited, wrote, and whether that work is committed. That is recoverable, but only
from the harness's own transcript, and only by something that can join a lane to its session id.
Each agent knows both its lane (its `HERDR_PANE_ID` / the lane it drives) and its session id
(`CLAUDE_CODE_SESSION_ID`) from its own environment, so it writes that one-line bridge into the
registry (`config.fleet_registry_dir()`, one file per pane so concurrent lanes never race). This
module joins that registry to a per-harness transcript reader into per-lane file activity.

Nothing here is self-reported: the activity comes from parsing the harness's own transcript, not
from an agent describing itself — the property that makes the fleet view trustworthy as the home
screen (spec 021, KD5). Folded in from an earlier standalone `fleet.py` proving ground; the herdr
dependency is dropped because Command Bridge already knows its own lanes and their live state.

What this module reports is what each lane TOUCHED, never whether it is working or idle: that rule
is the agent-state gatherer's, read through `agent_state.py` (TNI spec 002 FR11).

STDLIB ONLY, like `config` — this is imported by the server and must add no dependency.
"""
from __future__ import annotations

import copy
import datetime as dt
import glob
import json
import math
import ntpath
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import config, declared, gitruns, loopcost

# File-touching tools -> the action they represent. Everything else (Bash, Glob, Grep, Task, ...)
# is counted separately, not as a file touch.
FILE_TOOLS = {
    "Read": ("read", "file_path"),
    "Edit": ("edit", "file_path"),
    "MultiEdit": ("edit", "file_path"),
    "Write": ("write", "file_path"),
    "NotebookEdit": ("edit", "notebook_path"),
}


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


_WIN_PATH = re.compile(r"^[A-Za-z]:[\\/]|\\")


def canon_path(p: str) -> str:
    """ONE spelling per file (spec 051 FR4). The same file reached the page as `D:\\a\\b` and `D:/a/b`
    (agents spell paths both ways) and drew two dots. A Windows path — a drive letter, or any
    backslash — is normalised with `ntpath` (separators, `.`/`..`) and its drive letter upper-cased;
    anything else is left exactly as given. Case is otherwise KEPT: it is what the page labels with."""
    s = str(p)
    if not _WIN_PATH.search(s):
        return s
    s = ntpath.normpath(s)
    if len(s) >= 2 and s[1] == ":":
        s = s[0].upper() + s[1:]
    return s


def retain_cutoff(walls: list[float], now: float, turns: int, min_s: float) -> float:
    """The repo canvas's keep-since epoch (spec 051 FR1): the wall of his `turns`-th most recent
    addressed turn, or `now - min_s`, whichever is EARLIER (keeps more). Fewer than `turns` turns: the
    earliest stands in. None at all: the floor alone. Pure."""
    floor = now - min_s
    if not walls:
        return floor
    ws = sorted(walls)
    nth = ws[-turns] if len(ws) >= turns else ws[0]
    return min(nth, floor)


class TurnWalls:
    """The wall times of the last `keep` ADDRESSED turns in one session's turn log, tailed
    incrementally (spec 051 FR2): each call reads only the bytes appended since the last, because the
    activity payload is rebuilt every FLEET_REFRESH_S and the log runs to megabytes. A log that shrank
    (rotated, rewritten) is re-read from the start."""

    def __init__(self, path: str, keep: int) -> None:
        self.path, self.keep = path, keep
        self.offset = 0
        self.walls: list[float] = []
        self._partial = b""
        self._lock = threading.Lock()

    def read(self) -> list[float]:
        with self._lock:
            try:
                size = os.path.getsize(self.path)
            except OSError:
                return list(self.walls)
            if size < self.offset:
                self.offset, self.walls, self._partial = 0, [], b""
            if size > self.offset:
                with open(self.path, "rb") as f:
                    f.seek(self.offset)
                    chunk = f.read(size - self.offset)
                self.offset = size
                data = self._partial + chunk
                lines = data.split(b"\n")
                self._partial = lines.pop()          # an unterminated last line waits for the next read
                for line in lines:
                    w = _addressed_wall(line)
                    if w is not None:
                        self.walls.append(w)
                if len(self.walls) > self.keep:
                    self.walls = self.walls[-self.keep:]
            return list(self.walls)


def _addressed_wall(line: bytes) -> float | None:
    try:
        o = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(o, dict) or not o.get("addressed") or not o.get("wall"):
        return None
    try:
        return dt.datetime.fromisoformat(str(o["wall"])).timestamp()
    except ValueError:
        return None


_TURN_WALLS: dict[str, TurnWalls] = {}


def retain_since(session: str | None, now: float | None = None) -> float:
    """`retain_cutoff` over this session's turn log, with the config numbers (spec 051)."""
    now = time.time() if now is None else now
    walls: list[float] = []
    if session:
        from . import store
        path = store.log_path(session)
        tw = _TURN_WALLS.get(path)
        if tw is None:
            tw = _TURN_WALLS[path] = TurnWalls(path, config.FLEET_RETAIN_TURNS)
        walls = tw.read()
    return retain_cutoff(walls, now, config.FLEET_RETAIN_TURNS, config.FLEET_RETAIN_MIN_S)


def _sanitize(pane: str) -> str:
    return pane.replace(":", "_").replace("/", "_").replace("\\", "_")


# ---- per-harness transcript readers -----------------------------------------
# Each returns a normalized activity dict. Add a reader per harness; the registry and board stay
# generic. These transcripts run to HUNDREDS of MB, so re-reading them whole on every poll is
# hopeless (measured 42s). Instead we TAIL incrementally: seed from a bounded tail on first read,
# then on each later read consume only the bytes appended since. State per log path — which is why
# it lives on this long-lived module rather than in a request (server) or a fresh process (CLI).
_TAIL_BYTES = 6_000_000
_LOG_STATE: dict[str, dict] = {}
# ONE READER AT A TIME (JJ: "I don't see their interactions for Rigel and Sirius"). The
# server builds the board from executor THREADS — the periodic broadcast and every page connect — and
# two of them tailing the same log at once both read from the same saved offset and both ADVANCE it,
# pushing it past the end of the file. Nothing from that log was read again until it grew past the
# overshoot: rigel and sirius showed no files for hours while their fresh-process numbers were fine.
_LOG_LOCK = threading.Lock()


def _blank_counts() -> dict:
    return {"read": 0, "edit": 0, "write": 0, "bash": 0, "search": 0, "commits": 0}


def _detect_harness() -> str:
    if os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude-code"
    if os.environ.get("CODEX_HOME") or os.environ.get("CODEX_SESSION_ID"):
        return "codex"
    return "unknown"


def _resolve_claude_log(config_dir: str | None, session_id: str | None) -> str | None:
    if not (config_dir and session_id):
        return None
    hits = glob.glob(os.path.join(config_dir, "projects", "**", f"{session_id}.jsonl"),
                     recursive=True)
    return hits[0] if hits else None


def _input_len(name: str, inp: dict) -> int:
    """Characters WRITTEN by a file tool, straight from its input (a token proxy: ~chars/4)."""
    if name == "Write":
        return len(inp.get("content") or "")
    if name == "Edit":
        return len(inp.get("new_string") or "")
    if name == "MultiEdit":
        return sum(len(e.get("new_string") or "") for e in (inp.get("edits") or []) if isinstance(e, dict))
    return 0


def _result_text(content) -> str:
    """A tool_result block's text (str or list-of-text-blocks), for `SESSION_ENDED`."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(x.get("text") or "" for x in content if isinstance(x, dict))
    return ""


def _result_len(content) -> int:
    """Characters READ, taken from a tool_result block (str or list-of-text-blocks)."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(x.get("text") or "") for x in content if isinstance(x, dict))
    return 0


# ---- shell commands as fleet activity (JJ) -----------------------------------------
# "I was thinking about diagramming the other commands like we do the files … git would be the box,
# and inside of git we would have status, commit." Every Bash/PowerShell tool call is split into
# (command, subcommand) so the fleet can draw a box per command and a dot per subcommand, the same
# way it draws repos and files. The split is heuristic by necessity — a command line is free text —
# so it errs toward dropping noise (shell keywords, inline code bodies, trivial read-only utilities)
# rather than inventing commands.
_SUBCOMMAND_TOOLS = {"git", "command-bridge", "herdr", "gh", "az", "npm", "pip", "uv", "docker",
                     "kubectl", "wacli", "jira", "mcporter", "agent-mail", "obsidian", "claude",
                     "codex", "winget", "choco", "ngrok", "tailscale", "cargo", "go", "dotnet"}
# (the tools that take a prompt as a bare word: `claude -p fix`. Only a real subcommand of theirs is one; the list is TNI's)
_PROMPTED = {
    "claude": set((
        "accept-program agents attach auth auto-mode config doctor gateway import install kill logs mcp "
        "plugin plugins purge remote-control respawn rm setup-token stop ultrareview update upgrade ").split()),
    "codex": set((
        "agents app app-server apply archive cloud completion debug delete doctor e exec exec-server features "
        "fork login logout mcp mcp-server plugin queue remote-control resume review sandbox unarchive update ").split()),
}
# Plain utilities are how an agent LOOKS at things, not a command it runs; charting every `cat` and
# `ls` would bury the tools that matter under the noise of inspection.
_TRIVIAL = {"cd", "echo", "sleep", "set-location", "write-host", "write-output", "cat", "ls", "dir",
            "head", "tail", "grep", "rg", "sed", "awk", "find", "wc", "sort", "uniq", "cut", "tr",
            "mkdir", "rm", "cp", "mv", "touch", "pwd", "true", "false", "test", "which", "where",
            "get-content", "get-childitem", "select-object", "select-string", "out-string",
            "convertfrom-json", "foreach-object", "where-object", "measure-object", "start-sleep", "type",
            "tee", "xargs", "diff", "printf", "export", "source", "chmod", "stat", "file", "date"}
_KEYWORDS = {"for", "if", "else", "elif", "import", "from", "print", "def", "return", "foreach", "try",
             "catch", "while", "with", "fi", "done", "do", "then", "param", "function", "end", "begin",
             "process", "exit", "break", "continue", "null", "the", "a", "an", "and", "to", "of", "this"}
_INTERPRETERS = {"python", "python3", "py", "pwsh", "powershell", "node", "bash", "sh"}
_CMDNAME = re.compile(r"^[a-z0-9][a-z0-9._+-]*$")
_ENVSET = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")


_SCRIPT = re.compile(r"\.(py|ps1|js|sh)$", re.I)


def normalize_command(line: str, cwd: str | None = None) -> list[tuple[str, str | None]]:
    """A shell command line -> the (command, subcommand) pairs it invokes, noise dropped.

    Chained segments (`&&`, `||`, `;`, newlines) each count; an inline code body (`python -c "…"`,
    `pwsh -Command …`) is cut off first, since its `;` and newlines are code, not command boundaries; a
    heredoc's text is taken out and what follows it read (`_past_texts`). A function the line defines is no command. An interpreter running a script is charted as the SCRIPT (`fleet.py register`), and
    `python -c` as `python` / `-c (inline)`. A subcommand is only kept for tools that have them.

    A SCRIPT'S SUBCOMMAND is only the word right after it, and only a verb the script declares (declared.py) or a
    script the tools table names: any other word there is left out of the command boxes.
    The script is found from `cwd`, the folder the call ran in, through a `cd` earlier on the line, as the gatherer
    finds it; with no folder a relative script declares nothing."""
    out: list[tuple[str, str | None]] = []
    line = _past_texts(line)
    defined = _own_functions(line)
    inline = bool(re.search(r"\b(python3?|py)\s+-c\s", line))
    head_part = re.split(r"\s-c\s|<<|\s-Command\s", line, maxsplit=1)[0]
    folder = cwd
    for seg in re.split(r"&&|\|\||;|\n|\|", head_part):
        toks = [t for t in seg.replace('"', " ").replace("'", " ").split() if t not in ("&",)]
        while toks and (_ENVSET.match(toks[0]) or toks[0].startswith("$env:")):
            toks.pop(0)
        if not toks:
            continue
        if toks[0].lower() in _CD:
            to = next((t for t in toks[1:] if not t.startswith("-")), None)
            folder = (to if os.path.isabs(to) else os.path.join(folder, to) if folder else None) if to else folder
            continue
        typed = toks[0] if _SCRIPT.search(toks[0]) else None     # a script run by its own name
        head = os.path.basename(toks[0].replace("\\", "/")).lower()
        for suf in (".exe", ".cmd", ".bat"):
            if head.endswith(suf):
                head = head[: -len(suf)]
        rest = toks[1:]
        if head in _INTERPRETERS:
            args = [t for t in rest if not t.startswith("-")]
            script = next((t for t in args if re.search(r"\.(py|ps1|js|sh)$", t, re.I)), None)
            if script:
                head = os.path.basename(script.replace("\\", "/")).lower()
                rest = rest[rest.index(script) + 1:]
                typed = script
            elif inline and head in ("python", "python3", "py"):
                out.append((head, "-c (inline)"))
                continue
            elif "-m" in rest and rest.index("-m") + 1 < len(rest):
                i = rest.index("-m")
                head, rest = rest[i + 1].lower(), rest[i + 2:]
        # A script named for a tool on the list is that tool (`python scripts/herdr.py pane list` charts as herdr).
        stem = re.sub(r"\.(py|ps1|js|sh)$", "", head, flags=re.I)
        if stem != head and stem in _SUBCOMMAND_TOOLS:
            head = stem
        if head in _KEYWORDS or head in _TRIVIAL or head in defined or not _CMDNAME.match(head):
            continue
        sub = None
        if head in _SUBCOMMAND_TOOLS:
            for t in rest:
                if t.startswith(("-", "$")) or any(ch in t for ch in "/\\:>&=") or not _CMDNAME.match(t.lower()):
                    continue
                sub = t.lower() if head not in _PROMPTED or t.lower() in _PROMPTED[head] else None
                break
        elif _SCRIPT.search(head) and typed and rest:
            # only the word right after the script, never a flag's value, and only a verb it declares
            sub = rest[0] if declared.declares(typed, rest[0], folder) else None
        out.append((head, sub))
    return out


def resolve_called(line: str) -> str:
    """The call operator on a variable (`$v='C:\\x\\command-bridge.cmd'; & $v brief`): `& $v` becomes `& <the literal>`
    when this same command assigns `$v` one word or path (single-quoted, or double-quoted with nothing expanded), as the
    gatherer does (TNI 8b996b7, `resolveCalled`). Comparison only (`spec005=True`). Anything else assigned (an
    expansion, a quoted sentence) leaves `& $v` naming no program."""
    found = {}
    for m in re.finditer(r"\$(\w+)\s*=\s*(?:'([^']*)'|\"([^\"$`]*)\")", line):
        found[m.group(1).lower()] = m.group(2) if m.group(2) is not None else m.group(3)
    if not found:
        return line

    def one(m: re.Match) -> str:
        v = found.get(m.group(2).lower())
        if v is None or not v.strip() or re.search(r"[;|&\n'\"`$]", v) or (
                re.search(r"\s", v.strip()) and not re.search(r"[\\/]", v)):
            return m.group(0)
        return "&" + (m.group(1) or " ") + re.sub(r"\s", "_", v.strip())
    return re.sub(r"&(\s*)\$(\w+)\b", one, line)


SESSION_ENDED = "[Tool call interrupted: the session ended before"
"""The text the harness writes, on its return, as the result of a call its session ended under. It is no output: the
gatherer ends that call `abandoned` at the exit and counts nothing of it (TNI 1ff708b)."""


def strip_quoted(line: str) -> str:
    """A command line with its quoted text removed, as the gatherer reads it (TNI spec 005, the second intended
    difference, FR7): quoted text goes before the split, a quoted path with no separator in it stays (spaces closed
    up, since it can be the program itself), a quote left open cuts the rest, an escaped separator is text.
    Used only by the stage-2 comparison (`spec005=True`); the board's own parser drops quoted text in `_past_texts`."""
    def one(m: re.Match) -> str:
        inner, at = m.group(0)[1:-1], m.start()
        # only a word of its own: a path glued to an assignment (`$v='C:\...\folder'`) is a value, not a program
        alone = at == 0 or re.match(r"[\s&;|(]", m.string[at - 1]) is not None
        return re.sub(r"\s", "_", inner) if alone and re.search(r"[\\/]", inner) and not re.search(r"[;|&\n]", inner) \
            else " "
    closed = re.sub(r"\"[^\"]*\"|'[^']*'", one, re.sub(r"[\\`][;&|]", " ", line))
    m = re.search(r"[\"']", closed)
    return closed[: m.start()] if m else closed


def _ingest_line(line: str, st: dict, since_utc: dt.datetime, spec005: bool = False) -> None:
    """One log line into `st`. `spec005` applies exactly TNI spec 005's two intended differences, and counts what
    each one changed in `st["spec005"]` (numbers only: a quoted word may be private): a call's `api-request-blob`
    copy is skipped rather than counted again, and a quoted word is never a program or subcommand."""
    if '"tool_use"' not in line and '"tool_result"' not in line:
        return
    if spec005 and '"api-request-blob"' in line[:300]:
        st.setdefault("spec005", {"copies": 0, "quoted": 0})["copies"] += line.count('"type":"tool_use"') + \
            line.count('"type": "tool_use"')
        return
    try:
        o = json.loads(line)
    except Exception:
        return
    ts = None
    ts_raw = o.get("timestamp")
    if ts_raw:
        try:
            ts = dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except Exception:
            ts = None
    if ts is not None and (st.get("first_ts") is None or ts < st["first_ts"]):
        st["first_ts"] = ts                                 # how far back this read reached (the tail cap)
    if ts is not None and ts < since_utc:
        return
    msg = o.get("message") or {}
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return
    for b in content:
        if not isinstance(b, dict):
            continue
        btype = b.get("type")
        if spec005 and btype == "tool_result" and _result_text(b.get("content")).lstrip().startswith(SESSION_ENDED):
            continue                                        # the harness's "session ended" note: no output (TNI 1ff708b)
        if btype == "tool_result":                          # chars READ land here, one message after the Read
            tid = b.get("tool_use_id")
            # A command's OUTPUT — the tokens it poured back into the agent (JJ: "tokens in
            # the invocation and tokens out in the tool result"). Credited to the command it answers.
            keys = st.get("pending_cmd", {}).pop(tid, None) if tid else None
            if keys:
                out = _result_len(b.get("content"))
                for k in keys:
                    rec = st.get("cmds", {}).get(k)
                    if rec is not None:
                        rec["out_chars"] = rec.get("out_chars", 0) + out // len(keys)
                        rec["last_out_chars"] = out // len(keys)   # THIS run's result — times the return flow
                        # WHEN the result landed: a long command (a `watch`) returns minutes after the
                        # call, so the return flow is anchored here, and the command reads as active again.
                        if ts is not None:
                            rec["last_out_t"] = ts.timestamp()
                            rec["t"] = max(rec.get("t", 0.0), ts.timestamp())
                continue
            path = st.get("pending", {}).pop(tid, None) if tid else None
            if path:
                rec = st["files"].get(path)
                if rec is not None:
                    rec["chars"] = rec.get("chars", 0) + _result_len(b.get("content"))
            continue
        if btype != "tool_use":
            continue
        name = b.get("name")
        inp = b.get("input") or {}
        if name in FILE_TOOLS:
            action, key = FILE_TOOLS[name]
            raw = inp.get(key)
            path = canon_path(str(raw)) if raw else None   # one spelling per file (spec 051 FR4)
            if path:
                rec = st["files"].setdefault(path, {"read": 0, "edit": 0, "write": 0, "t": 0.0, "chars": 0, "last_op": None})
                rec[action] += 1
                st["counts"][action] += 1
                if action in ("edit", "write"):             # chars WRITTEN are in the tool input, right now
                    rec["chars"] = rec.get("chars", 0) + _input_len(name, inp)
                elif action == "read" and b.get("id"):       # chars READ come later in the result -> remember the id
                    pend = st.setdefault("pending", {})
                    pend[b["id"]] = path
                    if len(pend) > 600:                      # safety: drop stale unmatched reads
                        st["pending"] = {}
                if ts is not None:
                    tsf = ts.timestamp()
                    if tsf >= rec.get("t", 0.0):            # newest touch OWNS the live arrow direction (spec 021)
                        rec["last_op"] = action            # read/edit/write of the most recent op, per lane per file
                    rec["t"] = max(rec.get("t", 0.0), tsf)  # last-touch, for the live layer
                if ts is not None and (st["last"] is None or ts > st["last"]):
                    st["last"] = ts
                if ts is not None and (st["since"] is None or ts < st["since"]):
                    st["since"] = ts
        elif name in ("Bash", "PowerShell"):
            st["counts"]["bash"] += 1
            cmd = inp.get("command") or ""
            # A commit event (live "committing" state), read off the command's tokens: `git -C <dir> commit`
            # (how agents here commit) and `git -c k=v commit` count; `git commit-tree` and a quoted mention
            # do not. Matching the text "git commit" missed every `git -C` one (2026-11-13).
            cwd = o.get("cwd")
            landed = commits_in(cmd, cwd)
            if not landed and "commit-unit apply" in cmd:
                landed = [cwd]
            for cdir in landed:
                if ts is not None:
                    st["last_commit"] = max(st.get("last_commit") or 0.0, ts.timestamp())
                st["counts"]["commits"] = st["counts"].get("commits", 0) + 1
                # WHERE it landed, so the repo box it changed can show it (JJ; vela).
                # Resolved to a repo at read time.
                if cdir:
                    rec = st.setdefault("commit_dirs", {}).setdefault(str(cdir), {"n": 0, "t": 0.0})
                    rec["n"] += 1
                    if ts is not None:
                        rec["t"] = max(rec["t"], ts.timestamp())
            # Each command/subcommand it ran, for the fleet's command boxes (JJ), with the
            # tokens IN (the invocation's text) now and the tokens OUT (its result) when that lands.
            pairs = normalize_command(cmd, cwd)
            if spec005:
                kept = normalize_command(strip_quoted(resolve_called(cmd)), cwd)
                if kept != pairs:
                    st.setdefault("spec005", {"copies": 0, "quoted": 0})["quoted"] += 1
                pairs = kept
            searched = shell_searches(cmd)
            if searched:
                st["counts"]["search"] += len(searched)
            _record_cmds(st, pairs + [("search", s) for s in searched], len(cmd), ts, b.get("id"))
        elif name in ("Glob", "Grep"):
            st["counts"]["search"] += 1
            # ONE "search" box for every search, never a box per pattern (vela, 2026-11-13).
            _record_cmds(st, [("search", name.lower())], len(json.dumps(inp)), ts, b.get("id"))
        elif name in ("WebSearch", "WebFetch"):
            _record_cmds(st, [("web", "search" if name == "WebSearch" else "fetch")], len(json.dumps(inp)), ts,
                         b.get("id"))
        elif name in ("Agent", "Task"):
            # A sub-agent spawn, the one common tool that drew nothing (procyon, 2026-11-13: ~225 in two days).
            # ONE "agent" box per lane, sub = its type (Explore, fork, ...), never its description; tokens in =
            # the brief, out = what it reported. Its own reads and edits already reach this lane through its
            # transcript (`_read_claude_session`), so only the spawn itself is new. "Task" is the older name.
            kind = inp.get("subagent_type")
            # Only a real name labels a box (mizar): a list, number or dict in a malformed log would become one.
            kind = kind.strip() if isinstance(kind, str) else None
            _record_cmds(st, [("agent", kind or None)], len(json.dumps(inp)), ts, b.get("id"))


# ---- searches and commits in a shell line (JJ; the cases) ------------------------
# Read off the WORDS of each command, never by substring, so a command that merely mentions "git commit" or "rg"
# in quoted text is not one. The line is parsed once, quotes first: a `;` `&&` `||` `|` or newline separates
# commands only OUTSIDE quotes, and a commit message (quoted, `$(cat <<'EOF' ...)`, a bare heredoc body or a
# PowerShell here-string) is one argument however many lines it has. Splitting on separators before reading
# quotes made a message's own text count as commands (mizar on 2e15280: its own commit counted twice).
_SEARCH_NAMES = {"rg": "rg", "grep": "grep", "find": "find", "findstr": "findstr",
                 "select-string": "select-string", "sls": "select-string"}
_PIPED_SEARCH = {"select-string"}          # PowerShell searches by piping files into Select-String
_CD = {"cd", "set-location", "sl", "pushd", "chdir", "push-location"}
_POPD = {"popd", "pop-location"}
_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(r"<<-?[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|([^\s;&|<>()]+))")


def _heredoc_skip(cmd: str, i: int, delims: list[str]) -> int:
    """From `i` (just after a newline), the index past the body lines of each pending heredoc in turn."""
    for d in delims:
        while i < len(cmd):
            nl = cmd.find("\n", i)
            line = cmd[i:] if nl < 0 else cmd[i:nl]
            i = len(cmd) if nl < 0 else nl + 1
            if line.strip() == d:
                break
    return i


def _quote_end(cmd: str, i: int) -> int:
    """The index of the quote closing the one at `i` (len(cmd) if it never closes). A double quote may hold
    `\\"` and a `$( ... )` with quotes of its own."""
    q, j = cmd[i], i + 1
    while j < len(cmd):
        c = cmd[j]
        if c == q:
            return j
        if q == '"' and c == "\\":
            j += 2
            continue
        if q == '"' and c == "$" and cmd[j + 1:j + 2] == "(":
            j = _subst_end(cmd, j + 1) + 1
            continue
        j += 1
    return len(cmd)


def _subst_end(cmd: str, i: int) -> int:
    """The index of the `)` closing the `(` at `i`, past quotes and heredoc bodies inside it (a message body
    holds apostrophes and parentheses freely)."""
    depth, j, pending = 0, i, []
    while j < len(cmd):
        c = cmd[j]
        if c in "'\"":
            j = _quote_end(cmd, j) + 1
            continue
        if c == "<" and cmd.startswith("<<", j) and not cmd.startswith("<<<", j):
            m = _HEREDOC.match(cmd, j)
            if m:
                pending.append(next(g for g in m.groups() if g is not None))
                j = m.end()
                continue
        if c == "\n" and pending:
            j = _heredoc_skip(cmd, j + 1, pending)
            pending = []
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return len(cmd)


def _sure_text(q: str, inner: str) -> bool:
    """A quoted text both bash and PowerShell end at the same place, as `sureText` in TNI's src/server/shell.ts has it."""
    if q == "'":
        return not re.search(r"[‘’‚‛]", inner)
    if re.search(r"[“”„]|[\\`]\Z|<<", inner) or inner.count("`") % 2:
        return False
    opens = re.search(r"\$[({]", inner)
    if (opens or "`" in inner) and re.search(r"['\\#]|\bcase\b", inner):
        return False
    if not opens:
        return True
    stack = []
    for i, c in enumerate(inner):
        if c == "`" or (stack and c in ")}" and stack.pop() != c):
            return False
        if c in "({" and (stack or inner[max(i - 1, 0):i] == "$"):
            stack.append(")" if c == "(" else "}")
    return not stack


def _runs_path(before: str, inner: str) -> bool:
    """Whether a quoted path where a command begins is the program it runs, as `runsPath` there has it."""
    lead = before.rstrip(" \t")
    given = re.search(r"[\"']", inner) or re.search(r"\s(/[ck]|sudo)\Z", " " + lead[-8:], re.I)
    if re.search(r"(^|[^&])&\Z", lead[-2:]) or (not given and lead and lead[-1] not in ";|&\n({=,+"):
        return True
    return _full_path(inner, False)


def _full_path(inner: str, called) -> bool:
    """A path written whole or from `./`, as `fullPath` there has it."""
    whole = re.match(r"(?:[A-Za-z]:|~|\.{1,2}|\$[\w{}:]+)?[\\/]", inner, re.A)
    return bool(whole and not re.search(r"[;|&\n]", inner) and (called or not re.search(r"[\s\"'][^\\/]*\Z", inner)))


# (what stands in front of a command's program, a wrapper, and what may follow a text in a program's place: as there)
_IN_FRONT = re.compile(r"""(?:[\s&!]+|\\\r?\n|(?:do|then|else|elif|if|while|until|coproc)(?=\s)|\$\w+[ \t]*=[ \t]*(?=[A-Za-z&])|[A-Za-z_]\w*=(?:"[^"]*"|'[^']*'|[^\s"'])*(?=\s))*""", re.A)
_WRAPPER = re.compile(r"(?:\S*[\\/])?(?:time|timeout|nice|nohup|setsid|sudo|env|cmd)(?:\.exe)?", re.I)
_FIRST_WORD = re.compile(r"""(?:"([^"]*[\\/][^"]*)"|'([^']*[\\/][^']*)'|([^\s"'`(){}]+))(?=\s)""")
_VALUE_OF, _WORD_NEXT, _SET_NEXT = re.compile(r"\s*\$\w+\s*=", re.A), re.compile(r"[ \t]*[\w\"'\\/]", re.A), re.compile(r"[ \t]*=")
_IN_SETTING = re.compile(r"(?:^|\s)(?:\$\{?(?:\w+:)?)?[A-Za-z_]\w*(?:\[[^\]\s]*\]|\})?\+?=\S*\Z", re.A)    # (`X=`, and PowerShell's `$env:X=`)
_COMMAND_ENDS = re.compile(r"(?:[ \t]|\\\r?\n)*(?:\Z|[;|\r\n)]|&(?!>))")


_SHELL_GIVEN = re.compile(r"(?:^|[\s\\/])(?:ba)?sh(?:\.exe)?[ \t]+-[a-z]*c[ \t]+\Z")


def _is_argument(front: str, before: str, inner: str) -> bool:
    """Whether a text is an argument, as `isArgument` there: its command begins with a program that is read, and no wrapper."""
    if before and not re.search(r"[\s;|&({]\Z", before):
        return True
    if _SHELL_GIVEN.search(before):              # (its commands, behind a wrapper too)
        return True
    front = front[:400]
    first = _FIRST_WORD.match(front[_IN_FRONT.match(front).end():])
    if not first or (re.search(r"(?:^|[\\/])py(?:thon[\d.]*)?(?:\.exe)?\Z", first.group(3) or "", re.I) and re.search(r"\s-m[ \t]*\Z", before)):
        return False
    return not _WRAPPER.fullmatch(next(g for g in first.groups() if g is not None)) or bool(
        re.search(r"[\\/]", inner) and re.search(r"\s(-C|--chdir)[ \t]*\Z", before))


_MESSAGE = re.compile(r"""\"\$\(cat <<(-?)[ \t]*(["']?)(\w+)\2[ \t]*\r?\n""", re.A)


def _past_message(line: str, i: int) -> int:
    """The index past a message typed as `"$(cat <<'EOF' … EOF )"` at `i`, as `pastMessage` there; 0 if none."""
    m = _MESSAGE.match(line, i)
    end = m and re.search(r"(?:\A|\n)" + ("\t*" if m.group(1) else "") + m.group(3) + r"\r?\n", line[m.end():])
    close = m and end and re.match(r"\s*\)\"", line[m.end() + end.end():])
    return m.end() + end.end() + close.end() if m and end and close else 0


def _past_texts(line: str) -> str:
    """The line with each heredoc's text out, so what runs after it is read, as the gatherer reads it (TNI `pastTexts`):
    `cat > a.py <<'EOF'`, the text, then `python a.py` counted no a.py. A text ends only at a line that is its marker and
    nothing else (tabs before it for `<<-` alone); one that ends nowhere leaves the line cut at its `<<`.
    AND THE LINE IS READ ONLY AS FAR AS ITS QUOTES ARE SURE. The split below reads inside quotes, so `git commit -m "x;
    private words"` counted `private`. Rather than know every form of quoting, this fails closed: the line is cut at the
    first quote, comment or escape that bash and PowerShell could read apart, or that never closes. A quoted text is one
    `-`, no command and no subcommand (`claude -p "one"`); a path, a script's name and a `cd`'s folder stay."""
    out, i, pending, front, around = "", 0, [], "", []

    def put(text: str) -> None:                   # (`front`: the command being read, its first characters alone)
        nonlocal out, front
        out += text
        front += text if len(front) < 400 else ""
    while i < len(line):
        before = line[max(i - 200, 0):i]          # (what stands just before it: a long line is read in one pass)
        c, last, after = line[i], line[i - 1] if i else "\n", line[i + 1:i + 2]
        if c == '"' and (past := _past_message(line, i)):
            put('"-"')
            i = past
        elif c in "'\"":
            j = line.find(c, i + 1)
            inner = line[i + 1:j]
            here = last == "@" and re.fullmatch(r"[ \t]*\r?\n([\s\S]*\n)?", inner) and line[j + 1:j + 2] == "@"
            if j < 0 or last == "$" or (last == "@" and not here) or not _sure_text(c, inner):
                return out
            if last.strip() and _IN_SETTING.search(front):          # (part of a setting's value, whatever it is joined to: `X=$HOME"/my notes/a.py"`)
                put('""')
                i = j + 1
                continue
            if re.search(r"[\s;|&]", inner) and not _is_argument(front, before[-40:], inner) and not _full_path(inner, re.search(r"(^|[^&])&[ \t]*\Z", before)):
                if not _COMMAND_ENDS.match(line, j + 1):
                    return out
                put('"-"')
                i = j + 1
                continue
            follows = _WORD_NEXT if _VALUE_OF.match(front) else _SET_NEXT if re.match(r"[\s&]*\$", front) else None
            if follows and follows.match(line, j + 1):
                return out
            word = not re.search(r"\s", inner) and (_SCRIPT.search(inner) or re.search(r"(^|[\s;&|])(cd|pushd|sl|set-location)\s+\Z", before[-40:], re.I))
            if re.search(r"[;|&\n]", inner) or not (word or (re.search(r"[\\/]", inner) and _runs_path(before, inner))):
                put('""' if out[-1:].strip() else '"-"')
            else:
                put('"' + re.sub(r"[\s\"']", "_", inner) + '"')
            i = j + 1
        elif c == "#" and re.match(r"[\s;&|()]", last):
            end = line.find("\n", i)
            i = len(line) if end < 0 else end
        elif (c == "#" and last in "{}<>,=`" and line[max(i - 2, 0):i - 1] != "$") or (c in "\\`" and after and after in "\"'`#") \
                or c in "“”„‘’‚‛" or (c == "(" and last == "=" and re.search(r"(^|[\s;&|])\w+\+?=\Z", before[-80:], re.A)):
            return out
        elif c in "\\`" and after and after in ";&|":
            put("  ")
            i += 2
        elif after == "\n" and (c == "\\" or (c == "`" and last in " \t")):
            put("  ")
            i += 2
        elif line.startswith("<<<", i):
            put("<<<")
            i += 3
        elif c == "<" and (m := _HEREDOC.match(line, i)):
            pending.append((next(g for g in m.groups() if g is not None), m.group(0).startswith("<<-"), len(out)))
            put(" ")
            i = m.end()
        elif c == "\n" and pending:
            at = i + 1
            for delim, dash, cut in pending:
                while True:
                    if at >= len(line):
                        return out[:cut] + "<<"
                    end = line.find("\n", at)
                    end = len(line) if end < 0 else end
                    row, at = line[at:end].removesuffix("\r"), end + 1
                    if (row.lstrip("\t") if dash else row) == delim:
                        break
            pending, out, front, i = [], out + "\n", "", at
        else:
            put(c)
            i += 1
            if c in "({":                         # (a bracket opens a command of its own; the one around it goes on after)
                around.append(front)
                front = ""
            elif c in ")}":
                front = around.pop() + c if around else c
            elif c in ";|&\n":
                front = ""
    return out[: pending[0][2]] + "<<" if pending else out


def _own_functions(line: str) -> set[str]:
    """The shell functions a line defines, by name: no program, as the gatherer has it (TNI `ownFunctions`)."""
    return {m.lower() for m in re.findall(r"(?:^|[\s;&|{(])([A-Za-z_][\w.-]*)[ \t]*\([ \t]*\)\s*[{(]", line)}


def _parse_shell(cmd: str) -> list[list[list[str]]]:
    """A shell line as commands -> pipeline stages -> words. Separators count only outside quotes; a quoted
    word, `$( ... )`, a heredoc body or a PowerShell here-string (@' ... '@, @" ... "@) is one word. Backslash
    is not an escape outside quotes, because Windows paths are full of them. PURE."""
    cmds: list[list[list[str]]] = []
    stages: list[list[str]] = []
    words: list[str] = []
    cur: list = [None]                     # the word being built
    pending: list[str] = []                # heredoc delimiters whose bodies start at the next newline

    def end_word():
        if cur[0] is not None:
            words.append(cur[0])
            cur[0] = None

    def end_stage():
        end_word()
        if words:
            stages.append(words[:])
            words.clear()

    def end_cmd():
        end_stage()
        if stages:
            cmds.append(stages[:])
            stages.clear()

    def add(text):
        cur[0] = (cur[0] or "") + text

    s, i, n = cmd or "", 0, len(cmd or "")
    while i < n:
        c = s[i]
        if c == "@" and s[i + 1:i + 2] in ("'", '"') and s[i + 2:i + 4].lstrip("\r")[:1] == "\n":
            q = s[i + 1]
            start = s.index("\n", i) + 1
            m = re.compile(r"(?m)^" + re.escape(q) + "@").search(s, start)
            end = m.start() if m else n
            add(s[start:end].rstrip("\r\n"))
            i = m.end() if m else n
            continue
        if c in "'\"":
            j = _quote_end(s, i)
            add(s[i + 1:j])
            i = j + 1
            continue
        if c == "$" and s[i + 1:i + 2] == "(":
            j = _subst_end(s, i + 1)
            add(s[i:j + 1])
            i = j + 1
            continue
        if c == "<" and s.startswith("<<", i) and not s.startswith("<<<", i):
            m = _HEREDOC.match(s, i)
            if m:
                end_word()
                pending.append(next(g for g in m.groups() if g is not None))
                i = m.end()
                continue
        if c == "\n":
            if pending:
                end_word()
                start = i + 1
                i = _heredoc_skip(s, start, pending)
                words.append(s[start:i])     # the body: one argument of the command that opened it
                pending = []
            else:
                i += 1
            end_cmd()
            continue
        if s.startswith("&&", i) or s.startswith("||", i):
            end_cmd()
            i += 2
            continue
        if c == ";":
            end_cmd()
            i += 1
            continue
        if c == "|":
            end_stage()
            i += 1
            continue
        if c.isspace():
            end_word()
            i += 1
            continue
        add(c)
        i += 1
    end_cmd()
    return cmds


def _prog(tok: str) -> str:
    """A command token as a program name: no quotes, no directory, no `.exe`, lower case."""
    base = ntpath.basename(tok.replace("/", "\\")).lower()
    return base[:-4] if base.endswith(".exe") else base


def _head(toks: list[str]) -> tuple[str, list[str]]:
    """(program, its arguments), skipping PowerShell's `&` call operator and `NAME=value` env prefixes."""
    while toks and (toks[0] == "&" or _ENV_ASSIGN.match(toks[0])):
        toks = toks[1:]
    return (_prog(toks[0]), toks[1:]) if toks else ("", [])


def shell_searches(cmd: str) -> list[str]:
    """The searches a shell line runs. A pipeline stage counts when it STARTS with rg / grep / find / findstr /
    Select-String (sls), as a program name, quoted path or `.exe` alike. After a pipe only Select-String counts
    (PowerShell's way to search files); a grep after a pipe filters another command's output. PURE."""
    out = []
    for stages in _parse_shell(cmd):
        for i, stage in enumerate(stages):
            prog, _ = _head(stage)
            name = _SEARCH_NAMES.get(prog)
            if name and (i == 0 or name in _PIPED_SEARCH):
                out.append(name)
    return out


def _join(base: str | None, path: str) -> str | None:
    if path.startswith("$"):              # a variable (`git -C $repo`): kept as written, never joined
        return path
    if ntpath.isabs(path) or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return path
    return ntpath.join(base, path) if base else None


def commits_in(cmd: str, cwd: str | None) -> list[str | None]:
    """The directory each `git ... commit` in a shell line ran in, in order: its `-C` (relative to where the line
    stands), else the directory an earlier `cd` / Set-Location moved to, else `cwd`. Options before the
    subcommand are skipped; `commit-tree` and a quoted mention are not commits. PURE."""
    out: list[str | None] = []
    cur = cwd
    dirs: list[str | None] = []            # pushd / Push-Location stack
    for stages in _parse_shell(cmd):
        prog, args = _head(stages[0])
        if prog in _POPD:
            if dirs:
                cur = dirs.pop()
            continue
        if prog in _CD:
            target = next((a for a in args if not a.startswith("-")), None)
            if target:
                if prog in ("pushd", "push-location"):
                    dirs.append(cur)
                cur = _join(cur, target)
            continue
        if prog != "git":
            continue
        where, i = cur, 0
        while i < len(args):
            a = args[i]
            if a in _GIT_VALUE_OPTS and i + 1 < len(args):
                if a == "-C":
                    where = _join(where, args[i + 1])
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            if a == "commit":
                out.append(where)
            break
    return out


def _record_cmds(st: dict, pairs: list, in_len: int, ts, tool_id) -> None:
    """Count each (command, sub) pair a tool call ran into the lane's command boxes, with the tokens IN now and
    the tokens OUT when its result lands (`pending_cmd`)."""
    keys = []
    for c, s in pairs:
        key = c + (" " + s if s else "")
        rec = st.setdefault("cmds", {}).setdefault(
            key, {"cmd": c, "sub": s, "n": 0, "t": 0.0, "in_chars": 0, "out_chars": 0})
        rec["n"] += 1
        rec["in_chars"] = rec.get("in_chars", 0) + in_len // max(1, len(pairs))
        # THIS run's call, and a reset of its result until that lands — the fleet times one
        # line's in-then-out animation off the LATEST run, not the window's totals.
        rec["last_in_chars"] = in_len // max(1, len(pairs))
        rec["last_out_chars"] = 0
        if ts is not None:
            rec["last_in_t"] = ts.timestamp()
        keys.append(key)
        if ts is not None:
            rec["t"] = max(rec["t"], ts.timestamp())
            if st["last"] is None or ts > st["last"]:
                st["last"] = ts
    if keys and tool_id:
        pend = st.setdefault("pending_cmd", {})
        pend[tool_id] = keys
        if len(pend) > 600:                                  # safety: drop stale unmatched calls
            st["pending_cmd"] = {}


def commits_by_repo(commit_dirs: dict | None) -> dict[str, dict]:
    """`{repo name: {n, t}}` from `{directory: {n, t}}`: each directory resolved to the repo it sits in, the
    way a file dot's repo is. A directory in no repo is dropped."""
    out: dict[str, dict] = {}
    for d, rec in (commit_dirs or {}).items():
        d = str(d)
        # GIT BASH'S DRIVE SPELLING (`/d/dev/x`) is the same place as D:/dev/x. The gatherer passes a
        # commit's directory raw as the line wrote it (regulus), and that spelling found no repo,
        # so those commits drew no tick. An unresolved `$var` stays unresolved: it names no place.
        m = re.match(r"^/([a-zA-Z])(/.*)?$", d)
        if m and os.name == "nt":
            d = m.group(1).upper() + ":" + (m.group(2) or "/")
        root = _git_root(os.path.join(canon_path(d), "_"))
        if not root:
            continue
        name = _repo_name(root)
        mine = out.setdefault(name, {"n": 0, "t": 0.0})
        mine["n"] += int(rec.get("n", 0))
        mine["t"] = max(mine["t"], float(rec.get("t", 0.0)))
    return out


def _read_claude_log(log_path: str, since_utc: dt.datetime, store: dict | None = None,
                     spec005: bool = False, from_window: bool = False) -> dict:
    """Incrementally tail a Claude Code JSONL transcript into cumulative file activity.

    First call seeds from the last _TAIL_BYTES (recent window, cheap); later calls read only bytes
    appended since the saved offset. Accumulates across calls, so a live dashboard shows activity
    growing as agents work. `store` (a fresh dict) reads apart from the board's own state, as the stage-2
    comparison does; `spec005` see `_ingest_line`; `from_window` (the comparison only) seeds from the first
    record inside the window rather than the 6 MB tail, and says in `tail_cap_bytes` how much of the window
    the tail would have missed."""
    try:
        size = os.path.getsize(log_path) if log_path else None   # one stat, not exists + getsize
    except OSError:
        size = None
    if size is None:
        return {"error": "log not found", "log_path": log_path}
    if store is not None:                                  # private: no other thread holds this state
        return _read_claude_log_locked(log_path, since_utc, size, store, spec005, from_window)
    with _LOG_LOCK:
        return _read_claude_log_locked(log_path, since_utc, size)


_WINDOW_BACKOFF = 1_000_000
"""Bytes read before the bisected window start: records are not strictly in time order, and anything before the
window is dropped by `_ingest_line` anyway."""


def _window_offset(log_path: str, since_utc: dt.datetime, size: int) -> int:
    """A line start at or before the log's first record inside the window, by bisecting on the times of line starts
    (about 20 probes, however big the log). Comparison only: the board still reads its 6 MB tail."""
    def first_ts_from(fh, pos: int):
        fh.seek(pos)
        if pos:
            fh.readline()                                   # the partial line
        for _ in range(50):
            line = fh.readline()
            if not line:
                return None
            try:
                raw = json.loads(line).get("timestamp")
            except Exception:
                continue
            if raw:
                try:
                    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError:
                    continue
        return None
    lo, hi = 0, size
    with open(log_path, "rb") as fh:
        while hi - lo > 4096:
            mid = (lo + hi) // 2
            ts = first_ts_from(fh, mid)
            if ts is None or ts >= since_utc:
                hi = mid
            else:
                lo = mid
        start = max(0, lo - _WINDOW_BACKOFF)
        if start:
            fh.seek(start)
            fh.readline()
            start = fh.tell()
    return start


def _read_claude_log_locked(log_path: str, since_utc: dt.datetime, size: int, store: dict | None = None,
                            spec005: bool = False, from_window: bool = False) -> dict:
    store = _LOG_STATE if store is None else store
    st = store.get(log_path)
    # first read, truncated/rotated, or an offset past the end (the old race left these) -> reseed
    if st is None or size < st.get("size", 0) or st.get("offset", 0) > size:
        tail = max(0, size - _TAIL_BYTES)
        start = _window_offset(log_path, since_utc, size) if from_window and tail else tail
        st = {"offset": start, "counts": _blank_counts(), "files": {},
              "last": None, "since": None, "size": 0, "drop_first": start > 0 and not from_window,
              "start": 0 if from_window else start, "tail_cap_bytes": max(0, tail - start) if from_window else 0}
        store[log_path] = st
    # NOT GROWN, NOT OPENED (spec 054): every pass used to open, seek and read every log even when
    # nothing had been appended since the last pass.
    data = b""
    if size != st["size"]:
        with open(log_path, "rb") as fh:
            fh.seek(st["offset"])
            data = fh.read()
    nl = data.rfind(b"\n")
    if nl != -1:
        chunk = data[:nl + 1]
        st["offset"] += nl + 1
        lines = chunk.decode("utf-8", "replace").split("\n")
        if st.pop("drop_first", False):
            lines = lines[1:]  # first line after a mid-file seek is partial
        for line in lines:
            if line:
                _ingest_line(line, st, since_utc, spec005)
    st["size"] = size
    # THE TAIL CAP (spec 005's third named difference): a log longer than _TAIL_BYTES was read from mid-file, and
    # when the oldest record that read reached is inside the window, the window's start was never read.
    first = st.get("first_ts")
    capped = bool(st.get("start")) and (first is None or first > since_utc)
    return {
        "capped": capped,
        "tail_cap_bytes": st.get("tail_cap_bytes", 0),
        "spec005": dict(st.get("spec005") or {}),
        "counts": st["counts"],
        "files_touched": len(st["files"]),
        "files": st["files"],
        "commands": st.get("cmds", {}),
        "commit_dirs": st.get("commit_dirs", {}),
        "last_activity": st["last"].astimezone().isoformat(timespec="seconds") if st["last"] else None,
        "last_activity_epoch": st["last"].timestamp() if st["last"] else None,
        "last_commit_epoch": st.get("last_commit"),
        "since": st["since"].astimezone().isoformat(timespec="seconds") if st["since"] else None,
    }


def _merge_activity(into: dict, sub: dict) -> dict:
    """Fold one subagent's activity into its parent's (new dicts; the cached log state is untouched)."""
    files = {p: dict(r) for p, r in (into.get("files") or {}).items()}
    for p, r in (sub.get("files") or {}).items():
        mine = files.get(p)
        if mine is None:
            files[p] = dict(r)
            continue
        for k in ("read", "edit", "write", "chars"):
            mine[k] = mine.get(k, 0) + r.get(k, 0)
        if r.get("t", 0.0) >= mine.get("t", 0.0):
            mine["t"], mine["last_op"] = r.get("t", 0.0), r.get("last_op") or mine.get("last_op")
    cmds = {k: dict(r) for k, r in (into.get("commands") or {}).items()}
    for k, r in (sub.get("commands") or {}).items():
        mine = cmds.get(k)
        if mine is None:
            cmds[k] = dict(r)
            continue
        for f in ("n", "in_chars", "out_chars"):
            mine[f] = mine.get(f, 0) + r.get(f, 0)
        mine["t"] = max(mine.get("t", 0.0), r.get("t", 0.0))
        if r.get("last_in_t", 0) >= mine.get("last_in_t", 0):
            for f in ("last_in_t", "last_in_chars", "last_out_t", "last_out_chars"):
                if f in r:
                    mine[f] = r[f]
    counts = dict(into.get("counts") or {})
    for k, v in (sub.get("counts") or {}).items():
        counts[k] = counts.get(k, 0) + v
    cdirs = {d: dict(r) for d, r in (into.get("commit_dirs") or {}).items()}
    for d, r in (sub.get("commit_dirs") or {}).items():
        mine = cdirs.setdefault(d, {"n": 0, "t": 0.0})
        mine["n"] += r.get("n", 0)
        mine["t"] = max(mine["t"], r.get("t", 0.0))
    out: dict = dict(into, files=files, commands=cmds, counts=counts, files_touched=len(files), commit_dirs=cdirs)
    last = max(into.get("last_activity_epoch") or 0.0, sub.get("last_activity_epoch") or 0.0)
    if last:
        out["last_activity_epoch"] = last
        out["last_activity"] = dt.datetime.fromtimestamp(last).astimezone().isoformat(timespec="seconds")
    return out


def _read_claude_session(log_path: str, since_utc: dt.datetime, store: dict | None = None,
                         spec005: bool = False, from_window: bool = False) -> dict:
    """The lane's activity = its session log PLUS its subagents' transcripts (JJ: "But what
    about the activities of those agents? like the files they touch, the commands they execute …
    without asking the sub agents to register with the fleet, of course").

    Claude Code writes each subagent's transcript to `<session>/subagents/agent-*.jsonl`, beside the
    parent's log, so no registration is needed: whatever a lane's subagents read, edit and run is
    credited to that lane. Only transcripts touched inside the window are read."""
    act = _read_claude_log(log_path, since_utc, store, spec005, from_window)
    if act.get("error") or not log_path or not log_path.endswith(".jsonl"):
        return act
    sub_dir = Path(log_path[: -len(".jsonl")]) / "subagents"
    if not sub_dir.is_dir():
        return act
    cutoff = since_utc.timestamp()
    # os.scandir (spec 054): each entry's mtime comes with the listing on Windows, where a glob plus a
    # stat per transcript cost ~200 file operations per log per pass.
    subs = []
    try:
        with os.scandir(sub_dir) as it:
            for e in it:
                if not (e.name.startswith("agent-") and e.name.endswith(".jsonl")):
                    continue
                try:
                    if e.stat().st_mtime >= cutoff:
                        subs.append(e.path)
                except OSError:
                    continue
    except OSError:
        return act
    own: dict = {}
    for sub in sorted(subs):
        sub_act = _read_claude_log(str(sub), since_utc, store, spec005, from_window)
        if not sub_act.get("error"):
            own[os.path.basename(sub)[len("agent-"):-len(".jsonl")]] = sub_act
            merged = _merge_activity(act, sub_act)
            merged["capped"] = bool(act.get("capped") or sub_act.get("capped"))
            merged["spec005"] = {k: (act.get("spec005") or {}).get(k, 0) + (sub_act.get("spec005") or {}).get(k, 0)
                                 for k in ("copies", "quoted")}
            merged["tail_cap_bytes"] = (act.get("tail_cap_bytes") or 0) + (sub_act.get("tail_cap_bytes") or 0)
            act = merged
    if store is not None:
        act["subs"] = own   # the comparison's: each sub-agent's own transcript, by its id (`agent-<id>.jsonl`)
    return act


READERS = {"claude-code": _read_claude_session}


# ---- git awareness ----------------------------------------------------------
# Per-file: is it inside a git repo, and does it have uncommitted changes? Lets the fleet view
# color a file by whether it is still in JJ's review queue (dirty) or already committed (clean),
# and hide non-repo noise (scratchpad / Downloads / temp).
_GITROOT_CACHE: dict[str, str | None] = {}
_DIRTY_CACHE: dict[str, tuple] = {}


def _git_root(path: str) -> str | None:
    d = os.path.dirname(path)
    if d in _GITROOT_CACHE:
        return _GITROOT_CACHE[d]
    cur, root = d, None
    while cur and cur != os.path.dirname(cur):
        if os.path.exists(os.path.join(cur, ".git")):
            # ONE SPELLING PER ROOT: the same network share came as //host/share and \\host\share, two cache entries and
            # twice the git runs for one repo. normpath, not normcase: the folder's own case is the repo's name.
            root = os.path.normpath(cur)
            break
        cur = os.path.dirname(cur)
    _GITROOT_CACHE[d] = root
    return root


_REPONAME_CACHE: dict[str, str] = {}


def _repo_name(root: str) -> str:
    """The repository a checkout belongs to, by name: a WORKTREE is its main repository (JJ: *"I
    think work trees should be shown in the same repo floor"*). Its `.git` is a file, `gitdir: <repo>/.git/worktrees/
    <name>`, whatever its own folder is called; the gatherer folds it this way (TNI `reader.ts` `repoName`), and this
    used to take the checkout folder's basename, so the shop's worktrees showed as two more repos on Sunflower
    Squared (JJ). A submodule's `gitdir` points into `.git/modules`, and it stays its own."""
    hit = _REPONAME_CACHE.get(root)
    if hit:
        return hit
    name = os.path.basename(root)
    dotgit = os.path.join(root, ".git")
    if os.path.isfile(dotgit):
        try:
            with open(dotgit, encoding="utf-8") as fh:
                m = re.search(r"^gitdir:\s*(.+?)\s*$", fh.read(), re.M)
        except OSError:
            m = None
        if m:
            gitdir = os.path.normpath(os.path.join(root, m.group(1))).replace("\\", "/")
            main, sep, wt = gitdir.rpartition("/.git/worktrees/")
            if sep and main and wt and "/" not in wt:
                name = os.path.basename(main)
    _REPONAME_CACHE[root] = name
    return name


# 🔴 GIT ONLY WHEN SOMETHING THAT DECIDES THE ANSWER CHANGED. A `git status` per root every 8 s, for every root holding
# a file any agent touched in the window, came to about 9 git starts a second over ~100 worktrees, on a throttled CPU.
# A file's dirty verdict can change only when the file changes (its mtime and size, or it appears or
# goes), or the index or HEAD changes (an add, a commit, a reset, a checkout). So each root keeps its last answer under
# a key of exactly those, read by stat; an unchanged key runs no git. GIT_STATE_BACKSTOP_S re-runs it anyway, for what
# a stat can't see (a coarse clock, a ref moved by a pack).
GIT_STATE_BACKSTOP_S = 300.0


def _gitdirs(root: str) -> tuple[str, str] | None:
    """(the checkout's own gitdir, the common gitdir). A worktree's `.git` is a FILE naming its gitdir
    (`<repo>/.git/worktrees/<name>`), whose `commondir` names the main `.git`, where refs and packed-refs live."""
    dotgit = os.path.join(root, ".git")
    if os.path.isdir(dotgit):
        return dotgit, dotgit
    try:
        with open(dotgit, encoding="utf-8") as fh:
            m = re.search(r"^gitdir:\s*(.+?)\s*$", fh.read(), re.M)
    except OSError:
        return None
    if not m:
        return None
    gitdir = os.path.normpath(os.path.join(root, m.group(1)))
    common = gitdir
    try:
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as fh:
            common = os.path.normpath(os.path.join(gitdir, fh.read().strip()))
    except OSError:
        pass
    return gitdir, common


def _stamp(path: str) -> tuple | None:
    """A file's (mtime_ns, size), or None when it is missing: a deleted file is a change like any other."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def git_state_key(root: str) -> tuple | None:
    """What decides every dirty verdict in `root` but the files themselves: its index, its HEAD, the ref HEAD names
    and the packed refs, by stat, read from the real gitdir (a worktree's own index and HEAD, the common refs). None
    when the gitdir can't be found: then nothing is cached."""
    dirs = _gitdirs(root)
    if dirs is None:
        return None
    gitdir, common = dirs
    ref = None
    try:
        with open(os.path.join(gitdir, "HEAD"), encoding="utf-8") as fh:
            head = fh.read().strip()
        if head.startswith("ref:"):
            ref = head[4:].strip()
    except OSError:
        head = None
    return (head, _stamp(os.path.join(gitdir, "index")), _stamp(os.path.join(gitdir, "HEAD")),
            _stamp(os.path.join(common, *ref.split("/"))) if ref else None,
            _stamp(os.path.join(common, "packed-refs")),
            # what is ignored decides what reads as untracked: the root's .gitignore and the repo's info/exclude (a
            # .gitignore deeper in the tree, or a global excludes file, waits for the backstop)
            _stamp(os.path.join(root, ".gitignore")), _stamp(os.path.join(common, "info", "exclude")))


def _dirty_key(root: str, paths: frozenset) -> tuple | None:
    state = git_state_key(root)
    if state is None:
        return None
    return state, tuple(sorted((p, _stamp(p)) for p in paths))


# 🔴 ONLY THE FILES ASKED ABOUT, AND NOT MORE THAN ONCE PER FLOOR. A root whose files keep changing (a notes repo, edited by
# many agents) changed its key on nearly every board build, and each rerun was a WHOLE-TREE status of it (a
# profile of the running server: 14 pct of its busy samples starting git). So the status names exactly the files the
# board asks about (literal pathspecs; a file named inside an untracked folder is listed as itself, a deleted file as
# deleted), and a
# root whose asked files are unchanged runs at most once per GIT_STATUS_FLOOR_S while its key keeps moving; a newly
# asked file never waits for the floor.
GIT_STATUS_FLOOR_S = 5.0
PATHSPEC_CHUNK_CHARS = 24000          # well under Windows' 32,767-character command line

# 🔴 A ROOT WHERE GIT KEEPS FAILING WAITS, AND SAYS WHY. A failed run keeps no key and no floor, so a timeout is never
# cached as clean; for a root that ALWAYS fails that meant every board build ran it again: 64 git status a minute on one
# network share (a media server's repo, refused by git as "detected dubious ownership", exit 128), measured on the live
# server with one page open. The first failure is still retried at the next call (a passing hiccup heals at once); from
# the second in a row the root waits GIT_FAIL_FLOOR_S, doubling up to GIT_FAIL_FLOOR_MAX_S; a success clears it. Each
# failing root and git's own first line of complaint are in `git_failing()`, which status shows (`git_calls.failing`),
# so someone can fix the cause rather than pay for it.
GIT_FAIL_FLOOR_S = 60.0
GIT_FAIL_FLOOR_MAX_S = 300.0
_GIT_FAILING: dict[str, dict] = {}      # root -> {error, fails, since, next_at}


def _git_failed(root: str, error: str, now: float) -> None:
    prev = _GIT_FAILING.get(root)
    fails = (prev["fails"] if prev else 0) + 1
    wait = 0.0 if fails == 1 else min(GIT_FAIL_FLOOR_MAX_S, GIT_FAIL_FLOOR_S * 2 ** (fails - 2))
    _GIT_FAILING[root] = {"error": (error or "failed").strip().splitlines()[0][:300] if (error or "").strip()
                          else "failed", "fails": fails, "since": prev["since"] if prev else now,
                          "next_at": now + wait}


def git_failing(now: float | None = None) -> dict:
    """{root: {error, fails, since, retry_in_s}} for each root where git is failing now (status `git_calls.failing`)."""
    t = time.time() if now is None else now
    return {root: {"error": f["error"], "fails": f["fails"], "since": f["since"],
                   "retry_in_s": max(0.0, round(f["next_at"] - t, 1))} for root, f in list(_GIT_FAILING.items())}


def porcelain_paths(out: str) -> list[str]:
    """The paths of `git status --porcelain -z` output. A rename or copy entry (R or C in either column) is followed by
    its OLD path as a field of its own, with no status in front: read whole as a path (for a rename, the file left its
    old name, an uncommitted change too), never as an entry with its first three characters cut off."""
    fields = out.split("\0")
    paths, i = [], 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) <= 3:
            continue
        paths.append(entry[3:])
        if (entry[0] in "RC" or entry[1] in "RC") and i < len(fields):
            if fields[i] and (entry[0] == "R" or entry[1] == "R"):
                paths.append(fields[i])                  # a rename's old path: gone from there, uncommitted
            i += 1
    return paths


def _pathspecs(root: str, paths: frozenset) -> list[list[str]]:
    """The asked paths as literal pathspecs relative to `root` (case-blind on Windows, as its file system is), in
    chunks that each fit one command line."""
    magic = ":(literal,icase)" if os.name == "nt" else ":(literal)"
    chunks: list[list[str]] = [[]]
    size = 0
    for p in sorted(paths):
        spec = magic + os.path.relpath(p, root).replace("\\", "/")
        if chunks[-1] and size + len(spec) > PATHSPEC_CHUNK_CHARS:
            chunks.append([])
            size = 0
        chunks[-1].append(spec)
        size += len(spec) + 1
    return chunks if chunks[0] else []


# 🔴 ONE ENTRY PER ROOT COVERS EVERY LANE'S FILES (the live counter, git_calls: ~13 git status a second). The board asks
# once PER LANE and many lanes share a root (a notes repo); the entry used to be keyed by one lane's exact path set, so each
# lane's set replaced the last, the floor never held, and every lane ran its own status every build. Now the entry keeps
# the UNION of the paths asked since its last full run: a call whose paths are inside it is answered from it (within the
# floor, or while nothing moved); a call with a new file runs once, for the union and the new files together.
DIRTY_UNION_MAX = 4000      # paths kept per root; past it a run covers only what was asked (and the union restarts)


def _repo_dirty(root: str, paths: frozenset = frozenset(), whole: bool = False,
                floor_s: float | None = None) -> set:
    """The normcased paths git calls changed, deleted or untracked in `root`, among `paths` and every other path asked
    of this root since its last run (DIRTY_UNION_MAX; a caller looks up its own files in it). Run again only when a
    path not yet covered is asked, or the key over its index, HEAD and the covered files' stamps changes (no sooner
    than `floor_s`, GIT_STATUS_FLOOR_S unless the caller reads on a period, after the last look), or
    GIT_STATE_BACKSTOP_S passes."""
    now = time.time()
    # (ran_at, dirty, key or None, covered paths or None, looked_at); the key is (git state, {path: stamp}) at the run
    hit: tuple | None = _DIRTY_CACHE.get(root)
    failing = _GIT_FAILING.get(root)
    if failing and now < failing["next_at"]:
        return hit[1] if hit else set()                 # git keeps failing here: wait out its floor (_git_failed)
    union = hit[3] if hit and hit[3] is not None else None
    covered = union is not None and now - hit[0] < GIT_STATE_BACKSTOP_S and paths <= union
    floor = GIT_STATUS_FLOOR_S if floor_s is None else floor_s     # (the module's, read at the call)
    if covered and now - hit[4] < floor:
        return hit[1]                                   # every asked file covered, looked at within the floor
    if covered and hit[2] is not None:
        # ONLY THE ASKING LANE'S FILES ARE STATTED (the reviewer's note on f775542): the whole union, up to 4000 files,
        # per lane per build was the cost left. Its files and the repo's state as at the run: nothing to look at again.
        # It vouches for ITS OWN files only, so it never refreshes the root's shared look time: only a run does (the
        # reviewer's fail on 4955545: lane A's clean check refreshed it and lane B, asked next in every build, took the
        # floor shortcut with its own edit unseen until the backstop). Past the floor each lane checks its own stamps.
        state, stamps = hit[2]
        # WHOLE (annotate_git_lanes): the caller asks for every lane at once, so the check covers the whole union and
        # vouches for the root as a run would; then, and only then, it refreshes the root's look time.
        check = (union or frozenset()) if whole else paths
        if git_state_key(root) == state and all(stamps.get(p) == _stamp(p) for p in check):
            if whole and hit is not None:
                _DIRTY_CACHE[root] = (*hit[:4], now)
            return hit[1]
    # The run covers the whole union, also at the backstop: the union is refreshed in one run, not regrown lane by lane.
    ask = union | paths if union is not None and len(union | paths) <= DIRTY_UNION_MAX else paths
    before = _dirty_key(root, ask)
    dirty = set()
    chunks = _pathspecs(root, ask)
    ok = True
    why = ""
    try:
        for chunk in chunks:
            r = gitruns.run(["git", "-C", root, "status", "--porcelain", "-z", "--", *chunk],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            if r.returncode != 0:
                ok = False
                why = (r.stderr or "").strip() or f"git status exited {r.returncode}"
                break
            for rel in porcelain_paths(r.stdout or ""):
                dirty.add(os.path.normcase(os.path.normpath(os.path.join(root, rel))))
    except Exception as exc:  # noqa: BLE001 — a timeout or a git that would not start: a failure like any other
        ok = False
        why = f"{type(exc).__name__}: {exc}"
    if not ok:
        _git_failed(root, why, now)
        # A RUN THAT FAILED SAYS NOTHING: a timeout or an error used to cache an empty set for the backstop's 300 s, and
        # every file read clean, the unsafe side. Nothing is cached; the last good answer stands until the next try.
        if hit:
            _DIRTY_CACHE[root] = (hit[0], hit[1], None, hit[3], 0.0)    # no key, no floor: the next call runs again
        return hit[1] if hit else dirty
    # The key is read again AFTER the run: git status refreshes the index's stat cache (a new index mtime), and a key
    # taken before would miss every next time. If anything moved during the run, no key is kept and the next call runs.
    _GIT_FAILING.pop(root, None)                          # git answered: this root is not failing any more
    after = _dirty_key(root, ask)
    same = after is not None and after[1] == (before or (None, None))[1]
    _DIRTY_CACHE[root] = (now, dirty, (after[0], dict(after[1])) if same and after else None, ask, now)
    return dirty


def _annotate_git(files: dict) -> dict:
    """Return a copy of the per-file dict with repo/in_repo/dirty added (cache untouched).

    `repo` is the repository by name, a worktree folded into its main one (`_repo_name`); `rel` is the file's path
    inside its own checkout, so the page places a worktree's file where the same file sits in the repository's tree.
    `dirty` is still read from the checkout the file is in: a worktree has its own working tree."""
    return _annotate(files_by_lane=[files], whole=False)[0]


def annotate_git_lanes(files_by_lane: list[dict], period_s: float = 0.0) -> list[dict]:
    """`_annotate_git` for EVERY lane of one board build at once: each root is asked once, for the union of every
    lane's files in it, and that one check vouches for the whole root (`_repo_dirty(whole=True)`).

    A READER THAT BUILDS ONCE A PERIOD ACCEPTS GIT'S ANSWER UP TO ITS OWN PERIOD OLDER (floor GIT_STATUS_FLOOR_S +
    `period_s`), the document's rule (`_gatherer_doc`). With no page the alert tick builds every LIAISON_ALERT_TICK_S,
    past the 5 s floor every time, so each root whose files moved (a busy one, always) ran git every build: 85 git
    status in 5 minutes, 4.2 s of git's own CPU. Its dirty dots and its uncommitted signal may be a period late.

    🔴 ONE CHECK PER ROOT PER BUILD, NEVER PER LANE (measured on 81f8413): asked lane by lane, a build of 32 lanes over
    about a dozen roots read each root's git state ~75 times and restatted every lane's files every build, because a
    lane's clean check may vouch only for its own files and so never refreshes the root's floor. 0.19 s of a 0.34 s
    build, every 2 s, idle. The cache stays keyed by root alone: a key per lane's path set once made it worse (each
    lane's set replaced the last, and git status ran per lane)."""
    return _annotate(files_by_lane, whole=True,
                     floor_s=GIT_STATUS_FLOOR_S + period_s if period_s > 0 else None)


def _annotate(files_by_lane: list[dict], whole: bool, floor_s: float | None = None) -> list[dict]:
    roots: dict[str, str | None] = {}
    asked: dict[str, set] = {}
    for files in files_by_lane:
        for p in files:
            root = roots[p] if p in roots else roots.setdefault(p, _git_root(p))
            if root:
                asked.setdefault(root, set()).add(os.path.normpath(p))   # its own case, for the pathspec
    dirty_in = {root: _repo_dirty(root, frozenset(ps), whole=whole, floor_s=floor_s) for root, ps in asked.items()}
    out = []
    for files in files_by_lane:
        ann = {}
        for p, cnt in files.items():
            root = roots[p]
            in_repo = root is not None
            repo = _repo_name(root) if root else None
            dirty = (os.path.normcase(os.path.normpath(p)) in dirty_in[root]) if root else False
            extra = {"rel": os.path.relpath(p, root).replace("\\", "/")} if root else {}
            ann[p] = {**cnt, "repo": repo, "in_repo": in_repo, "dirty": dirty, **extra}
        out.append(ann)
    return out


# ---- the lane<->session registry --------------------------------------------


def register_lane(pane: str | None = None, lane: str | None = None, session: str | None = None,
                  harness: str | None = None, config_dir: str | None = None) -> dict:
    """Write THIS lane's one-line bridge (per-pane file, race-free). Env fills any blank:
    pane from HERDR_PANE_ID, session from CLAUDE_CODE_SESSION_ID, config_dir from
    CLAUDE_CONFIG_DIR, harness auto-detected. Returns the record (or an {error}) — the only party
    that can make this join is the agent itself, from its own environment."""
    pane = pane or os.environ.get("HERDR_PANE_ID")
    if not pane:
        return {"error": "no pane: pass pane= or run inside a herdr pane (HERDR_PANE_ID)",
                "code": "no_pane"}
    harness = harness or _detect_harness()
    session = session or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_SESSION_ID")
    config_dir = config_dir or os.environ.get("CLAUDE_CONFIG_DIR")
    log_path = _resolve_claude_log(config_dir, session) if harness == "claude-code" else None
    rec = {
        "pane": pane, "lane": lane, "harness": harness, "session_id": session,
        "config_dir": config_dir, "log_path": log_path, "cwd": os.getcwd(),
        "registered_at": _now_iso(),
    }
    reg_dir = Path(config.fleet_registry_dir())
    reg_dir.mkdir(parents=True, exist_ok=True)
    dest = reg_dir / f"{_sanitize(pane)}.json"
    dest.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    # This registration supersedes the lane's older panes (spec 055), so they stop piling up.
    pruned = prune_registry(only_lane=lane)
    return {"ok": True, "registered": rec, "file": str(dest), "superseded": pruned["removed"]}


def prune_registry(only_lane: str | None = None) -> dict:
    """Keep the newest registration per lane and ARCHIVE the rest to `config.fleet_past_dir()` (spec 055). A lane
    runs in one pane at a time, so an older registration is a pane that is gone: on 2026-10-15 the registry held 160
    files for 8 live lanes, every one read on every 2 s activity pass. Archived, not deleted (2026-11-17): `history`
    finds a lane's past sessions through them. Newest by `registered_at`, then file mtime. A file that is not a
    registry record, or names no lane, is left alone."""
    reg_dir = Path(config.fleet_registry_dir())
    by_lane: dict[str, list[tuple[str, float, Path, dict]]] = {}
    for f in reg_dir.glob("*.json") if reg_dir.exists() else []:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            lane = rec.get("lane") if isinstance(rec, dict) else None
            mtime = f.stat().st_mtime
        except (OSError, ValueError):
            continue
        if lane and (only_lane is None or lane == only_lane):
            by_lane.setdefault(lane, []).append((str(rec.get("registered_at") or ""), mtime, f, rec))
    removed = []
    past = Path(config.fleet_past_dir())
    for lane, entries in by_lane.items():
        entries.sort(key=lambda e: (e[0], e[1]), reverse=True)
        for _at, _mt, f, rec in entries[1:]:
            try:
                past.mkdir(parents=True, exist_ok=True)
                os.replace(f, past / f"{_sanitize(lane)}-{_sanitize(str(rec.get('session_id') or f.stem))}.json")
                removed.append(f.name)
            except OSError:
                continue
    return {"kept": len(by_lane), "removed": removed}


def _load_registry(include_past: bool = False) -> list:
    """The live registrations; with `include_past`, the archived ones too (`history` only: the board never reads them)."""
    dirs = [Path(config.fleet_registry_dir())] + ([Path(config.fleet_past_dir())] if include_past else [])
    recs = []
    for reg_dir in dirs:
        try:
            with os.scandir(reg_dir) as it:
                entries = sorted((e for e in it if e.name.endswith(".json") and e.is_file()), key=lambda e: e.name)
        except OSError:
            continue
        old = _REGISTRY_CACHE.get(str(reg_dir), {})
        kept: dict[str, tuple[tuple[int, int], Any]] = {}
        for e in entries:
            hit = _registry_file(e, old.get(e.path))
            if hit is None:
                continue
            kept[e.path] = hit
            if hit[1] is not None:
                recs.append(copy.deepcopy(hit[1]))
        _REGISTRY_CACHE[str(reg_dir)] = kept      # only what is listed now: a removed file leaves nothing behind
    return recs


# EACH REGISTRY FILE IS PARSED AGAIN ONLY WHEN IT CHANGED. The page's board is built every FLEET_REFRESH_S and read
# the whole registry, one open and parse per pane, twice a build; the listing carries each file's stamp for free on
# Windows. Per directory, holding only the files listed at the last load. A deep copy goes out: callers change records.
_REGISTRY_CACHE: dict[str, dict[str, tuple[tuple[int, int], Any]]] = {}


def _registry_file(e: os.DirEntry, hit: tuple | None) -> tuple | None:
    """(stamp, parsed record or None) for one listed file: `hit` again while its mtime and size hold."""
    try:
        st = e.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if hit is not None and hit[0] == stamp:
        return hit
    try:
        rec = json.loads(Path(e.path).read_text(encoding="utf-8"))
    except Exception:
        rec = None
    return (stamp, rec)


def last_progress(log_path: str | None) -> float | None:
    """When this session last wrote anything: the newest mtime of its log and its sub-agents' logs
    (`<log>/subagents/*.jsonl`), or None when the log isn't there. Claude Code appends a record for every
    message, call, result and notice, so a working agent's log grows within seconds (the hang alarm,
    alerts.py). Stats only, no read."""
    if not log_path:
        return None
    try:
        newest = os.path.getmtime(log_path)
    except OSError:
        return None
    if log_path.endswith(".jsonl"):
        try:
            with os.scandir(log_path[: -len(".jsonl")] + os.sep + "subagents") as it:
                for e in it:
                    if e.name.endswith(".jsonl"):
                        try:
                            newest = max(newest, e.stat().st_mtime)
                        except OSError:
                            pass
        except OSError:
            pass
    return newest


TURN_TAIL_BYTES = 65536
"""How much of a session log's end `turn_ended` reads: its last records, never the whole log (logs run to 100s of MB)."""


def _log_tail(log_path: str | None, tail_bytes: int = TURN_TAIL_BYTES) -> str | None:
    """The last `tail_bytes` of a log as text, or None when there is no log to read."""
    if not log_path:
        return None
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - tail_bytes))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


TURN_TAIL_MAX_BYTES = 8 << 20
"""How far back `_scan_back` reads at most. One record can be bigger than TURN_TAIL_BYTES: across 60 of this machine's
logs (145,381 records) 377 were over 64 KB, 31 over 1 MiB, the largest 2.25 MB (an api-request-blob; user
records to 1.3 MB), none over 4 MiB. 8 MiB is twice the largest seen."""


def _scan_back(log_path: str | None, find: Callable[[str], Any], start: int = TURN_TAIL_BYTES,
               cap: int = TURN_TAIL_MAX_BYTES) -> Any:
    """`find(tail)` on the log's last `start` bytes; while it answers None and the file is longer, the window doubles,
    up to `cap`, each read from the new start so a record cut at the old edge is whole. None when no window answers.

    Why (the gap on c2a2a71, vela): a lane whose last record is one big tool result has no whole
    record in the last 64 KB, so `newest_record_at` found no time and `turn_ended` no turn, and the alarm fell back to
    the stale stamp. The common case stays one read of TURN_TAIL_BYTES."""
    if not log_path:
        return None
    try:
        whole = os.path.getsize(log_path)
    except OSError:
        return None
    size = start
    while True:
        tail = _log_tail(log_path, size)
        if tail is None:
            return None
        got = find(tail)
        if got is not None or size >= cap or size >= whole:
            return got                          # an answer, the cap, or the whole file read
        size = min(size * 2, cap)


def newest_record_at(log_path: str | None, now: float, tail_bytes: int = TURN_TAIL_BYTES) -> float | None:
    """The newest `timestamp` among the records at a log's end (epoch, read back through `_scan_back` from
    `tail_bytes`), capped at `now` so a skewed clock can't hold a silence open; None when none is readable.

    Why (magnus OK, vela): antares was reported silent 150-167 min with its progress
    pinned at 13:19:43, 4 s after its registration and across a server restart, while its registered log (one copy)
    took records in time order seconds before each alert. Why the stat read stayed there is not known; the records'
    own times say the agent worked, whatever the file's stamp says."""
    def newest_in(tail: str) -> float | None:
        newest = None
        for line in tail.splitlines():
            at = line.find('"timestamp":')
            if at < 0:
                continue
            try:
                rec = json.loads(line)
                t = dt.datetime.fromisoformat(str(rec["timestamp"]).replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            newest = t if newest is None else max(newest, t)
        return newest
    newest = _scan_back(log_path, newest_in, tail_bytes)
    return None if newest is None else min(newest, now)


def turn_ended(log_path: str | None, tail_bytes: int = TURN_TAIL_BYTES) -> bool | None:
    """Did this session's last turn END, so the agent sits at its prompt? From its log's last conversation
    record: `system` `turn_duration` (written as a turn ends) or an `assistant` reply with `stop_reason` `end_turn` is
    True; an `assistant` call (`tool_use`) or a `user` record (a prompt, or a call's result the model hasn't answered)
    is False: mid-turn, the state a real hang is in. Other records, and `user` records that start no turn
    (`_not_a_request`: a local command, a meta record, a compaction's summary), are skipped. None when the log can't be read or has
    no such record (another harness: its alarm stands as before).

    Why (magnus): `lane_hung` fired for rigel, lyra and pollux at 34 to 39 min while each sat idle at
    its prompt with only its background watch running. herdr calls a pane with a live background shell working, so the
    agent-state file did too, while each log ended on `end_turn` then `turn_duration`."""
    def last_turn_word(tail: str) -> bool | None:
        for line in reversed(tail.splitlines()):  # (a cut first line is a piece of a record: it doesn't parse)
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("type")
            if kind == "event_msg" and isinstance(rec.get("payload"), dict):
                event = rec["payload"].get("type")
                if event in ("task_complete", "turn_aborted"):
                    return True
                if event == "task_started":
                    return False
            if kind == "system" and rec.get("subtype") == "turn_duration":
                return True
            if kind == "assistant":
                msg = rec.get("message")
                return isinstance(msg, dict) and msg.get("stop_reason") == "end_turn"
            if kind == "user" and not _not_a_request(rec):
                return False
        return None
    return _scan_back(log_path, last_turn_word, tail_bytes)


LOCAL_RECORD_TAGS = ("<command-name>", "<command-message>", "<local-command-stdout>", "<local-command-stderr>",
                     "<local-command-caveat>", "<bash-input>", "<bash-stdout>", "<bash-stderr>")
"""What Claude Code writes as a `user` record for a slash command or `!` shell line run at its prompt: its output goes
to the user, not as a request, so no turn starts (this machine's logs: `/effort`, `/rename`, each `<command-name>` then
`<local-command-stdout>`, then nothing until his next prompt)."""


def _not_a_request(rec: dict) -> bool:
    """A `user` record that starts no turn, so `turn_ended` reads past it (found on 75732bb, vela: "a
    stray user record must not read as mid-turn"): a meta record (`isMeta`, a caveat or reminder), the summary a
    compaction writes (`isCompactSummary`: what came before it says whether a turn was running), or a local command's
    record (LOCAL_RECORD_TAGS)."""
    if rec.get("isMeta") or rec.get("isCompactSummary"):
        return True
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        content = next((b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"), None)
    return isinstance(content, str) and content.lstrip().startswith(LOCAL_RECORD_TAGS)


PANE_MID_TURN = "esc to interrupt"
"""Claude Code's footer while a turn runs. At an idle prompt it reads `✻ <verb> for 17s · done 4:55 PM`, with
`· 3 shells still running` when background shells are live (rigel's pane)."""
PANE_TURN_DONE = re.compile(r"✻ .* · done \d")


def pane_mid_turn(text: str | None, tail: int = 15) -> bool | None:
    """Is a turn running on this pane's screen, from its last `tail` lines? True on the in-turn footer, False on the
    done footer, None when the screen says neither (unreadable, another harness, scrolled)."""
    if not text:
        return None
    lines = [ln for ln in str(text).splitlines() if ln.strip()][-tail:]
    if any(PANE_MID_TURN in ln for ln in lines):
        return True
    if any(PANE_TURN_DONE.search(ln) for ln in lines):
        return False
    return None


def lane_session_start(lanes: list[str], registry: list | None = None) -> dict[str, float]:
    """{lane: epoch of its NEWEST registration's `registered_at`}: when the lane's current session began, the same
    clock herdr-grid's resume-point gate reads (a launch registers the session before the agent starts)."""
    out: dict[str, tuple[str, float]] = {}
    for reg in (_load_registry() if registry is None else registry):
        lane, at = reg.get("lane"), str(reg.get("registered_at") or "")
        if lane not in lanes or not at:
            continue
        try:
            t = dt.datetime.fromisoformat(at).timestamp()
        except ValueError:
            continue
        if at >= (out.get(lane) or ("", 0.0))[0]:
            out[lane] = (at, t)
    return {lane: t for lane, (_at, t) in out.items()}


def lane_progress(lanes: list[str], registry: list | None = None) -> dict[str, float]:
    """{lane: last_progress} from each lane's NEWEST registration (a relaunched lane leaves one per pane)."""
    return {lane: d["at"] for lane, d in lane_progress_judged(lanes, registry).items()}


def lane_progress_judged(lanes: list[str], registry: list | None = None) -> dict[str, dict]:
    """{lane: {at, log, pane, session, registered_at, registrations}}: `lane_progress` with what it judged by, so a
    hang alarm names the log it read. Antares was reported silent for 2.5 h with its progress pinned at
    13:19:43 while its registered log took 1,673 records, and the stamp named no log, so the cause couldn't be found
    (the audit). `registrations` counts the lane's registrations in the registry: more than one is a
    lane in two panes, and only the newest is read."""
    newest: dict[str, dict] = {}
    count: dict[str, int] = {}
    for reg in (_load_registry() if registry is None else registry):
        lane = reg.get("lane")
        if lane not in lanes:
            continue
        count[lane] = count.get(lane, 0) + 1
        if str(reg.get("registered_at") or "") >= str((newest.get(lane) or {}).get("registered_at") or ""):
            newest[lane] = reg
    out: dict[str, dict] = {}
    for lane, reg in newest.items():
        t = last_progress(reg.get("log_path"))
        if t is not None:
            out[lane] = {"at": t, "log": reg.get("log_path"), "pane": reg.get("pane"),
                         "session": reg.get("session_id"), "registered_at": reg.get("registered_at"),
                         "registrations": count[lane]}
    return out


# ---- herdr's panes (spec 058) ------------------------------------------------------
# Only WHERE a worker's pane is, so a lead alert can name it and the stall check can read its screen.
# Whether an agent is working or idle is not read here: that is the agent-state file's
# (`agent_state.py`, TNI spec 002 FR11). Read-only: `pane list` and `pane read` change nothing.


def parse_herdr_pane_ids(data) -> dict[str, str]:
    """`herdr pane list` JSON -> {pane label: pane_id} for labelled agent panes (spec 058: the alert
    names the pane to read, and the stall check reads it)."""
    try:
        panes = data["result"]["panes"]
    except (TypeError, KeyError, IndexError):
        return {}
    if not isinstance(panes, list):
        return {}
    out: dict[str, str] = {}
    for p in panes:
        if isinstance(p, dict) and p.get("agent") and p.get("label") and p.get("pane_id"):
            out.setdefault(str(p["label"]), str(p["pane_id"]))
    return out


def parse_herdr_live_pane_ids(data) -> set[str]:
    """`herdr pane list` JSON -> EVERY pane id it lists, labelled or not, agent or not: what is alive. The label map
    above keeps one pane per label, so two live panes under one label, or an agent pane with no label, would read as
    dead to anything that asks 'is this pane alive' of it (the context bar's footer read skips dead panes)."""
    try:
        panes = data["result"]["panes"]
    except (TypeError, KeyError, IndexError):
        return set()
    if not isinstance(panes, list):
        return set()
    return {str(p["pane_id"]) for p in panes if isinstance(p, dict) and p.get("pane_id")}


HERDR_CALLS: dict[str, Any] = {"since": time.time(), "counts": {}}
"""Every herdr process this server started, by subcommand ('pane read', 'pane list'), since it started: each one is a
new process Defender scans, so `status` shows the count (mizar, 2026-11-15: ~51 pane reads in 70 s)."""


def _herdr_run(args: list[str]) -> str | None:
    exe = config.herdr_exe()     # none on an isolated run unless the run names one: a rig never reads his live panes
    if not exe:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    sub = " ".join(str(a) for a in args[:2])
    HERDR_CALLS["counts"][sub] = HERDR_CALLS["counts"].get(sub, 0) + 1
    loopcost.note_herdr()        # and to the loop_cost part it ran in, so `status` says who started it
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=config.HERDR_STATUS_TIMEOUT_S, creationflags=flags)
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None


_PANES_SEEN: dict[str, Any] = {"at": 0.0, "panes": {}, "live": set(), "tried_at": 0.0, "ok": None}
"""The last answer herdr gave to `pane list` (`at`, `panes` by label, `live` every pane id) and the last TRY
(`tried_at`, `ok`), a failure included: every call records it, so the liaison alert loop and the server's pane refresh
keep it current for free."""


def herdr_panes() -> dict[str, str]:
    """{label: pane_id} for labelled agent panes, from one `herdr pane list`; {} when herdr is absent,
    failing or slow (spec 058). Records the answer, and the failure, in _PANES_SEEN."""
    _PANES_SEEN["tried_at"] = time.time()
    out = _herdr_run(["pane", "list"])
    try:
        data = json.loads(out) if out and out.strip() else None
    except ValueError:
        data = None
    if data is None:
        _PANES_SEEN["ok"] = False          # the last good list is kept; its age says how old it is
        return {}
    got = parse_herdr_pane_ids(data)
    _PANES_SEEN.update(at=time.time(), panes=dict(got), live=parse_herdr_live_pane_ids(data), ok=True)
    return got


def cached_agent_panes() -> tuple[dict[str, str], float | None]:
    """The agent panes herdr last reported LIVE ({label: pane_id}) and how many seconds ago (None: never). NEVER
    starts herdr: a turn reads this and routes at once (mizar on f4b88ef: a slow herdr added up to 2 s to every turn).
    The server refreshes it on its own clock (server._pane_refresh_loop). A registration file is not a live pane:
    nothing prunes the registry (396 files on 11-15), so 'registered' read 29 agents as up (mizar, on 3ed7420)."""
    at = float(_PANES_SEEN.get("at") or 0)
    return dict(_PANES_SEEN.get("panes") or {}), (round(time.time() - at, 1) if at else None)


def cached_live_pane_ids() -> tuple[set[str], float | None]:
    """Every pane id herdr last listed, from the same answer as cached_agent_panes, and its age (None: never). NEVER
    starts herdr. For 'is this registered pane alive': the label map holds one pane per label, this holds them all."""
    at = float(_PANES_SEEN.get("at") or 0)
    return set(_PANES_SEEN.get("live") or ()), (round(time.time() - at, 1) if at else None)


def herdr_pane_tail(pane_id: str, lines: int = 40) -> str | None:
    """The last `lines` lines of a pane's recent output (read-only), or None when it cannot be read."""
    if not pane_id:
        return None
    return _herdr_run(["pane", "read", pane_id, "--source", "recent", "--lines", str(int(lines))])


# ---- the board --------------------------------------------------------------


def build_board(hours: int = 24) -> dict:
    """Join the registry (session<->lane) + the per-harness log reader into per-lane file activity.

    Registry-driven (not herdr-driven): Command Bridge already knows its own lanes and their live
    state, so this contributes only the OBJECTIVE work — files read/edited/written, git status,
    last commit — keyed to a lane by the registry. Pure data; the CLI prints it and the server
    (spec 021) merges it onto the ready frame / a `lane_activity` broadcast."""
    since_utc = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    lanes = []
    # ONE READ PER DISTINCT LOG (spec 054). A lane relaunched into new panes leaves a registry file
    # per pane, all naming the same session log: 160 entries named 18 logs on 2026-10-15, so every
    # pass read each log (and globbed its subagents) ~9 times, ~40,000 file operations per pass.
    seen: dict[tuple, dict] = {}
    for reg in _load_registry():
        key = (reg.get("harness"), reg.get("log_path"))
        activity: dict | None = seen.get(key)
        if activity is None:
            reader = READERS.get(reg.get("harness"))
            activity = (reader(reg.get("log_path"), since_utc) if reader
                        else {"error": f"no reader for harness {reg.get('harness')}"})
            if "error" not in activity:
                # the commits this lane made, per repo box they landed in (JJ; vela)
                activity["repo_commits"] = commits_by_repo(activity.get("commit_dirs"))
            seen[key] = activity
        lanes.append({
            "lane": reg.get("lane"),
            "pane": reg.get("pane"),
            "harness": reg.get("harness"),
            "registered": True,
            "activity": activity,
        })
    # Git for every lane at once, one check per root per build (annotate_git_lanes), as the gatherer's board does: the
    # parser's board is what the page draws while the gatherer is down, and it asked lane by lane.
    acts = [a for a in seen.values() if isinstance(a.get("files"), dict)]
    for a, files in zip(acts, annotate_git_lanes([a["files"] for a in acts]), strict=False):
        a["files"] = files
    lanes.sort(key=lambda r: (r.get("activity", {}).get("counts", {}) or {}).get("edit", 0)
               + (r.get("activity", {}).get("counts", {}) or {}).get("write", 0), reverse=True)
    return {"window_hours": hours, "since_utc": since_utc.isoformat(timespec="seconds"),
            "generated": _now_iso(), "server_epoch": time.time(), "lanes": lanes}


# ---- hidden repos (spec 045) --------------------------------------------------
# JJ, voice, before a public demo: the repo canvas shows every repo the agents touched,
# private work repos included — "just a way to ask you to clean the ribbon, say which boxes to remove.
# Just that." A persisted set of repo names (as the box shows them) that the server drops from the
# page's fleet payload. The board itself stays whole, so `fleet` still reports the truth and `hide`
# can tell a real repo from a mis-heard name.


def hidden_path() -> str:
    """Beside the fleet registry's default home, in the session dir, so it moves with COMMAND_BRIDGE_DIR."""
    return os.path.join(config.session_dir(), ".agent-fleet", "hidden.json")


def load_hidden() -> list[str]:
    """The hidden repo names, in the order hidden. Never raises: a missing or bad file hides nothing."""
    try:
        with open(hidden_path(), encoding="utf-8") as fh:
            repos = (json.load(fh) or {}).get("repos") or []
        return [str(r) for r in repos if isinstance(r, str) and r]
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def _save_hidden(repos: list[str]) -> None:
    path = Path(hidden_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"repos": repos}, indent=1), encoding="utf-8")
    os.replace(tmp, path)   # atomic: the server reads this every broadcast


def known_repos(board: dict) -> list[str]:
    """Every repo name a box can show for this board (files inside a git repo), sorted."""
    names = set()
    for row in board.get("lanes", []):
        for f in ((row.get("activity") or {}).get("files") or {}).values():
            if isinstance(f, dict) and f.get("in_repo") and f.get("repo"):
                names.add(str(f["repo"]))
    return sorted(names, key=str.lower)


def hide_repos(names: list[str], known: list[str]) -> dict:
    """Hide each name that matches a known (or already hidden) repo, case-insensitively, stored in
    the box's own spelling. Names matching nothing are REPORTED in `unknown`, never stored — a
    dictated name is fuzzy, and a typo persisted would hide nothing while reading as done."""
    hidden = load_hidden()
    canon = {r.lower(): r for r in list(known) + hidden}
    have = {r.lower() for r in hidden}
    added, unknown = [], []
    for n in names:
        real = canon.get(n.strip().lower())
        if real is None:
            unknown.append(n)
        elif real.lower() not in have:
            hidden.append(real)
            have.add(real.lower())
            added.append(real)
    if added:
        _save_hidden(hidden)
    out: dict = {"hidden": hidden, "added": added}
    if unknown:
        out["unknown"] = unknown
        out["known"] = known
        if len(unknown) == len(names):   # nothing matched at all: a failure, not a partial success
            out.update(error=f"no repo box is named {', '.join(unknown)}",
                       code="unknown_repo",
                       remedy="command-bridge fleet hide <one of `known`> — names match the box "
                              "label, case-insensitively")
    return out


def unhide_repos(names: list[str], everything: bool = False) -> dict:
    """Show hidden repos again: the named ones (case-insensitive) or, with `everything`, all."""
    hidden = load_hidden()
    if everything:
        removed, not_hidden = hidden, []
        hidden = []
    else:
        want = {n.strip().lower() for n in names}
        removed = [r for r in hidden if r.lower() in want]
        hidden = [r for r in hidden if r.lower() not in want]
        not_hidden = [n for n in names if n.strip().lower() not in {r.lower() for r in removed}]
    if removed:
        _save_hidden(hidden)
    out: dict = {"hidden": hidden, "removed": removed}
    if not_hidden:
        out["not_hidden"] = not_hidden
    return out


# ---- pinned repo boxes (backlog 2026-09-22, part a) ------------------------------
# JJ: "allow me to move the repos in the canvas so that I can position them accordingly ...
# it doesn't make sense that the repo is so far away from that agent." He drags a box; the page posts
# where it landed and the packer leaves it there. Kept beside hidden.json so a pin survives a reload, a
# restart and another device, and `fleet unpin` (or a double-tap on the box) hands it back to the packer.


PIN_LIMIT = 20000
"""A pin's |x| and |y| in canvas units are clamped to this (mizar, 2026-11-13): the packed block spans a few
thousand, so this leaves room to place a box far out while a bad drop or a hand-edited file can't lose one."""


def _clamp(v: float) -> float:
    return max(-PIN_LIMIT, min(PIN_LIMIT, float(v)))


def pins_path() -> str:
    return os.path.join(config.session_dir(), ".agent-fleet", "pins.json")


def load_pins() -> dict[str, list[float]]:
    """`{repo: [x, y]}` in canvas units. Never raises: a missing or bad file, or a bad entry, pins nothing."""
    try:
        with open(pins_path(), encoding="utf-8") as fh:
            raw = (json.load(fh) or {}).get("pins") or {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    out: dict[str, list[float]] = {}
    if not isinstance(raw, dict):
        return out
    for name, xy in raw.items():
        if not (isinstance(name, str) and name and isinstance(xy, list) and len(xy) == 2):
            continue
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in xy):
            out[name] = [_clamp(xy[0]), _clamp(xy[1])]
    return out


def _save_pins(pins: dict[str, list[float]]) -> None:
    path = Path(pins_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"pins": pins}, indent=1), encoding="utf-8")
    os.replace(tmp, path)   # atomic: the server reads this every broadcast


def save_pin(repo: str, x: float, y: float) -> dict[str, list[float]]:
    """Pin `repo`'s box at canvas (x, y); a second drag moves it. Returns every pin."""
    pins = load_pins()
    pins[repo] = [_clamp(x), _clamp(y)]
    _save_pins(pins)
    return pins


def unpin_repos(names: list[str], everything: bool = False) -> dict:
    """Hand pinned boxes back to the packer: the named ones (case-insensitive) or, with `everything`, all."""
    pins = load_pins()
    if everything:
        removed, not_pinned = list(pins), []
        pins = {}
    else:
        want = {n.strip().lower() for n in names}
        removed = [r for r in pins if r.lower() in want]
        pins = {r: xy for r, xy in pins.items() if r.lower() not in want}
        not_pinned = [n for n in names if n.strip().lower() not in {r.lower() for r in removed}]
    if removed:
        _save_pins(pins)
    out: dict = {"pins": pins, "removed": removed}
    if not_pinned:
        out["not_pinned"] = not_pinned
    return out


def filter_hidden(lanes: dict, hidden: list[str]) -> dict:
    """PURE: the page's `{lane: activity}` map with every file in a hidden repo dropped (new dicts)."""
    if not hidden:
        return lanes
    gone = {h.lower() for h in hidden}
    out = {}
    for name, act in lanes.items():
        files = act.get("files")
        if isinstance(files, dict):
            kept = {p: f for p, f in files.items()
                    if not (isinstance(f, dict) and str(f.get("repo") or "").lower() in gone)}
            act = {**act, "files": kept, "files_touched": len(kept)}
        out[name] = act
    return out


_CACHE = {"ts": 0.0, "hours": None, "data": None}
_SOURCE: dict = {"last": None, "down_until": 0.0, "error": None}
_GDOC: dict = {"doc": None, "at": 0.0, "inflight": False}
_GDOC_LOCK = threading.Lock()


# HOW MANY BOARD FETCHES CAME BACK WHOLE, UNCHANGED (a 304: the held document kept) OR FAILED, since the server started
# (status --debug `gatherer_fetches`). A whole one is read and parsed (about 11 ms of CPU at the live document's
# 1.2 MB, measured on a made-up one); the count says how often that happens on the live server.
_GDOC_COUNTS: dict = {"whole": 0, "delta": 0, "unchanged": 0, "failed": 0, "bytes": 0, "parse_s": 0.0}


def gatherer_fetch_counts() -> dict:
    """The board fetches since start, by outcome (`_GDOC_COUNTS`), a copy; `boards`, the boards by the path that made
    them (`_BOARD_PATHS`): a fetch nobody's board uses is the waste this shows."""
    with _GDOC_LOCK:
        return {**_GDOC_COUNTS, "boards": dict(_BOARD_PATHS)}


# WHICH PATH MADE EACH BOARD (gatherer_board's, built or reused, or fleet.py's parser), since start. With no page open
# every board came from the parser while the gatherer was fetched every tick, and nothing said so.
_BOARD_PATHS: dict = {"gatherer_built": 0, "gatherer_reused": 0, "parser": 0}


def _count_board(path: str) -> None:
    with _GDOC_LOCK:
        _BOARD_PATHS[path] = _BOARD_PATHS.get(path, 0) + 1


def _fetch_gatherer_doc() -> None:
    """One bounded fetch of `/entities` into `_GDOC` (the last good document), or a back-off and its reason. The fetch
    names the document already held (`held`): a gatherer that has published nothing since answers "unchanged" and the
    held one is kept, fresh again, with nothing read or parsed (gatherer_board.fetch_entities).
    IT ENDS INTO THE STATE IT STARTED FOR, read once at its start: a fetch that outlives the server state it was asked for
    (a test's fresh server, each test) never hands the next one a document it didn't fetch."""
    from . import gatherer_board
    gdoc, source, first, counts = _GDOC, _SOURCE, _GDOC_FIRST, _GDOC_COUNTS
    held = gdoc["doc"]
    last = gatherer_board.LAST_FETCH
    last.update(kind=None, bytes=0, parse_s=0.0)
    try:
        doc = gatherer_board.fetch_entities(held=held)
        with _GDOC_LOCK:
            gdoc.update(doc=doc, at=time.time())
            source["error"] = None
            # (what the fetch says it was; a fetch that doesn't say, a test's stand-in, by whether held came back)
            kind = last.get("kind") or ("unchanged" if held is not None and doc is held else "whole")
            counts[kind] += 1
            counts["bytes"] += int(last.get("bytes") or 0)
            counts["parse_s"] += float(last.get("parse_s") or 0.0)
    except Exception as exc:   # down, hung, slow, or a document this can't read
        with _GDOC_LOCK:
            source.update(down_until=time.time() + config.GATHERER_RETRY_S, error=f"{type(exc).__name__}: {exc}")
            counts["failed"] += 1
    finally:
        gdoc["inflight"] = False
        first.set()


_GDOC_FIRST = threading.Event()
"""Set once the server's FIRST gatherer fetch has ended, either way. Until then a board waits for that fetch rather than
running fleet.py's parser cold: the cold parse measured 43.6 s over 427 registrations, and the page's
ready frame awaits the board, so after a restart his cards stayed empty about 40 s while the gatherer answered in
0.07 s. JJ: "The agent cards took a while to load ... I had to restart the UI." Bounded by the fetch's own
deadline (GATHERER_TIMEOUT_S), so a gatherer down at start costs at most that once."""


def warm_gatherer_doc() -> None:
    """Start the first gatherer fetch now (serve start), so the first page's board finds a document waiting."""
    _gatherer_doc(False)


_GDOC_WAKE = threading.Event()
_GDOC_WORKER: dict = {"thread": None}
_GDOC_WORKER_LOCK = threading.Lock()


def _gatherer_worker() -> None:
    """THE ONE FETCH THREAD, for the server's life: it sleeps until a push finds the document due, then fetches. A thread
    started per fetch was about 27 a minute while a page was open; a start costs little CPU, but each short thread's CPU
    was counted only among ended threads, so the fetch's own cost could not be read by name (scripts/threadcpu.py)."""
    # (its wake and its slot, read once at its start, as a fetch reads its state: a thread replaced mid-fetch still hears
    # its own wake, and leaves on it)
    wake, slot = _GDOC_WAKE, _GDOC_WORKER
    while True:
        wake.wait()
        # (a thread no longer the registered one leaves, and leaves the wake for the one that is: never two fetching)
        if slot["thread"] is not threading.current_thread():
            return
        wake.clear()
        _fetch_gatherer_doc()


def _wake_gatherer_worker() -> None:
    """Hand one fetch to the fetch thread, starting it first if it isn't running (the first fetch, or one that died)."""
    with _GDOC_WORKER_LOCK:
        t = _GDOC_WORKER["thread"]
        if t is None or not t.is_alive():
            t = threading.Thread(target=_gatherer_worker, name="gatherer-fetch", daemon=True)
            _GDOC_WORKER["thread"] = t
            t.start()
    _GDOC_WAKE.set()


def _gatherer_doc(wait: bool, period_s: float = 0.0) -> tuple[dict | None, str | None]:
    """The gatherer's document to draw, or (None, why not).

    `wait=False` (the server's push) NEVER waits on the gatherer: a fetch runs on the one fetch thread
    (`_gatherer_worker`), at most one at a time, and the board draws the last good document while it is under
    GATHERER_STALE_S old. A slow gatherer (one byte
    a second froze the push for 45 s) costs a thread, not the push. `wait=True` (the CLI, one shot) fetches when
    it has nothing fresh, bounded by the fetch's total deadline.

    A READER THAT ASKS EVERY `period_s` ACCEPTS A DOCUMENT UP TO ITS OWN PERIOD OLDER (`period_s` + GATHERER_STALE_S).
    Its own read is what wakes the fetch, so the newest document it can ever find is the one fetched just after its
    last read, one period ago. The alert tick asks every LIAISON_ALERT_TICK_S with no page open: under the fixed limit
    every one of its boards fell to fleet.py's parser, and every fetch it woke went unused."""
    now = time.time()
    with _GDOC_LOCK:
        doc, age = _GDOC["doc"], now - _GDOC["at"]
        due = age >= config.GATHERER_REFRESH_S and not _GDOC["inflight"] and now >= _SOURCE["down_until"]
        if due:
            _GDOC["inflight"] = True
    if due and wait:
        _fetch_gatherer_doc()
        with _GDOC_LOCK:
            doc, age = _GDOC["doc"], time.time() - _GDOC["at"]
    elif due:
        _wake_gatherer_worker()
    if doc is None and not _GDOC_FIRST.is_set() and not _SOURCE["error"]:
        # A fresh server: no document only because the first fetch hasn't ended. Wait for it (the fetch's own
        # deadline, plus a little) instead of falling to the cold parser; see _GDOC_FIRST.
        _GDOC_FIRST.wait(config.GATHERER_TIMEOUT_S + 0.5)
        with _GDOC_LOCK:
            doc, age = _GDOC["doc"], time.time() - _GDOC["at"]
    if doc is not None and age <= config.GATHERER_STALE_S + max(0.0, period_s):
        return doc, None
    if _SOURCE["error"]:
        return None, _SOURCE["error"]
    return None, ("no document from the gatherer yet" if doc is None
                  else f"the gatherer's last document is {age:.0f} s old")


# THE BOARD BUILT FROM AN UNCHANGED GATHERER DOCUMENT IS KEPT, NOT REBUILT. With no page open the alert tick builds the
# board itself every 16 s, past cached_board's 1 s TTL, and each build maps the whole document onto the registry and
# runs git for every repo root (alert.board_build: 10.8 s of CPU in 15 min on the live server, 0.19 s a build), while
# the document itself came back "unchanged" (a 304). So the built board is kept with what it was built from: the
# document (its seq and t), the registry's records, the ended-runs ring and the window. Git and the window's cutoff can
# move with none of those (a commit made by hand, the clock), so a kept board is reused for BOARD_REUSE_MAX_S at most.
# A reused board gets the clock's fields anew (`server_epoch`, `generated`, `since_utc`) on a board of the caller's own
# (its own top-level dict and lanes list); the lane rows are shared read-only, as cached_board already hands one board
# to all its readers. A deep copy was measured at 54 ms a call on a board of the live size (35 lanes x 200 files),
# over a quarter of the build it saves. Ages are read from the boards' absolute times, so they keep advancing.
_BUILT: dict = {"key": None, "at": 0.0, "board": None}
_BUILT_LOCK = threading.Lock()


def _built_key(doc: dict, registry: list, ended, hours: float) -> tuple:
    """What a gatherer board is built from, as a comparable value. PURE."""
    last = ended[-1] if len(ended) else None
    return (doc.get("seq"), doc.get("t"), json.dumps(registry, sort_keys=True, default=str),
            len(ended), id(last), (last or {}).get("t") if isinstance(last, dict) else None, hours)


def _reused_board(key: tuple, now: float) -> dict | None:
    """The kept board, as of `now`, when it was built from `key` under BOARD_REUSE_MAX_S ago; else None."""
    with _BUILT_LOCK:
        if _BUILT["board"] is None or _BUILT["key"] != key or now - _BUILT["at"] >= config.BOARD_REUSE_MAX_S:
            return None
        kept = _BUILT["board"]
    board = {**kept, "lanes": list(kept.get("lanes") or [])}
    hours = float(board.get("window_hours") or 0)
    board["server_epoch"] = now
    board["generated"] = _now_iso()
    board["since_utc"] = (dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
                          + dt.timedelta(seconds=now - hours * 3600)).isoformat(timespec="seconds")
    return board


def board_from_source(hours: int = 24, wait: bool = True, period_s: float = 0.0) -> dict:
    """The board from `config.fleet_source()` (TNI spec 005 stage 2, "migrate").

    `gatherer`: the gatherer's `/entities`, mapped onto the registry's lanes (`gatherer_board.build_board`), sub-agents
    included, in `build_board`'s shape. While it can't be read, fleet.py's own parser (`build_board`), and the board
    says `source: fleet` and why (`fallback`); see `_gatherer_doc` for `wait`. `fleet`: the parser.

    The gatherer's totals cover its own window (`window_s`, 24 h) and nothing else: their counts can't be cut to a
    shorter window, nor stretched to a longer one. Asked for another window, the board is an error naming the one it
    can give (`invalid_input`), never the 24-hour counts under another label.

    `period_s`: how often the caller asks (see `_gatherer_doc`). Each board counts the path that made it in
    `_BOARD_PATHS` (status --debug `gatherer_fetches.boards`): the gatherer's built or reused, or the parser's."""
    now = time.time()
    fell = None
    if config.fleet_source() == "gatherer":
        doc, fell = _gatherer_doc(wait, period_s)
        if doc is not None:
            from . import gatherer_board
            window_h = float(doc.get("window_s") or 0) / 3600
            if window_h and abs(window_h - hours) > 1e-9:
                return {"error": f"the gatherer's totals cover the last {window_h:g} h, so it can't give {hours:g} h",
                        "code": "invalid_input",
                        "remedy": f"command-bridge fleet --hours {window_h:g}   (or, for fleet.py's own reading of "
                                  f"{hours:g} h: COMMAND_BRIDGE_FLEET_SOURCE=fleet command-bridge fleet --hours {hours:g})",
                        "source": "gatherer", "window_hours": hours, "server_epoch": now, "lanes": []}
            try:
                registry = _load_registry()
                key = _built_key(doc, registry, gatherer_board.STREAM.ended, hours)
                board = _reused_board(key, now)
                path = "gatherer_reused"
                if board is None:
                    # (the period only when set: a reader without one builds exactly as before)
                    board = (gatherer_board.build_board(doc, registry, now, hours, period_s=period_s) if period_s
                             else gatherer_board.build_board(doc, registry, now, hours))
                    path = "gatherer_built"
                    with _BUILT_LOCK:
                        _BUILT.update(key=key, at=now, board={**board, "lanes": list(board.get("lanes") or [])})
                _count_board(path)
                _SOURCE["last"] = "gatherer"
                return board
            except Exception as exc:   # a document this can't read: the board still draws
                fell = f"{type(exc).__name__}: {exc}"
    if _SOURCE["last"] == "gatherer":
        # Back on the parser after serving from the gatherer: reseed from each log's tail, rather than reading
        # everything appended since the parser last ran (hours of logs, measured 42 s for a whole re-read).
        with _LOG_LOCK:
            _LOG_STATE.clear()
    _SOURCE["last"] = "fleet"
    board = build_board(hours)
    _count_board("parser")
    board["source"] = "fleet"
    if fell:
        board["fallback"] = fell
    return board


def cached_board(hours: int = 24, ttl: float = 1.0, wait: bool = True, period_s: float = 0.0) -> dict:
    """`board_from_source` behind a short TTL, so a ~1s poll and several near-simultaneous readers do not
    each re-run the git + log pass. Incremental tailing makes the uncached call cheap too (measured
    42s full re-read -> ~0.1s tail); this just collapses a burst. The server's push passes `wait=False`;
    `period_s`, how often the caller asks (`_gatherer_doc`)."""
    now = time.time()
    if _CACHE["data"] is not None and _CACHE["hours"] == hours and (now - _CACHE["ts"]) < ttl:
        return _CACHE["data"]
    data = board_from_source(hours, wait, period_s)
    _CACHE.update(ts=now, hours=hours, data=data)
    return data


def board_markdown(result: dict, top: int = 3) -> str:
    """The board as a compact table, in Markdown (no command prints it: `fleet` has no Markdown flag)."""
    out = ["# Agent Fleet — objective activity", "",
           f"*From the session logs + git. No self-reporting. "
           f"Last {result['window_hours']}h · {result['generated'][:16].replace('T', ' ')}*", "",
           "| lane | edits | writes | reads | bash | commits | files | top files |",
           "|---|--:|--:|--:|--:|--:|--:|---|"]
    for r in result["lanes"]:
        act = r.get("activity", {})
        c = act.get("counts") or {}
        files = act.get("files") or {}
        ranked = sorted(files.items(),
                        key=lambda kv: (kv[1].get("edit", 0) + kv[1].get("write", 0), kv[1].get("read", 0)),
                        reverse=True)[:top]
        short = ", ".join(Path(p).name for p, _ in ranked) or "—"
        out.append(f"| {r.get('lane') or '?'} | {c.get('edit', 0)} | {c.get('write', 0)} | "
                   f"{c.get('read', 0)} | {c.get('bash', 0)} | {c.get('commits', 0)} | "
                   f"{act.get('files_touched', 0)} | {short} |")
    return "\n".join(out)
