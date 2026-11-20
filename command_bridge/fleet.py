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
comes from the optional agent-state file, read through `agent_state.py`.

STDLIB ONLY, like `config` — this is imported by the server and must add no dependency.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import math
import ntpath
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import config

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
# ONE READER AT A TIME (JJ, 2026-10-05: "I don't see their interactions for Rigel and Sirius"). The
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


# ---- shell commands as fleet activity (JJ, 2026-09-28) -----------------------------------------
# "I was thinking about diagramming the other commands like we do the files … git would be the box,
# and inside of git we would have status, commit." Every Bash/PowerShell tool call is split into
# (command, subcommand) so the fleet can draw a box per command and a dot per subcommand, the same
# way it draws repos and files. The split is heuristic by necessity — a command line is free text —
# so it errs toward dropping noise (shell keywords, inline code bodies, trivial read-only utilities)
# rather than inventing commands.
_SUBCOMMAND_TOOLS = {"git", "command-bridge", "herdr", "gh", "az", "npm", "pip", "uv", "docker",
                     "kubectl", "wacli", "jira", "mcporter", "agent-mail", "obsidian", "claude",
                     "codex", "winget", "choco", "ngrok", "tailscale", "cargo", "go", "dotnet"}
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


def normalize_command(line: str) -> list[tuple[str, str | None]]:
    """A shell command line -> the (command, subcommand) pairs it invokes, noise dropped.

    Chained segments (`&&`, `||`, `;`, newlines) each count; an inline code body (`python -c "…"`,
    a heredoc, `pwsh -Command …`) is cut off first, since its `;` and newlines are code, not command
    boundaries. An interpreter running a script is charted as the SCRIPT (`fleet.py register`), and
    `python -c` as `python` / `-c (inline)`. A subcommand is only kept for tools that have them."""
    out: list[tuple[str, str | None]] = []
    inline = bool(re.search(r"\b(python3?|py)\s+-c\s", line))
    head_part = re.split(r"\s-c\s|<<|\s-Command\s", line, maxsplit=1)[0]
    for seg in re.split(r"&&|\|\||;|\n|\|", head_part):
        toks = [t for t in seg.replace('"', " ").replace("'", " ").split() if t not in ("&",)]
        while toks and (_ENVSET.match(toks[0]) or toks[0].startswith("$env:")):
            toks.pop(0)
        if not toks:
            continue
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
        if head in _KEYWORDS or head in _TRIVIAL or not _CMDNAME.match(head):
            continue
        sub = None
        if head in _SUBCOMMAND_TOOLS or re.search(r"\.(py|ps1|js|sh)$", head):
            for t in rest:
                if t.startswith(("-", "$")) or any(ch in t for ch in "/\\:>&=") or not _CMDNAME.match(t.lower()):
                    continue
                sub = t.lower()
                break
        out.append((head, sub))
    return out


SESSION_ENDED = "[Tool call interrupted: the session ended before"
"""The text the harness writes, on its return, as the result of a call its session ended under. It is no output."""


def _ingest_line(line: str, st: dict, since_utc: dt.datetime) -> None:
    """One log line into `st`."""
    if '"tool_use"' not in line and '"tool_result"' not in line:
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
        if btype == "tool_result":                          # chars READ land here, one message after the Read
            tid = b.get("tool_use_id")
            # A command's OUTPUT — the tokens it poured back into the agent (JJ, 2026-09-28: "tokens in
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
                # WHERE it landed, so the repo box it changed can show it (JJ 09-22; vela 2026-11-13).
                # Resolved to a repo at read time.
                if cdir:
                    rec = st.setdefault("commit_dirs", {}).setdefault(str(cdir), {"n": 0, "t": 0.0})
                    rec["n"] += 1
                    if ts is not None:
                        rec["t"] = max(rec["t"], ts.timestamp())
            # Each command/subcommand it ran, for the fleet's command boxes (JJ, 2026-09-28), with the
            # tokens IN (the invocation's text) now and the tokens OUT (its result) when that lands.
            pairs = normalize_command(cmd)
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


# ---- searches and commits in a shell line (JJ 09-22; mizar's cases 2026-11-13) ------------------------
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
        # GIT BASH'S DRIVE SPELLING (`/d/dev/x`) is the same place as D:/dev/x. A commit's directory can arrive
        # raw as the line wrote it, and that spelling found no repo, so those commits drew no tick. An unresolved `$var` stays unresolved: it names no place.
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
                     from_window: bool = False) -> dict:
    """Incrementally tail a Claude Code JSONL transcript into cumulative file activity.

    First call seeds from the last _TAIL_BYTES (recent window, cheap); later calls read only bytes
    appended since the saved offset. Accumulates across calls, so a live dashboard shows activity
    growing as agents work. `store` (a fresh dict) reads apart from the board's own state; `from_window`
    seeds from the first record inside the window rather than the 6 MB tail, and says in `tail_cap_bytes`
    how much of the window the tail would have missed."""
    try:
        size = os.path.getsize(log_path) if log_path else None   # one stat, not exists + getsize
    except OSError:
        size = None
    if size is None:
        return {"error": "log not found", "log_path": log_path}
    if store is not None:                                  # private: no other thread holds this state
        return _read_claude_log_locked(log_path, since_utc, size, store, from_window)
    with _LOG_LOCK:
        return _read_claude_log_locked(log_path, since_utc, size)


