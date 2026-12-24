"""THE SECOND PASS, IN SHADOW: a second recognizer reads each of his turns again, beside parakeet, and only a log line
comes of it.

Parakeet's live preview and its final stay exactly as they are, and so does the turn his agents get. After a turn of
his is logged and handed on, its kept audio goes to a worker process, and one row per turn records every reading (the
preview, parakeet's final, the second pass), the text the turn carries today, the text it WOULD carry with the second
pass beside it, which guard held, and whether the reading came inside SECOND_PASS_CAP_S of the turn's close.

WHY A PROCESS OF ITS OWN. The model needs torch, which this server's environment does not have and should not grow; and
a decode of several seconds in this process would share the interpreter with his audio. The worker runs below normal
priority in the environment COMMAND_BRIDGE_SECOND_PASS_PYTHON names, loads the model once, and ends the moment its
input closes, whatever it is doing, so it cannot outlive the server, even one that was killed.

THE GUARDS, which hold in `reading`, so the shadow measures what a live form would do:
- a second pass that heard nothing never blanks a turn;
- no word parakeet heard is ever lost: the turn's own words must all survive, and parakeet's bracket stays beside the
  new one.

THE LOG HOLDS HIS WORDS, so its rows, the judge sheet's made from them, and the v3 replay's and the Cohere shadow's
beside it expire at TURN_AUDIO_DAYS on the pruning that expires his kept audio (`prune`).

A failure turns the shadow off and says so in status; it never touches a turn.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import brackets, config

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "second_pass_worker.py")
LOG, SHEET = ".second-pass.jsonl", ".second-pass-sheet.jsonl"
"""A session's shadow log, and the sheet of its turns to judge: `<session>` then one of these, in the sessions folder."""

REPLAY = "parakeet-v3-shadow.jsonl"
"""scripts/asr_ab.py versus: his kept turns heard by another build of parakeet, beside the logs. What each build heard is
saved as it goes in `<session>.asr-ab/versus.*.jsonl`; that folder's other files are not this module's."""

COHERE = "cohere-shadow"
"""scripts/cohere_shadow.py: his turns heard by Cohere after the fact, beside the logs. `cohere-shadow*.jsonl`: its own
log, and every rescore it saves, which it refuses to save under a name that would not expire here."""

_COPY = ".prune-tmp"
"""`prune`'s working copy. Its own name: a `.tmp` beside a sheet may be an editor's save, the only copy of a verdict."""

_WALL, _LOGGED = (re.compile(rb'"' + key + rb'"\s*:\s*"([^"]*)"') for key in (b"wall", b"logged"))

_FILES = threading.Lock()
"""One hand on these files at a time: `prune` rewrites one, and a row appended meanwhile would be lost with the old."""

_BRACKET = re.compile(r"\[or: ([^\]]*)\]")


# ------------------------------------------------------------------------------------------------- the files

def append(path: str, row: dict[str, Any]) -> None:
    line = json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n"
    with _FILES, open(path, "ab+") as fh:
        if fh.tell():                                  # a server killed mid-row left half a line: end it first
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                line = b"\n" + line
        fh.write(line)


def _dated(line: bytes) -> float | None:
    """When a row's words were said, or None for one that does not say: cut short, or edited by hand past reading. Read
    from its text, so a typo elsewhere in the row does not lose the date. A row of no turn (the Cohere log's own events)
    goes by when it was logged; a turn's never does, for it may have been logged days after he spoke."""
    m = (_WALL if b'"wall"' in line else _LOGGED).search(line)
    try:
        return datetime.strptime(m.group(1).decode(), "%Y-%m-%dT%H:%M:%S%z").timestamp() if m else None
    except ValueError:
        return None


def _kept(lines: list[bytes], cutoff: float, modified: float) -> list[bytes]:
    """PURE. The rows not yet past `cutoff`. One that cannot be dated goes when the nearest dated row before it does,
    else the first one after it, else by the file's own age: a typo never loses a verdict early, and never keeps it."""
    dates = [_dated(line) for line in lines]
    at = next((d for d in dates if d is not None), modified)
    out = []
    for line, date in zip(lines, dates, strict=True):
        at = at if date is None else date
        if at >= cutoff:
            out.append(line)
    return out


