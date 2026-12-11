"""Whether a worker's dirty files still hold lines IT wrote: the idle alert's "uncommitted" counts only those.

A shared note a worker edited and committed, then dirtied by other agents, read as that worker's uncommitted work: one
worker that edits shared project notes showed 4 or 5 "uncommitted" with none of its own lines left in git diff, and the
lead kept being told a done worker still had work to save.

How: the lines the worker's own Edit and Write calls added (an Edit's text minus its old text, so the context lines it
repeats are not counted; lines under OWN_MIN_CHARS are left out because they match anyone's) are hashed, and a dirty
file counts only when one of those hashes is among the file's uncommitted additions (git diff HEAD; an untracked file,
all of it). The session log is read only for a worker that is idle with dirty files it edited, and again only when that
set of files changes: once per idle episode in practice. The hashes live in this process's memory and are never
written anywhere. When the log is missing or unreadable, or git can't say, the file keeps no verdict and counts as
dirty, as before. The cache is keyed on the log's size and mtime as well as the dirty set, and dropped when the worker
leaves idle, so work done between two idle episodes is always read.

KNOWN LIMIT, NOT FIXED: only Edit, MultiEdit and Write calls are seen. Lines a worker writes into a file through a shell
(sed, a redirection, a script) carry no hashes. A file changed only that way gets no verdict and counts as dirty, the safe
side; but a file it changed both ways, whose Edit lines are committed and whose shell lines are not, reads as not its own.

SYNCHRONOUS (file and git IO): called from the alert inputs, which run in an executor.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from typing import Any

from . import gitruns

OWN_MIN_CHARS = 8
# (lane) -> (key, {normcased path: set of hashes}); key = (log path, sorted dirty edited paths)
_CACHE: dict[str, tuple[tuple, dict[str, set[str]]]] = {}


def line_hash(line: str) -> str:
    return hashlib.blake2b(line.strip().encode("utf-8", "replace"), digest_size=8).hexdigest()


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def _added(old: str, new: str) -> list[str]:
    before = {ln.strip() for ln in (old or "").splitlines()}
    return [ln for ln in (new or "").splitlines() if ln.strip() not in before]


def tool_lines(name: str, inp: dict) -> list[str]:
    """The lines one file tool call added, by tool."""
    if name == "Write":
        return str(inp.get("content") or "").splitlines()
    if name == "Edit":
        return _added(inp.get("old_string") or "", inp.get("new_string") or "")
    if name == "MultiEdit":
        return [ln for e in (inp.get("edits") or []) if isinstance(e, dict)
                for ln in _added(e.get("old_string") or "", e.get("new_string") or "")]
    return []


_LOG_HASHES: dict[str, tuple[frozenset[str], int, dict[str, set[str]]]] = {}
"""Per session log: the paths asked, how far it was read (the end of its last whole line), and the hashes found. Asked
about the same paths again, only what was appended since is read: a session log only grows. Keyed on the whole file,
the cache missed every time a lane's log moved, and an idle lane's log still moves (a watch returning, a brief), so the
live alert tick re-read and re-hashed whole logs: 0.26 of its 0.27 s of CPU a call (procyon, his registry, 15 s apart).
A log shorter than what was read (rewritten) or other paths asked: read from the start."""


def hashes_from_log(log_path: str | None, paths: set[str]) -> dict[str, set[str]] | None:
    """Hashes of the lines this session's Edit and Write calls added to `paths` (normcased); None when the log can't
    be read. Only tool calls on those paths are looked at, and only the part of the log not read before for the same
    paths (the answer is a copy, so a caller can't change what is kept)."""
    if not log_path or not os.path.isfile(log_path):
        return None
    try:
        size = os.stat(log_path).st_size
    except OSError:
        return None
    want = frozenset(paths)
    hit = _LOG_HASHES.get(log_path)
    start, base = (hit[1], hit[2]) if hit is not None and hit[0] == want and hit[1] <= size else (0, {})
    if hit is not None and start == size and hit[0] == want:
        return {p: set(h) for p, h in base.items()}
    got = _read_hashes(log_path, paths, start)
    if got is None:
        return None
    new, end = got
    out = {p: set(base.get(p, ())) | new[p] for p in paths}
    _LOG_HASHES[log_path] = (want, end, {p: set(h) for p, h in out.items()})
    return out


def _read_hashes(log_path: str, paths: set[str], start: int = 0) -> tuple[dict[str, set[str]], int] | None:
    """(hashes found from byte `start` on, the byte after the last whole line read). A line still being written (no
    newline yet) is left for the next read."""
    out: dict[str, set[str]] = {p: set() for p in paths}
    try:
        with open(log_path, "rb") as fh:
            fh.seek(start)
            chunk = fh.read()
    except OSError:
        return None
    whole = chunk.rfind(b"\n") + 1                    # 0 when no line is finished yet
    for line in chunk[:whole].splitlines():
        if b'"tool_use"' not in line:
            continue
        try:
            content = (json.loads(line.decode("utf-8", errors="replace")).get("message") or {}).get("content")
        except ValueError:
            continue
        if not isinstance(content, list):
            continue
        for b in content:
            if not (isinstance(b, dict) and b.get("type") == "tool_use"
                    and b.get("name") in ("Edit", "MultiEdit", "Write")):
                continue
            inp = b.get("input") or {}
            p = inp.get("file_path")
            if not isinstance(p, str) or _norm(p) not in out:
                continue
            out[_norm(p)].update(line_hash(ln) for ln in tool_lines(b["name"], inp)
                                 if len(ln.strip()) >= OWN_MIN_CHARS)
    return out, start + whole


# (normcased path) -> (time, key, hashes): git runs again only when the file or its repo's index/HEAD changed, as the
# fleet's dirty verdicts (fleet.git_state_key), or the same backstop passed.
_ADDED: dict[str, tuple[float, tuple, set[str] | None]] = {}


def _added_key(path: str) -> tuple | None:
    from . import fleet
    root = fleet._git_root(path)
    state = fleet.git_state_key(root) if root else None
    return None if state is None else (state, fleet._stamp(path))


def added_hashes(path: str) -> set[str] | None:
    """Hashes of the lines `path` adds against HEAD (untracked: all of it); None when git can't say. Cached under the
    file's stamp and its repo's git state, so an idle worker's files cost no git while nothing changes."""
    import time

    from . import fleet
    key, now = _added_key(path), time.time()
    hit = _ADDED.get(_norm(path))
    if key is not None and hit and hit[1] == key and now - hit[0] < fleet.GIT_STATE_BACKSTOP_S:
        return hit[2]
    got = _added_now(path)
    after = _added_key(path)
    if after is not None and key is not None and after[1] == key[1]:
        _ADDED[_norm(path)] = (now, after, got)
    else:
        _ADDED.pop(_norm(path), None)
    return got


def _added_now(path: str) -> set[str] | None:
    d = os.path.dirname(path) or "."
    try:
        tracked = gitruns.run(["git", "-C", d, "ls-files", "--error-unmatch", "--", path],
                              capture_output=True, timeout=10).returncode == 0
        if tracked:
            r = gitruns.run(["git", "-C", d, "diff", "HEAD", "--no-color", "--no-ext-diff", "-U0", "--", path],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            if r.returncode != 0:
                return None
            lines = [ln[1:] for ln in r.stdout.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        else:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    return {line_hash(ln) for ln in lines if len(ln.strip()) >= OWN_MIN_CHARS}


def mark(lane: str, activity: Any, log_path: str | None) -> Any:
    """`activity` with `own_dirty` on each dirty file the worker edited or wrote, where it can be known; the input
    unchanged when there is nothing to judge or the log can't be read. Never mutates `activity`."""
    files = activity.get("files") if isinstance(activity, dict) else None
    if not isinstance(files, dict):
        return activity
    dirty = sorted(p for p, f in files.items() if isinstance(f, dict) and f.get("in_repo") and f.get("dirty")
                   and (f.get("edit") or f.get("write")))
    if not dirty:
        return activity
    # THE LOG'S SIZE AND MTIME ARE IN THE KEY: a worker that idles, goes back to work on the same dirty note and idles
    # again has the same dirty set, and a key without them returned the old hashes, reading 0 while it held new work.
    try:
        st = os.stat(log_path) if log_path else None
    except OSError:
        st = None
    key = (log_path, st.st_size if st else None, st.st_mtime_ns if st else None, tuple(_norm(p) for p in dirty))
    hit = _CACHE.get(lane)
    if hit and hit[0] == key:
        own = hit[1]
    else:
        # an unreadable log gives no hashes, so no file gets a verdict and each counts as dirty; a log that becomes
        # readable later changes the key (its size and mtime) and is read then
        own = hashes_from_log(log_path, {_norm(p) for p in dirty}) or {}
        _CACHE[lane] = (key, own)
    marked = dict(files)
    for p in dirty:
        mine = own.get(_norm(p))
        if not mine:
            continue                                  # nothing long enough to know: counts as dirty, as before
        added = added_hashes(p)
        if added is not None:
            marked[p] = {**files[p], "own_dirty": not added.isdisjoint(mine)}
    return {**activity, "files": marked}


def drop(lane: str) -> None:
    """A worker that left idle: its next idle episode reads its log afresh."""
    _CACHE.pop(lane, None)


def forget(lanes: set[str]) -> None:
    """Drop the cached hashes of lanes no longer checked."""
    for lane in list(_CACHE):
        if lane not in lanes:
            _CACHE.pop(lane, None)