_WINDOW_BACKOFF = 1_000_000
"""Bytes read before the bisected window start: records are not strictly in time order, and anything before the
window is dropped by `_ingest_line` anyway."""


def _window_offset(log_path: str, since_utc: dt.datetime, size: int) -> int:
    """A line start at or before the log's first record inside the window, by bisecting on the times of line starts
    (about 20 probes, however big the log). Only for `from_window`: the board still reads its 6 MB tail."""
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
                            from_window: bool = False) -> dict:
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
                _ingest_line(line, st, since_utc)
    st["size"] = size
    # THE TAIL CAP: a log longer than _TAIL_BYTES was read from mid-file, and
    # when the oldest record that read reached is inside the window, the window's start was never read.
    first = st.get("first_ts")
    capped = bool(st.get("start")) and (first is None or first > since_utc)
    return {
        "capped": capped,
        "tail_cap_bytes": st.get("tail_cap_bytes", 0),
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
                         from_window: bool = False) -> dict:
    """The lane's activity = its session log PLUS its subagents' transcripts (JJ, 2026-09-29: "But what
    about the activities of those agents? like the files they touch, the commands they execute …
    without asking the sub agents to register with the fleet, of course").

    Claude Code writes each subagent's transcript to `<session>/subagents/agent-*.jsonl`, beside the
    parent's log, so no registration is needed: whatever a lane's subagents read, edit and run is
    credited to that lane. Only transcripts touched inside the window are read."""
    act = _read_claude_log(log_path, since_utc, store, from_window)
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
        sub_act = _read_claude_log(str(sub), since_utc, store, from_window)
        if not sub_act.get("error"):
            own[os.path.basename(sub)[len("agent-"):-len(".jsonl")]] = sub_act
            merged = _merge_activity(act, sub_act)
            merged["capped"] = bool(act.get("capped") or sub_act.get("capped"))
            merged["tail_cap_bytes"] = (act.get("tail_cap_bytes") or 0) + (sub_act.get("tail_cap_bytes") or 0)
            act = merged
    if store is not None:
        act["subs"] = own   # a private read's: each sub-agent's own transcript, by its id (`agent-<id>.jsonl`)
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
            root = cur
            break
        cur = os.path.dirname(cur)
    _GITROOT_CACHE[d] = root
    return root


_REPONAME_CACHE: dict[str, str] = {}


def _repo_name(root: str) -> str:
    """The repository a checkout belongs to, by name: a WORKTREE is its main repository (JJ, 2026-11-05 14:41: *"I
    think work trees should be shown in the same repo floor"*). Its `.git` is a file, `gitdir: <repo>/.git/worktrees/
    <name>`, whatever its own folder is called. This used to take the checkout folder's basename, so worktrees
    showed as more repos (JJ, 2026-11-17 17:32). A submodule's `gitdir` points into `.git/modules`, and it stays its own."""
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


def _repo_dirty(root: str, ttl: float = 8.0) -> set:
    now = time.time()
    hit = _DIRTY_CACHE.get(root)
    if hit and now - hit[0] < ttl:
        return hit[1]
    dirty = set()
    try:
        out = subprocess.run(["git", "-C", root, "status", "--porcelain", "-z"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=10).stdout
        for entry in out.split("\0"):
            if len(entry) > 3:
                rel = entry[3:]
                dirty.add(os.path.normcase(os.path.normpath(os.path.join(root, rel))))
    except Exception:
        pass
    _DIRTY_CACHE[root] = (now, dirty)
    return dirty


def _annotate_git(files: dict) -> dict:
    """Return a copy of the per-file dict with repo/in_repo/dirty added (cache untouched).

    `repo` is the repository by name, a worktree folded into its main one (`_repo_name`); `rel` is the file's path
    inside its own checkout, so the page places a worktree's file where the same file sits in the repository's tree.
    `dirty` is still read from the checkout the file is in: a worktree has its own working tree."""
    ann = {}
    for p, cnt in files.items():
        root = _git_root(p)
        in_repo = root is not None
        repo = _repo_name(root) if root else None
        dirty = (os.path.normcase(os.path.normpath(p)) in _repo_dirty(root)) if root else False
        extra = {"rel": os.path.relpath(p, root).replace("\\", "/")} if root else {}
        ann[p] = {**cnt, "repo": repo, "in_repo": in_repo, "dirty": dirty, **extra}
    return ann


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
        if not reg_dir.exists():
            continue
        for f in sorted(reg_dir.glob("*.json")):
            try:
                recs.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception:
                pass
    return recs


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
    newest: dict[str, dict] = {}
    for reg in (_load_registry() if registry is None else registry):
        lane = reg.get("lane")
        if lane in lanes and str(reg.get("registered_at") or "") >= str((newest.get(lane) or {}).get("registered_at") or ""):
            newest[lane] = reg
    out: dict[str, float] = {}
    for lane, reg in newest.items():
        t = last_progress(reg.get("log_path"))
        if t is not None:
            out[lane] = t
    return out


# ---- herdr's panes (spec 058) ------------------------------------------------------
# Only WHERE a worker's pane is, so a lead alert can name it and the stall check can read its screen.
# Whether an agent is working or idle is not read here: that is the agent-state file's
# (`agent_state.py`). Read-only: `pane list` and `pane read` change nothing.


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


HERDR_CALLS: dict[str, Any] = {"since": time.time(), "counts": {}}
"""Every herdr process this server started, by subcommand ('pane read', 'pane list'), since it started: each one is a
new process Defender scans, so `status` shows the count (mizar, 2026-11-15: ~51 pane reads in 70 s)."""


def _herdr_run(args: list[str]) -> str | None:
    exe = shutil.which("herdr")
    if not exe:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    sub = " ".join(str(a) for a in args[:2])
    HERDR_CALLS["counts"][sub] = HERDR_CALLS["counts"].get(sub, 0) + 1
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=config.HERDR_STATUS_TIMEOUT_S, creationflags=flags)
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None