def _prune_one(path: str, cutoff: float) -> int:
    """One file's rows past `cutoff`, gone; how many. It is replaced whole or left as it was, with no copy of it left
    behind; one saved by someone else meanwhile is theirs, and the next prune tries again."""
    before = os.stat(path)
    with open(path, "rb") as fh:
        lines = fh.readlines()
    kept = _kept(lines, cutoff, before.st_mtime)
    if len(kept) == len(lines):
        return 0
    copy = path + _COPY
    try:
        with open(copy, "wb") as fh:
            fh.writelines(kept)
        now = os.stat(path)
        if (now.st_mtime_ns, now.st_size) != (before.st_mtime_ns, before.st_size):
            return 0
        if kept:
            os.replace(copy, path)
        else:
            os.remove(path)
    finally:
        if os.path.exists(copy):
            os.remove(copy)
    return len(lines) - len(kept)


def _ours(root: str) -> Iterator[tuple[str, str, str]]:
    """Every file here that holds his words in rows, and any working copy of one: (session, kind, path)."""
    for name in sorted(os.listdir(root)):
        path, plain = os.path.join(root, name), name.removesuffix(_COPY)
        if plain == REPLAY:
            yield "main", "replay", path
        elif plain.startswith(COHERE) and plain.endswith(".jsonl"):
            yield "main", "cohere", path
        elif plain.endswith(SHEET):
            yield plain[: -len(SHEET)], "sheet", path
        elif plain.endswith(LOG):
            yield plain[: -len(LOG)], "log", path
        elif name.endswith(".asr-ab") and os.path.isdir(path):
            for part in sorted(os.listdir(path)):
                if part.startswith("versus.") and part.removesuffix(_COPY).endswith(".jsonl"):
                    yield name[: -len(".asr-ab")], "replay", os.path.join(path, part)


def prune(root: str, days: float) -> tuple[list[tuple[str, str, int]], list[tuple[str, str, str]]]:
    """Drop every row older than `days` from every file of `_ours` in `root`; a file left empty
    goes. Returns what went and what failed, each (session, kind, rows or why): one that fails never stops the others."""
    gone: list[tuple[str, str, int]] = []
    failed: list[tuple[str, str, str]] = []
    for session, kind, path in list(_ours(root)):     # all of it listed first: a folder that cannot be stops it here
        try:
            with _FILES:
                if path.endswith(_COPY):              # a server killed mid-prune left a copy of his words
                    if os.path.exists(path):          # (its own file's prune, just now, may have taken it)
                        os.remove(path)
                elif n := _prune_one(path, time.time() - days * 86400):
                    gone.append((session, kind, n))
        except Exception as exc:  # noqa: BLE001 — said by the caller, and tried again next time
            failed.append((session, kind, str(exc)[:200]))
    return gone, failed


# ------------------------------------------------------------------------------------------------ the reading (pure)

def _split(text: str) -> tuple[list[str], dict[int, list[str]]]:
    """A bracketed text -> its main words, and the other readings after each one ({words before it: [readings]})."""
    words: list[str] = []
    others: dict[int, list[str]] = {}
    at = 0
    for m in _BRACKET.finditer(text):
        words.extend(text[at:m.start()].split())
        others.setdefault(len(words), []).append(m.group(1))
        at = m.end()
    words.extend(text[at:].split())
    return words, others


def _join(words: list[str], others: dict[int, list[str]]) -> str:
    out: list[str] = []
    for i, w in enumerate(words, 1):
        out.append(w)
        out.extend(f"[or: {o}]" for o in others.get(i, []))
    return " ".join(out)


def reading(preview: str | None, final: str, second: str | None) -> dict[str, Any]:
    """PURE. The turn's text today, and the text it would carry with the second pass beside parakeet's two readings:
    {today, would, brackets_added, guard}. `guard` says why `would` fell back to today's: "blank" or "dropped"."""
    today, _ = brackets.bracket(preview, final)
    out = {"today": today, "would": today, "brackets_added": 0, "guard": None}
    if not re.search(r"\w", second or ""):
        return {**out, "guard": "blank"}
    words, others = _split(today)
    new_words, new_others = _split(brackets.bracket(" ".join(words), second)[0])
    if new_words[:len(words)] != words:
        return {**out, "guard": "dropped"}
    added = 0
    for at, heard in new_others.items():
        have = others.setdefault(at, [])
        for h in heard:
            if h.casefold() not in {o.casefold() for o in have}:
                have.append(h)
                added += 1
    return {**out, "would": _join(new_words, others), "brackets_added": added}


# ----------------------------------------------------------------------------------------------------- the worker

