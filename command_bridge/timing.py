"""command_bridge.timing — where did the time actually go.

**Why this exists.** Twice in one live session the answer to "why is this slow" had to be
reconstructed by hand, from clip IDs and log wall-clocks, after the fact. Both times the guess
was wrong in the same direction: the owner blamed the network, and the network was under a tenth of a
second — the tool spent ~2 s and the AGENT spent 39 s and 60 s. A stopwatch in someone's head is
not an instrument, and a conversation is exactly the kind of thing you cannot re-run to measure.

So every stage stamps itself as it happens, into `sessions/<session>.timing.jsonl`. Reading it
back with `command-bridge timing` turns "it feels slow" into a number next to a stage name.

Two clocks per event, deliberately:

  * ``mono`` — ``time.monotonic()``. What deltas are computed from. Immune to clock adjustment,
    which matters because a laptop that sleeps and resumes mid-session would otherwise produce
    negative durations and a very confusing bug report.
  * ``wall`` — local ISO-8601. What a human correlates against the turn log, git, and their own
    memory of "it was around then". Useless for arithmetic, essential for orientation.

Append-only, one JSON object per line, and **never allowed to break a session**: an instrument
that can take down the thing it measures is worse than no instrument. Every write is wrapped.
"""
from __future__ import annotations

import contextvars
import datetime
import json
import os
import threading
import time
from typing import Any

from . import config

SUFFIX = ".timing.jsonl"

_LOCK = threading.Lock()
"""One writer at a time. The server stamps from the event loop AND from executor threads, and an
interleaved half-line would corrupt the file for every later read."""

STAGES = (
    "utterance_end",   # the VAD closed a turn; the clock the user experiences starts here
    "turn_started",    # the session's turn worker reached it (the wait behind earlier turns)
    "transcribed",     # ASR returned text
    "turn_logged",     # the turn hit the JSONL and the client was told
    "consumed",        # the agent reported it had read that far  <- agent think time starts
    "say_requested",   # the agent called /say                    <- agent think time ends
    "synthesized",     # TTS produced audio (a streamed clip: its FIRST piece)
    "clip_started",    # the clip's header and first audio went out to his page: when it begins
    "clip_sent",       # the whole clip is on the wire (a streamed clip: after its LAST piece, so not its start)
    "spoken",          # audio was pushed to the client
    "played",          # the client reported playback finished
)
"""The stages of one exchange, in order.

`consumed` -> `say_requested` is the gap that mattered most and was invisible: it is the agent
thinking, and it dwarfed everything the tool does. Naming it as a stage is the point — a
breakdown that only measures the tool would have confirmed the owner's wrong hypothesis instead of
correcting it."""


def path(session: str) -> str:
    return os.path.join(config.session_dir(), f"{session}{SUFFIX}")


BOOT = "%x-%x" % (os.getpid(), int(time.time()))
"""This process (pid and start time). Turn ids are made from it (`turn_id`), so they never repeat across restarts."""

SERVER_BOOT: str | None = None
"""BOOT once `mark_server` has said this process is the server; None in a CLI process. Only the server's stamps carry
it (`server_boot`): the timing file appends across restarts, so a change of it is a boundary no exchange is grouped
across, while the CLI writes into the same file from processes of its own (`live trust`, the `say`
fallback) and those must neither cut a turn nor be dropped."""


def mark_server() -> None:
    """This process is the server: its stamps carry `server_boot` from now on. Called once by `server.run`."""
    global SERVER_BOOT
    SERVER_BOOT = BOOT


def turn_id(n: int) -> str:
    """A turn's id, unique across restarts: this process plus its turn counter."""
    return "%s.%d" % (BOOT, n)


CURRENT_UTT: contextvars.ContextVar[str | None] = contextvars.ContextVar("command_bridge_utt", default=None)
"""The id of the turn being worked on, set by the server around one turn's `_emit`: every stamp made inside it carries
`utt`, so `_exchanges` can group a turn's stages even when two turns overlap (the turn queue makes that normal)."""