_PANES_SEEN: dict[str, Any] = {"at": 0.0, "panes": {}, "tried_at": 0.0, "ok": None}
"""The last answer herdr gave to `pane list` (`at`, `panes`) and the last TRY (`tried_at`, `ok`), a failure included:
every call records it, so the liaison alert loop and the server's pane refresh keep it current for free."""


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
    _PANES_SEEN.update(at=time.time(), panes=dict(got), ok=True)
    return got


def cached_agent_panes() -> tuple[dict[str, str], float | None]:
    """The agent panes herdr last reported LIVE ({label: pane_id}) and how many seconds ago (None: never). NEVER
    starts herdr: a turn reads this and routes at once (mizar on f4b88ef: a slow herdr added up to 2 s to every turn).
    The server refreshes it on its own clock (server._pane_refresh_loop). A registration file is not a live pane:
    nothing prunes the registry (396 files on 11-15), so 'registered' read 29 agents as up (mizar, on 3ed7420)."""
    at = float(_PANES_SEEN.get("at") or 0)
    return dict(_PANES_SEEN.get("panes") or {}), (round(time.time() - at, 1) if at else None)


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
            files = activity.get("files")
            if isinstance(files, dict):
                activity["files"] = _annotate_git(files)
            if "error" not in activity:
                # the commits this lane made, per repo box they landed in (JJ 09-22; vela 2026-11-13)
                activity["repo_commits"] = commits_by_repo(activity.get("commit_dirs"))
            seen[key] = activity
        lanes.append({
            "lane": reg.get("lane"),
            "pane": reg.get("pane"),
            "harness": reg.get("harness"),
            "registered": True,
            "activity": activity,
        })
    lanes.sort(key=lambda r: (r.get("activity", {}).get("counts", {}) or {}).get("edit", 0)
               + (r.get("activity", {}).get("counts", {}) or {}).get("write", 0), reverse=True)
    return {"window_hours": hours, "since_utc": since_utc.isoformat(timespec="seconds"),
            "generated": _now_iso(), "server_epoch": time.time(), "lanes": lanes}


# ---- hidden repos (spec 045) --------------------------------------------------
# JJ, voice, 2026-10-13, before a public demo: the repo canvas shows every repo the agents touched,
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
# JJ, 2026-09-22: "allow me to move the repos in the canvas so that I can position them accordingly ...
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


def board_from_source(hours: int = 24, wait: bool = True) -> dict:
    """The board, read by this module's own session-log parser (`build_board`). `wait` is kept for callers that
    pass it; the parser has nothing to wait on."""
    board = build_board(hours)
    board["source"] = "fleet"
    return board

def cached_board(hours: int = 24, ttl: float = 1.0, wait: bool = True) -> dict:
    """`board_from_source` behind a short TTL, so a ~1s poll and several near-simultaneous readers do not
    each re-run the git + log pass. Incremental tailing makes the uncached call cheap too (measured
    42s full re-read -> ~0.1s tail); this just collapses a burst. The server's push passes `wait=False`."""
    now = time.time()
    if _CACHE["data"] is not None and _CACHE["hours"] == hours and (now - _CACHE["ts"]) < ttl:
        return _CACHE["data"]
    data = board_from_source(hours, wait)
    _CACHE.update(ts=now, hours=hours, data=data)
    return data


def board_markdown(result: dict, top: int = 3) -> str:
    """The board as a compact table — what `command-bridge fleet --markdown` prints."""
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