@dataclass
class Job:
    """One of his turns, handed over after it is logged. `closed_at` (monotonic) is when he stopped speaking."""
    turn: int
    wav: str
    closed_at: float
    preview: str | None
    final: str
    recorded: str
    final_s: float
    audio_s: float = 0.0
    session: str = "main"
    held: bool = False          # it waited to be joined (turn_join.py), so its time since he stopped is not the pass's own


class SecondPass:
    """The worker and its queue. `submit` never waits and never raises for a worker that is slow, busy or gone."""

    def __init__(self, argv: list[str], log: Callable[[dict], None], fail: Callable[[str], None],
                 fix: Callable[[str], str] | None = None, queue: int | None = None) -> None:
        self.argv, self._log, self._fail, self._fix = argv, log, fail, fix or (lambda text: text)
        self._queue: asyncio.Queue[Job] = asyncio.Queue(config.SECOND_PASS_QUEUE if queue is None else queue)
        self._task: asyncio.Task | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        self.off = False

    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._run())

    def submit(self, job: Job) -> None:
        if self.off:
            return
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            self._record(job, error="backlog")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        try:
            flags = 0
            if os.name == "nt":
                flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=flags)
            hello = await self._read(config.SECOND_PASS_LOAD_S)
            if not hello.get("ready"):
                raise RuntimeError(hello.get("error") or "the worker never said it was ready")
            self.ready = True
            while True:
                job = await self._queue.get()
                assert self.proc.stdin is not None
                self.proc.stdin.write((json.dumps({"id": job.turn, "wav": job.wav}) + "\n").encode())
                await self.proc.stdin.drain()
                reply = await self._read(config.SECOND_PASS_DECODE_S)
                if reply.get("id") != job.turn:
                    raise RuntimeError(f"the worker answered turn {reply.get('id')} for turn {job.turn}")
                self._record(job, reply)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a shadow: off and said so, never a broken turn
            self.off = True
            self._fail(f"the second pass is off until a restart: {exc or type(exc).__name__}")
        finally:
            await self._end()

    async def _read(self, timeout: float) -> dict[str, Any]:
        """The worker's next JSON line; anything else it prints is skipped."""
        out = self.proc.stdout if self.proc is not None else None
        assert out is not None

        async def next_row() -> dict[str, Any]:
            while True:
                line = await out.readline()
                if not line:
                    raise RuntimeError("the worker ended")
                try:
                    got = json.loads(line)
                except ValueError:
                    continue
                if isinstance(got, dict):
                    return got
        try:
            return await asyncio.wait_for(next_row(), timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"the worker said nothing for {timeout:g} s") from None

    async def _end(self) -> None:
        """Close the worker's input, which ends it; killed if it is still there after SECOND_PASS_STOP_S."""
        if self.proc is None:
            return
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        try:
            await asyncio.wait_for(self.proc.wait(), config.SECOND_PASS_STOP_S)
        except asyncio.TimeoutError:
            self.proc.kill()
            await self.proc.wait()

    def _record(self, job: Job, reply: dict[str, Any] | None = None, error: str | None = None) -> None:
        """One turn's row, made and written off the event loop: a slow disk never holds his audio."""
        took = time.monotonic() - job.closed_at
        written = asyncio.get_running_loop().run_in_executor(None, self._write, job, took, reply, error)
        written.add_done_callback(self._said)

    def _write(self, job: Job, took: float, reply: dict[str, Any] | None, error: str | None) -> None:
        self._log(self._row(job, took, reply, error))

    def _said(self, written: asyncio.Future) -> None:
        if not written.cancelled() and written.exception() is not None:
            self._fail(f"the second pass could not log a turn: {written.exception()}")

    def _row(self, job: Job, took: float, reply: dict[str, Any] | None, error: str | None) -> dict[str, Any]:
        row: dict[str, Any] = {"session": job.session, "turn": job.turn,
                               "wall": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "audio_s": job.audio_s, "preview": job.preview, "final": job.final,
                               "recorded": job.recorded, "final_s": round(job.final_s, 2)}
        if job.held:
            row["held"] = True
        error = error or (reply or {}).get("error")
        if error or reply is None:
            return {**row, "error": error}
        second = reply.get("text") or ""
        return {**row, "second": second, "decode_s": reply.get("decode_s"), "close_to_second_s": round(took, 2),
                "in_time": took <= config.SECOND_PASS_CAP_S,
                **reading(job.preview, job.final, self._fix(second))}
