"""How full each agent's context window is, for its card (JJ, by voice from the car: "I need to
see in each agent's context window").

USED is objective and read from the lane's own session log: the last MAIN-CHAIN assistant message's usage
(input + cache read + cache creation) — what the model was handed on its latest turn, so a compaction lowers
it by itself and a sub-agent's turns (`isSidechain`) never count. The LIMIT is not in the log: a 1M session's
model id reads exactly like a 200k one, so it is read from the Claude Code status bar (`490k/1000k`) through
herdr. No status bar, no limit, and then the card shows tokens only — a guessed percent is a lie the card
would tell him (vela, 2026-11-13 12:11).

DUMB like the rest of the tool: a tail read, a regex and two thresholds he can move
(COMMAND_BRIDGE_CONTEXT_WARN_PCT / _FULL_PCT).
"""
from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterable
from typing import Any

from . import config

TAIL_BYTES = 1_000_000
"""How much of a log's end is read. One assistant line plus its tool results is well under this; reading
the whole log (5 MB and growing) on every activity push is what the tail avoids."""

LIMIT_TTL_S = 60.0
"""A pane whose status bar gave no limit yet (the footer hidden while a tool runs) is read again after this."""
LIMIT_NET_S = 1800.0
"""A limit changes only when the model does, and the model is in the lane's log: a pane's status bar is read once per
(pane, model), again at once when the log's model changes, and otherwise only after this net. Read once a minute, the
footer cost a herdr process a minute for every registered lane, 31 on his registry (procyon, from status herdr_calls)."""

_BAR = re.compile(r"(\d+(?:\.\d+)?)([kM])\s*/\s*(\d+(?:\.\d+)?)([kM])")

_used_cache: dict[str, tuple[float, int, dict | None]] = {}   # log path -> (mtime, size, reading)
_limit_cache: dict[str, tuple[float, int | None, str | None]] = {}   # pane -> (read at, limit, the log's model then)


def _tokens(n: str, unit: str) -> int:
    return int(round(float(n) * (1_000_000 if unit == "M" else 1_000)))