def stamp(session: str, stage: str, **fields: Any) -> None:
    """Record one event. Never raises — diagnostics must not be able to break a conversation."""
    try:
        record = {
            "stage": stage,
            "mono": round(time.monotonic(), 4),
            "wall": datetime.datetime.now().astimezone().isoformat(timespec="milliseconds"),
        }
        if SERVER_BOOT is not None:
            record["server_boot"] = SERVER_BOOT
        utt = CURRENT_UTT.get()
        if utt is not None:
            record["utt"] = utt
        record.update(fields)
        os.makedirs(config.session_dir(), exist_ok=True)
        line = json.dumps(record, ensure_ascii=False)
        with _LOCK:
            with open(path(session), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


def read(session: str, limit: int = 0) -> list[dict[str, Any]]:
    """Every event, oldest first. A malformed line is skipped rather than fatal."""
    events: list[dict[str, Any]] = []
    try:
        with open(path(session), encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return events[-limit:] if limit else events


def _runs(events: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The log cut at each restart: a `server_start` line, or a change in `server_boot`, which only the server stamps.
    A stamp the CLI wrote (no `server_boot`, or the older `boot` key) never cuts. The marker is no step."""
    runs: list[list[dict[str, Any]]] = [[]]
    boot = None
    for ev in events:
        if ev.get("stage") == "server_start":
            runs.append([])
            boot = None
            continue
        b = ev.get("server_boot")
        if b is not None:
            if boot is not None and b != boot:
                runs.append([])
            boot = b
        runs[-1].append(ev)
    return [r for r in runs if r]


def _group(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One run's events (one server process) as exchanges: by turn id, or by the old cut when it has none."""
    grouped: list[dict[str, Any]] = []
    if any(ev.get("utt") is not None for ev in events):
        by_utt: dict[Any, dict[str, Any]] = {}
        last_logged: dict[str, Any] | None = None
        latest: dict[str, Any] | None = None
        for ev in events:
            utt = ev.get("utt")
            if utt is not None:
                ex = by_utt.get(utt)
                if ex is None:
                    ex = by_utt[utt] = {"started": ev.get("wall"), "events": []}
                    grouped.append(ex)
                ex["events"].append(ev)
                latest = ex
                if ev.get("stage") == "turn_logged":
                    last_logged = ex
            elif (last_logged or latest) is not None:
                (last_logged or latest)["events"].append(ev)     # type: ignore[index]
    else:
        current: dict[str, Any] | None = None
        for ev in events:
            if ev.get("stage") == "utterance_end":
                if current:
                    grouped.append(current)
                current = {"started": ev.get("wall"), "events": [ev]}
            elif current is not None:
                current["events"].append(ev)
        if current:
            grouped.append(current)
    return grouped


def _exchanges(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group events into exchanges, one per turn, each with its stage-to-stage deltas.

    An exchange starts at `utterance_end`. Stages that never fired are simply absent — a turn the agent chose not to
    answer has no `say_requested`, and that is information, not a gap to paper over.

    BY TURN ID WHEN THE LOG HAS THEM: with the server's turn queue, a second sentence
    closes while the first is still being transcribed, so cutting at each `utterance_end` gave an empty exchange, then
    one holding both turns' steps. Each turn's stamps carry the id given at its close (`utt`). A stamp with no id (the
    agent's `consumed`, `say_requested`, `spoken`, `played`) joins the turn logged last before it: a reply answers the
    turn the agent read. A log with no ids at all, written before them, still cuts at each `utterance_end`.

    NEVER ACROSS A RESTART: the log appends across server processes, so it is first cut into runs at
    each `server_start` and wherever the server's stamped `server_boot` changes, and each run is grouped on its own.
    """
    grouped: list[dict[str, Any]] = []
    for run in _runs(events):
        grouped.extend(_group(run))

    for ex in grouped:
        evs = ex.pop("events")
        ex["turn"] = next((e.get("turn") for e in evs if e.get("turn") is not None), None)
        ex["text"] = next((e.get("text") for e in evs if e.get("text")), None)
        first, last = evs[0], evs[-1]
        ex["total_s"] = round(last["mono"] - first["mono"], 2)
        steps = []
        # strict=False is correct here: evs[1:] is deliberately one shorter, which is what
        # makes this pair CONSECUTIVE events rather than requiring equal lengths.
        for prev, nxt in zip(evs, evs[1:], strict=False):
            steps.append({
                "from": prev["stage"],
                "to": nxt["stage"],
                "seconds": round(nxt["mono"] - prev["mono"], 2),
            })
        ex["steps"] = steps
        ex["slowest"] = max(steps, key=lambda s: s["seconds"]) if steps else None
    return grouped


def report(session: str, limit: int = 0) -> dict[str, Any]:
    """The `command-bridge timing` payload: recent exchanges, their slowest step, and the overall culprit."""
    events = read(session)
    if not events:
        return {
            "session": session,
            "exchanges": [],
            "note": "no timing recorded yet — the log is written as a session runs",
            "file": path(session),
        }
    exchanges = _exchanges(events)
    if limit:
        exchanges = exchanges[-limit:]

    # Which STAGE TRANSITION costs the most across the whole session. One slow exchange is
    # anecdote; the same transition topping every exchange is the thing to go fix.
    totals: dict[str, list[float]] = {}
    for ex in exchanges:
        for step in ex["steps"]:
            totals.setdefault(f"{step['from']} -> {step['to']}", []).append(step["seconds"])
    by_stage = sorted(
        (
            {
                "step": name,
                "count": len(xs),
                "total_s": round(sum(xs), 2),
                "avg_s": round(sum(xs) / len(xs), 2),
                "max_s": round(max(xs), 2),
            }
            for name, xs in totals.items()
        ),
        key=lambda r: r["total_s"],
        reverse=True,
    )
    return {
        "session": session,
        "file": path(session),
        "exchanges": exchanges,
        "by_step": by_stage,
        "worst_step": by_stage[0]["step"] if by_stage else None,
        "note": "`consumed -> say_requested` is the AGENT thinking; everything else is the tool",
    }
