"""How long since JJ last gave each agent his attention, for its card (the attention-starvation cue).

JJ, 2026-09-22 (dev.jsonl turns 6353-6356): "within the agent cards there should be some indicator ... that
shows when I haven't given attention to an agent in quite a while ... Attention starvation, we need to find a
way to represent that in the agent card." It is about HIS attention, not whether the agent is idle.

Attention to a lane is the later of his last ADDRESSED turn to it (the session's turn log) and the last clip
from it that PLAYED to him (the timing log's `played` stamp): hearing an agent is attention too. Merely
sitting live on a lane is not — he can be on a lane while reading something else (vela, 2026-11-13). Only
lanes he can address get a level: in liaison mode the liaisons, else every lane; a worker speaks to him
through its lead and never starves on his card.

DUMB like the rest of the tool: two incremental log reads and two thresholds he can move
(COMMAND_BRIDGE_ATTENTION_WARN_MIN / _STARVED_MIN).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from collections.abc import Iterable

from . import config

TIMING_TAIL_BYTES = 8_000_000
"""The timing log runs to tens of megabytes; its played clips are read from the last 8 MB only. A lane whose
last clip is older still has its turns from the turn log, which is read whole (and incrementally)."""


def _epoch(wall) -> float | None:
    try:
        return _dt.datetime.fromisoformat(str(wall).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _ingest(line: str, last: dict[str, float]) -> None:
    if '"addressed"' not in line and '"played"' not in line:
        return
    try:
        o = json.loads(line)
    except (TypeError, ValueError):
        return
    if not isinstance(o, dict):
        return
    lane = o.get("lane")
    if not lane:
        return
    if o.get("stage") == "played" or (o.get("addressed") is True and "text" in o):
        t = _epoch(o.get("wall"))
        if t is not None and t > last.get(lane, 0.0):
            last[lane] = t


def last_from_lines(lines: Iterable[str]) -> dict[str, float]:
    """`{lane: epoch}` of his latest attention in these turn-log and timing-log lines. PURE."""
    last: dict[str, float] = {}
    for ln in lines:
        _ingest(ln, last)
    return last


class Reader:
    """Incremental reads of one session's turn log (whole) and timing log (from its tail)."""

    def __init__(self, turns_path: str, timing_path: str, timing_tail: int = TIMING_TAIL_BYTES) -> None:
        self.paths = {"turns": turns_path, "timing": timing_path}
        self.tail = {"turns": None, "timing": timing_tail}
        self.offset = {"turns": 0, "timing": None}
        self.last: dict[str, float] = {}

    def _read_one(self, key: str) -> None:
        path = self.paths[key]
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        prev = self.offset[key]
        fresh = prev is None or size < prev
        # A first read, or the log was REWRITTEN (shorter than what was read): start over the way a first
        # read does, from the tail for a tailed log, never byte 0 of a 59 MB timing log (vela, 2026-11-13).
        start: int = max(0, size - (self.tail[key] or size)) if fresh or prev is None else prev
        if size <= start:
            self.offset[key] = start
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                chunk = f.read(size - start)
        except OSError:
            return
        cut = chunk.rfind(b"\n")
        if cut < 0:
            return
        lines = chunk[:cut].decode("utf-8", "replace").splitlines()
        if fresh and start > 0 and lines:
            lines = lines[1:]                # a tail read starts mid-line
        for ln in lines:
            _ingest(ln, self.last)
        self.offset[key] = start + cut + 1

    def read(self) -> dict[str, float]:
        self._read_one("turns")
        self._read_one("timing")
        return dict(self.last)


def for_lanes(lanes: Iterable[str], liaisons: dict, last: dict[str, float], now: float) -> dict[str, dict]:
    """`{lane: {last_at, idle_s, level}}` for the lanes he can address (liaisons only in liaison mode). A lane
    with no attention on record gets nothing: no data is not a claim. level: ok / warn / starved. PURE."""
    warn_s = config.attention_warn_min() * 60
    starved_s = config.attention_starved_min() * 60
    out: dict[str, dict] = {}
    for lane in lanes:
        if liaisons and lane not in liaisons:
            continue
        t = last.get(lane)
        if t is None:
            continue
        idle = max(0, int(round(now - t)))
        level = "starved" if idle >= starved_s else "warn" if idle >= warn_s else "ok"
        out[lane] = {"last_at": t, "idle_s": idle, "level": level}
    return out


_readers: dict[str, Reader] = {}


def for_session(session: str, lanes: Iterable[str], now: float) -> dict[str, dict]:
    """`for_lanes` over this session's logs and liaison map, with a reader kept per session."""
    from . import liaison, store, timing
    r = _readers.get(session)
    if r is None:
        r = _readers[session] = Reader(store.log_path(session), timing.path(session))
    return for_lanes(lanes, liaison.load(session), r.read(), now)