def used_from_lines(lines: Iterable[str]) -> dict | None:
    """`{used, at}` from the LAST main-chain assistant message carrying `usage`, or None. PURE."""
    last: dict | None = None
    for ln in lines:
        if '"usage"' not in ln or '"assistant"' not in ln:
            continue
        try:
            o = json.loads(ln)
        except (ValueError, TypeError):
            continue
        if not isinstance(o, dict) or o.get("type") != "assistant" or o.get("isSidechain"):
            continue
        msg = o.get("message")
        u = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(u, dict):
            continue
        # A `<synthetic>` line is the harness standing in for an API that never answered (a rate or weekly
        # limit, an API error, "Prompt is too long"): every usage field is 0. Taking it read 0%, green,
        # exactly when the agent was stopped on its limit (mizar, 2026-11-13, on 83361ac). The last REAL
        # reading stays.
        if isinstance(msg, dict) and msg.get("model") == "<synthetic>":
            continue
        used = sum(int(u.get(k) or 0) for k in
                   ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if used <= 0:
            continue
        # the model id too: with no status bar, it is the second source of the limit (see `limit_of`)
        last = {"used": used, "at": o.get("timestamp"), "model": msg.get("model") if isinstance(msg, dict) else None}
    return last


def read_used(log_path: str | None, tail_bytes: int = TAIL_BYTES) -> dict | None:
    """`used_from_lines` over the log's tail; cached on (mtime, size) so an unchanged log is not re-read."""
    if not log_path:
        return None
    try:
        st = os.stat(log_path)
    except OSError:
        return None
    hit = _used_cache.get(log_path)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    try:
        with open(log_path, "rb") as f:
            f.seek(max(0, st.st_size - tail_bytes))
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    lines = raw.splitlines()
    if st.st_size > tail_bytes and lines:
        lines = lines[1:]                     # the first line of a tail read is cut mid-way
    reading = used_from_lines(lines)
    _used_cache[log_path] = (st.st_mtime, st.st_size, reading)
    return reading


_MODEL = re.compile(r"\b(?:Opus|Sonnet|Haiku|Fable)\s+\d")
_PCT_END = re.compile(r"\(\d+%\)\s*$")


def _is_status_bar(line: str) -> bool:
    """A Claude Code footer line: it names the model, draws the ▓░ gauge, or ends in `(NN%)`."""
    return bool(_MODEL.search(line) or "▓" in line or "░" in line or _PCT_END.search(line))


def parse_limit(text: str | None) -> int | None:
    """The window size from the Claude Code status bar (`  v2.1.323  Opus 5.5  medium  ▓▓░░ 490k/1000k`,
    or `... 615k/1.0M (61%)`). Only a STATUS-BAR line counts and the last such line wins; an `NNk/NNNk`
    in the agent's own output is not a limit (mizar, 2026-11-13). PURE."""
    if not text:
        return None
    for line in reversed(text.splitlines()):
        if not _is_status_bar(line):
            continue
        found = _BAR.findall(line)
        if found:
            _u, _uu, n, unit = found[-1]
            return _tokens(n, unit) or None
    return None


def view(used: int, limit: int | None) -> dict[str, Any]:
    """What the card gets: `{used}` alone without a limit; with one, `pct` and `level` (ok/warn/full)."""
    if not limit:
        return {"used": used}
    pct = int(round(100.0 * used / limit))
    level = ("full" if pct >= config.context_full_pct()
             else "warn" if pct >= config.context_warn_pct() else "ok")
    return {"used": used, "limit": limit, "pct": pct, "level": level}


def _limit_for(pane: str | None, read_bar: Callable[[str], str | None], model: str | None = None) -> int | None:
    """The pane's window size, read once per (pane, `model`, the model its log names now): again at once when the
    model changes, after LIMIT_NET_S otherwise, and after LIMIT_TTL_S while no bar has given one. The footer is not
    always on screen (while a tool runs it can read "Showing detailed transcript"), so a read that finds no bar KEEPS
    the last limit seen for the same model rather than dropping the card to tokens only; another model's limit is
    never kept."""
    if not pane:
        return None
    now = time.monotonic()
    hit = _limit_cache.get(pane)
    same = hit is not None and hit[2] == model
    if hit is not None and same and now - hit[0] < (LIMIT_NET_S if hit[1] is not None else LIMIT_TTL_S):
        return hit[1]
    try:
        limit = parse_limit(read_bar(pane))
    except Exception:
        limit = None
    if limit is None and hit is not None and same:
        limit = hit[1]
    _limit_cache[pane] = (now, limit, model)
    return limit


# ---- view (2): the documents in the window ---------------------------------------------------------
# JJ: "which guides or which documents from [my notes] in other repos are currently or have
# been read since the last compaction ... And in which agent's context window?" A main-chain Read of a .md
# document, an @-file attachment, an Edit or a Write of one. A `compact_boundary` names the log's rows it kept
# (`preservedMessages`), and a document stays while a row carrying its text is kept. A Read with offset/limit is `partial`: a partial read reads as complete to the agent
# (vela, 2026-11-13 12:19), so it is worth seeing. Sub-agent reads (isSidechain) are not its context.

DOC_SUFFIXES = (".md",)
DOCS_PER_LANE_MAX = 40
"""The activity push carries at most this many per lane, newest first; the CLI gives them all."""

_docs_cache: dict[str, tuple[int, dict]] = {}   # log path -> (bytes read, reader state: docs + pending)


def _doc_key(path: str) -> str:
    return path.replace("\\", "/").lower()


def _note(docs: dict, path: str, ts: Any, partial: bool, via: str, by: Any = None) -> dict | None:
    """Record that `path` entered the window, in the log row `by`. `partial` here is only the call's own guess
    (offset/limit); the read's RESULT, when logged, says which lines really arrived and overrides it (`_cover`)."""
    if not path or not path.lower().endswith(DOC_SUFFIXES):
        return None
    key = _doc_key(path)
    d = docs.setdefault(key, {"path": path.replace("\\", "/"), "name": path.replace("\\", "/").rsplit("/", 1)[-1],
                              "_rows": []})
    row = {"by": by, "at": ts, "via": via, "whole": not partial, "lines": None, "total": None}
    d["_rows"].append(row)
    return row


def _cover(docs: dict, path: str, ts: Any, start: int, num: int, total: int, by: Any = None) -> None:
    """A Read's result: lines start..start+num-1 of `total` arrived (the harness can cap a read with no
    offset or limit — 2026-11-13, lines 1-214 of 744 — so only the result knows)."""
    row = _note(docs, path, ts, True, "read", by)
    if row is None or num <= 0 or total <= 0:
        return
    row["lines"], row["total"] = (max(1, start), start + num - 1), total


def _keep_only(docs: dict, kept: Any) -> None:
    """A compaction: only the rows it kept are still in the window. A log that doesn't name them kept nothing."""
    rows = set(kept) if isinstance(kept, list) else set()
    for key in list(docs):
        docs[key]["_rows"] = [r for r in docs[key]["_rows"] if r["by"] in rows]
        if not docs[key]["_rows"]:
            del docs[key]


def _is_partial(d: dict) -> bool:
    if any(r["whole"] for r in d["_rows"]):      # written whole, or shown whole by the shell: a read of a few lines takes nothing away
        return False
    counted = [r for r in d["_rows"] if r["lines"]]
    if not counted:
        return True
    reached = 0
    for a, b in sorted(r["lines"] for r in counted):
        if a > reached + 1:
            return True
        reached = max(reached, b)
    return reached < counted[-1]["total"]


def _public(d: dict) -> dict:
    return {"path": d["path"], "name": d["name"], "partial": _is_partial(d),
            "at": next((r["at"] for r in reversed(d["_rows"]) if r["at"]), None), "via": d["_rows"][-1]["via"]}


# A .md read through the shell (a guide read in `sed -n` fragments is exactly the partial read that looks
# whole — mizar, 2026-11-13). Whole-file readers vs slicers, by program name.
_SHELL_WHOLE = frozenset({"cat", "type", "get-content", "gc", "less", "more"})
_SHELL_SLICE = frozenset({"sed", "head", "tail", "awk"})
_PIPE_CUTS = frozenset({"head", "tail", "sed", "cut", "awk", "grep", "findstr", "select-string",
                        "select-object"})
"""A later pipeline stage that shows the agent only part of what the reader read (mizar, 2026-11-13):
`cat x.md | head -50` put 50 lines in the window, not x."""


def _tokens_of(stage: str) -> list[str]:
    import shlex
    try:
        return shlex.split(stage, posix=False)
    except ValueError:
        return stage.split()


def _prog(tok: str) -> str:
    p = tok.strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return p[:-4] if p.endswith(".exe") else p


def _is_counter(toks: list[str]) -> bool:
    """A stage that prints counts, not the text it was fed: `wc`, `grep -c`, `uniq -c`, `Measure-Object`.
    `cat G.md | wc -l` put no line of G in the window (mizar, 2026-11-13)."""
    if not toks:
        return False
    prog, flags = _prog(toks[0]), [t.lower() for t in toks[1:] if t.startswith("-")]
    if prog in ("wc", "measure-object"):
        return True
    if prog in ("grep", "findstr", "uniq"):
        return any(f == "--count" or (not f.startswith("--") and "c" in f[1:]) for f in flags)
    return False


def _shell_doc_reads(cmd: str) -> list[tuple[str, bool]]:
    """`[(path, partial)]` for each .md the command reads with cat/type (whole) or sed/head/tail/awk (a slice).
    The reader is a pipeline's first program; a later stage that cuts its output (`| head`, `| grep`) makes
    the read partial. `sed -i` edits in place and reads nothing into the window. PURE."""
    out: list[tuple[str, bool]] = []
    for seg in re.split(r"&&|\|\||;", cmd or ""):
        stages = [s.strip() for s in seg.split("|")]
        toks = _tokens_of(stages[0]) if stages and stages[0] else []
        if not toks:
            continue
        prog = _prog(toks[0])
        if prog not in _SHELL_WHOLE and prog not in _SHELL_SLICE:
            continue
        if prog == "sed" and any(t.startswith("-i") or t.startswith("--in-place") for t in toks[1:]):
            continue
        later = [_tokens_of(s) for s in stages[1:]]
        if any(_is_counter(t) for t in later):
            continue                         # only counts reached the agent, none of the text
        cut_later = any(t and _prog(t[0]) in _PIPE_CUTS for t in later)
        for t in toks[1:]:
            t = t.strip("'\"")
            if t.lower().endswith(DOC_SUFFIXES):
                out.append((t, prog in _SHELL_SLICE or cut_later))
    return out


def _new_state() -> dict:
    """The reader's state: `docs` in the window, and `pending` calls awaiting their result
    (`{tool_use_id: {kind, ...}}`), because only a SUCCESSFUL result puts a document in the window."""
    return {"docs": {}, "pending": {}}


def _ingest_doc_line(ln: str, st: dict) -> None:
    docs, pending = st["docs"], st["pending"]
    if ('"compact_boundary"' not in ln and '"Read"' not in ln and '"attachment"' not in ln
            and '"Bash"' not in ln and '"Edit"' not in ln and '"Write"' not in ln and not (pending and '"tool_result"' in ln)):
        return
    try:
        o = json.loads(ln)
    except (ValueError, TypeError):
        return
    if not isinstance(o, dict):
        return
    if o.get("type") == "system" and o.get("subtype") == "compact_boundary":
        meta = o.get("compactMetadata")
        kept = meta.get("preservedMessages") if isinstance(meta, dict) else None
        _keep_only(docs, kept.get("uuids") if isinstance(kept, dict) else None)
        pending.clear()
        return
    if o.get("isSidechain"):
        return
    ts, by = o.get("timestamp"), o.get("uuid")
    msg = o.get("message")
    blocks = (msg.get("content") if isinstance(msg, dict) else None) or []
    if not isinstance(blocks, list):
        blocks = []
    if o.get("type") == "user":
        # A RESULT DECIDES (mizar FAIL on bacf4f8, 2026-11-13): "File content exceeds maximum allowed tokens"
        # was counted as read whole, a big guide never received. An error result adds nothing.
        tur = o.get("toolUseResult")
        for b in blocks:
            if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                continue
            p = pending.pop(b.get("tool_use_id"), None)
            if p is None:
                continue
            if b.get("is_error") or (isinstance(tur, str) and tur.lower().startswith("error")):
                continue
            f = tur.get("file") if isinstance(tur, dict) else None
            if p["kind"] == "read":
                if isinstance(f, dict) and f.get("filePath"):
                    try:
                        _cover(docs, str(f["filePath"]), ts, int(f.get("startLine") or 1),
                               int(f.get("numLines") or 0), int(f.get("totalLines") or 0), by)
                    except (TypeError, ValueError):
                        pass
                else:                                    # no line metadata logged: the call's own guess
                    _note(docs, p["path"], ts, p["partial"], "read", by)
            elif p["kind"] == "edit":                    # its text is in the CALL, so that row carries it
                _note(docs, p["path"], ts, p["partial"], "edit", p["by"])
            else:
                flags = tur if isinstance(tur, dict) else {}
                if flags.get("backgroundTaskId"):
                    continue                     # its output went to a task file, not into the window
                # The harness cut the output down (`persistedOutputPath`: the agent saw a preview), or the
                # command was stopped mid-way: the agent did not get the whole file (mizar, 2026-11-13).
                cut = bool(flags.get("persistedOutputPath") or flags.get("interrupted"))
                for path, partial in p["docs"]:
                    _note(docs, path, ts, partial or cut, "shell", by)
        return
    if o.get("type") == "attachment":
        a = o.get("attachment")
        if isinstance(a, dict) and a.get("type") in ("file", "edited_text_file"):     # (compact_file_reference: a name)
            _note(docs, str(a.get("filename") or ""), ts, a["type"] != "file", "attachment", by)
        return
    if o.get("type") != "assistant":
        return
    for b in blocks:
        if not (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")):
            continue
        raw = b.get("input")
        inp: dict = raw if isinstance(raw, dict) else {}
        if b.get("name") == "Read":
            path = str(inp.get("file_path") or "")
            if path.lower().endswith(DOC_SUFFIXES):
                pending[b["id"]] = {"kind": "read", "path": path,
                                    "partial": inp.get("offset") is not None or inp.get("limit") is not None}
        elif b.get("name") in ("Edit", "Write"):
            path = str(inp.get("file_path") or "")
            if path.lower().endswith(DOC_SUFFIXES):
                pending[b["id"]] = {"kind": "edit", "path": path, "by": by, "partial": b["name"] == "Edit"}
        elif b.get("name") == "Bash":
            found = _shell_doc_reads(str(inp.get("command") or ""))
            if found:
                pending[b["id"]] = {"kind": "shell", "docs": found}


def _newest_first(docs: dict) -> list[dict]:
    return sorted((_public(d) for d in docs.values()), key=lambda d: str(d.get("at") or ""), reverse=True)


def docs_from_lines(lines: Iterable[str]) -> list[dict]:
    """The documents in the window, newest first: `[{path, name, partial, at, via}]`. PURE."""
    st = _new_state()
    for chunk in lines:
        for ln in str(chunk).splitlines():
            _ingest_doc_line(ln, st)
    return _newest_first(st["docs"])


def read_docs(log_path: str | None) -> list[dict]:
    """`docs_from_lines` over the whole log, read INCREMENTALLY: only the bytes appended since the last call
    (a log runs to megabytes; the window since the last compaction can reach back past any fixed tail)."""
    if not log_path:
        return []
    try:
        size = os.path.getsize(log_path)
    except OSError:
        return []
    start, st = _docs_cache.get(log_path, (0, _new_state()))
    if size < start:                         # rewritten or truncated: start over
        start, st = 0, _new_state()
    if size > start:
        try:
            with open(log_path, "rb") as f:
                f.seek(start)
                chunk = f.read(size - start)
        except OSError:
            return _newest_first(st["docs"])
        cut = chunk.rfind(b"\n")             # a line still being written waits for the next call
        if cut < 0:
            return _newest_first(st["docs"])
        for ln in chunk[:cut].decode("utf-8", "replace").splitlines():
            _ingest_doc_line(ln, st)
        start += cut + 1
        _docs_cache[log_path] = (start, st)
    return _newest_first(st["docs"])


def _freshest(registry: list[dict]) -> dict[str, dict]:
    """{lane: its freshest claude-code registry entry} — a relaunched lane leaves old panes' entries behind."""
    best: dict[str, tuple[float, dict]] = {}
    for reg in registry or []:
        lane, path = reg.get("lane"), reg.get("log_path")
        if not lane or reg.get("harness") != "claude-code" or not path:
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if lane not in best or mtime > best[lane][0]:
            best[lane] = (mtime, reg)
    return {lane: reg for lane, (_m, reg) in best.items()}


HARNESS_DOCS = ("CLAUDE.md", "AGENTS.md")
"""Instruction files the harness loads from a lane's working folder, and every folder above it, into its system prompt. They never show
in the session log, yet they are always in the window, compaction or not (mizar, 2026-11-13)."""


HARNESS_DOCS_TTL_S = 30.0
"""How long which instruction files a working folder has is trusted. The board is built every couple of seconds and
asked the disk for each lane's CLAUDE.md and AGENTS.md every time; a folder gains or loses one rarely."""
_HARNESS_SEEN: dict[str, tuple[float, tuple[str, ...]]] = {}   # cwd -> (looked at, the names there)


def _harness_docs(cwd: str | None, have: set[str]) -> list[dict]:
    if not cwd:
        return []
    now = time.monotonic()
    hit = _HARNESS_SEEN.get(cwd)
    if hit is None or now - hit[0] >= HARNESS_DOCS_TTL_S:
        folders, up = [cwd], os.path.dirname(cwd)
        while up != folders[-1]:
            folders, up = [*folders, up], os.path.dirname(up)
        hit = (now, tuple(p for d in folders for p in (os.path.join(d, n) for n in HARNESS_DOCS) if os.path.isfile(p)))
        _HARNESS_SEEN[cwd] = hit
    out = []
    for path in hit[1]:
        if _doc_key(path) not in have:
            out.append({"path": path.replace("\\", "/"), "name": os.path.basename(path), "partial": False, "at": None,
                        "via": "harness"})
    return out


def docs_for_lanes(registry: list[dict], fresh: dict[str, dict] | None = None) -> dict[str, list[dict]]:
    """`{lane: [doc, ...]}` for every Claude Code lane: what it read, newest first, then the instruction
    files the harness loaded from its working folder (`via: harness`). `fresh`: `_freshest(registry)` when the
    caller already has it (one board build picks each lane's log once)."""
    out: dict[str, list[dict]] = {}
    for lane, reg in (_freshest(registry) if fresh is None else fresh).items():
        docs = read_docs(reg.get("log_path"))
        out[lane] = docs + _harness_docs(reg.get("cwd"), {_doc_key(d["path"]) for d in docs})
    return out


def docs_by_document(per_lane: dict[str, list[dict]]) -> list[dict]:
    """The cross view: `[{path, name, lanes: [{lane, partial, at}]}]`, the documents in the most windows first,
    each document's lanes newest read first. PURE."""
    by: dict[str, dict] = {}
    for lane, docs in per_lane.items():
        for d in docs:
            row = by.setdefault(_doc_key(d["path"]), {"path": d["path"], "name": d["name"], "lanes": []})
            row["lanes"].append({"lane": lane, "partial": d["partial"], "at": d["at"]})
    for row in by.values():
        row["lanes"].sort(key=lambda x: str(x.get("at") or ""), reverse=True)
    return sorted(by.values(), key=lambda r: (-len(r["lanes"]), r["name"].lower()))


def for_lanes(registry: list[dict], read_bar: Callable[[str], str | None],
              live_panes: set[str] | None = None, fresh: dict[str, dict] | None = None) -> dict[str, dict]:
    """`{lane: view}` for every Claude Code lane in the fleet registry, from its FRESHEST log (a relaunched
    lane leaves its old panes' entries behind). `read_bar(pane)` returns the pane's last lines.

    `live_panes` is the pane ids herdr lists now, or None when that list isn't known (never read, or too old to
    trust). When it is known, a pane NOT in it is never read: it shows no footer, so the read found no bar and was
    tried again every LIMIT_TTL_S, one herdr process a minute for each dead pane (the registry is never pruned, so
    most registered lanes can point at panes herdr no longer lists). Its card takes the limit
    from the model map instead, as a footer that never shows does. `fresh`: as `docs_for_lanes`."""
    out: dict[str, dict] = {}
    for lane, reg in (_freshest(registry) if fresh is None else fresh).items():
        reading = read_used(reg.get("log_path"))
        if reading is None:
            continue
        # THE FOOTER FIRST, then the model id through his map (COMMAND_BRIDGE_CONTEXT_WINDOWS), else tokens
        # only (mizar's slot, 2026-11-13: in the verbose transcript view no pane shows a footer at all).
        model = reading.get("model")
        pane = reg.get("pane")
        if live_panes is not None and pane not in live_panes:
            pane = None
        limit = (_limit_for(pane, read_bar, str(model) if model else None)
                 or config.context_windows().get(str(model)))
        out[lane] = view(reading["used"], limit)
    return out
