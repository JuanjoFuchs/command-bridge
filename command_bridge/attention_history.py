"""Where HIS attention went, lane by lane, through time: the data and chart behind `command-bridge attention`.

JJ, 2026-09-22 (dev.jsonl turns 6151-6159): "the histogram, which is not about the agents but about ME. About
how I provide my attention throughout and who I give more attention and who I give less, and how it shifts."

Attention is what the card's starvation cue reads: his ADDRESSED turns to a lane (with how long he spoke) and
the clips from a lane that PLAYED to him. Unaddressed speech and refused turns reached no agent, so they are
left out. The chart is a Vega-Lite frame (real data is a chart, never hand-drawn), stacked by lane in each
lane's card colour.

⚠ In liaison mode he addresses only the liaison, so attention he gives a worker through its lead is not in
this data; the chart's title says so.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
from collections.abc import Iterable
from typing import Any

TIMING_TAIL_BYTES = 8_000_000
"""The timing log runs to tens of megabytes, so it is read backwards in chunks of this size, only as far as the
window reaches (a day's window is usually one chunk)."""

FALLBACK = ["#8a94a6", "#b08968", "#7a9e7e", "#a07cc5", "#c9a227", "#5fa8a8", "#c26d6d", "#6d8ac2"]
"""Colours for a lane the roster gives none, in order; muted, so a roster hue stays the one that stands out."""

LIAISON_CAVEAT = ("liaison mode: he addresses only the liaison, so attention to a worker through its lead "
                  "is not in this chart")


def _epoch(wall: Any) -> float | None:
    try:
        return _dt.datetime.fromisoformat(str(wall).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def bucket(turns: Iterable[dict], played: Iterable[dict], start: float, end: float, bucket_s: int,
           default_lane: str) -> dict:
    """`{bucket_s, start, end, empty, lanes, buckets:[{start, lanes:{lane:{turns, spoken_s, heard}}}]}` over
    [start, end). A turn with no `lane` key predates lanes and is the default lane's. PURE."""
    n = max(1, int((end - start + bucket_s - 1) // bucket_s))
    buckets: list[dict] = [{"start": start + i * bucket_s, "lanes": {}} for i in range(n)]
    seen: list[str] = []

    def cell(t: float, lane: str) -> dict | None:
        if not (start <= t < end):
            return None
        if lane not in seen:
            seen.append(lane)
        lanes = buckets[int((t - start) // bucket_s)]["lanes"]
        return lanes.setdefault(lane, {"turns": 0, "spoken_s": 0.0, "heard": 0})

    for o in turns:
        if o.get("addressed") is not True or "text" not in o:
            continue
        lane = o["lane"] if "lane" in o else default_lane
        t = _epoch(o.get("wall"))
        if not lane or t is None:
            continue
        c = cell(t, str(lane))
        if c is not None:
            c["turns"] += 1
            try:
                c["spoken_s"] = round(c["spoken_s"] + max(0.0, float(o["t_end"]) - float(o["t_start"])), 2)
            except (KeyError, TypeError, ValueError):
                pass
    for o in played:
        lane, t = o.get("lane"), _epoch(o.get("wall"))
        if o.get("stage") != "played" or not lane or t is None:
            continue
        c = cell(t, str(lane))
        if c is not None:
            c["heard"] += 1
    return {"bucket_s": bucket_s, "start": start, "end": end, "lanes": seen, "empty": not seen,
            "buckets": buckets}


def _labels(buckets: list[dict]) -> list[str]:
    """Each bucket's axis label: HH:MM inside one day; once the window spans midnight, the day too
    ("Fri 13 09:00"), so a week's labels never repeat (vela, 2026-11-13: he'll want "this week")."""
    times = [_dt.datetime.fromtimestamp(b["start"]) for b in buckets]
    fmt = "%a %d %H:%M" if len({t.date() for t in times}) > 1 else "%H:%M"
    return [t.strftime(fmt) for t in times]


def vega_spec(data: dict, colors: dict[str, str], liaison_mode: bool) -> dict:
    """A stacked bar chart of `bucket`'s result: one column per bucket, a segment per lane and kind (his turns,
    clips he heard), each lane in its card colour. The title carries the liaison caveat when it applies."""
    rows = []
    labels = _labels(data["buckets"])
    for b, label in zip(data["buckets"], labels, strict=True):   # one label per bucket
        for lane, c in b["lanes"].items():
            for kind in ("turns", "heard"):
                if c[kind]:
                    rows.append({"t": label, "lane": lane, "kind": kind, "n": c[kind],
                                 "spoken_s": c["spoken_s"]})
    lanes = list(data.get("lanes") or [])
    spare = iter(FALLBACK * (len(lanes) // len(FALLBACK) + 1))
    rng = [colors.get(lane) or next(spare) for lane in lanes]
    title = ("His attention per lane, every %d min: turns he addressed + clips he heard"
             % (data["bucket_s"] // 60))
    sub = []
    if data.get("empty"):
        sub.append("no attention recorded in this window")
    if liaison_mode:
        sub.append(LIAISON_CAVEAT)
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": {"text": title, "subtitle": sub} if sub else title,
        "width": "container", "height": 240,
        "data": {"values": rows},
        "mark": {"type": "bar"},
        "encoding": {
            # every bucket on the axis, empty ones too: a gap in his attention is part of how it shifts
            "x": {"field": "t", "type": "ordinal", "title": None, "sort": None, "scale": {"domain": labels}},
            "y": {"aggregate": "sum", "field": "n", "type": "quantitative", "title": "turns + clips heard"},
            "color": {"field": "lane", "type": "nominal", "title": "lane",
                      "scale": {"domain": lanes, "range": rng}},
            # his turns solid, the clips he heard lighter, in the same lane colour
            "opacity": {"field": "kind", "type": "ordinal", "title": None, "sort": ["turns", "heard"],
                        "scale": {"domain": ["turns", "heard"], "range": [1.0, 0.55]}},
            "tooltip": [{"field": "t"}, {"field": "lane"}, {"field": "kind"}, {"field": "n"},
                        {"field": "spoken_s", "title": "he spoke (s)"}],
        },
    }


_WALL = re.compile(rb'"wall":\s*"([^"]+)"')


def _first_wall(lines: list[bytes]) -> float | None:
    for ln in lines:
        m = _WALL.search(ln)
        if m:
            t = _epoch(m.group(1).decode("ascii", "replace"))
            if t is not None:
                return t
    return None


def read_played(path: str, since: float | None = None, chunk: int = TIMING_TAIL_BYTES) -> tuple[list[dict], float | None]:
    """`(played stamps, heard_from)`. Reads the timing log BACKWARDS, `chunk` bytes at a time, until it reaches a
    record at or before `since` (or the start of the log), so a long window ("this week") counts the clips he
    heard on its early days too (mizar, 2026-11-13: the old fixed 8 MB tail undercounted them silently).
    `heard_from` is the log's first record when the log itself begins after `since`, so the caller can say
    where heard data starts; None when the window is covered. With no `since`, one chunk. A missing log: none."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], None
    buf, end, start, first = b"", size, size, None
    try:
        with open(path, "rb") as fh:
            while end > 0:
                start = max(0, end - chunk)
                fh.seek(start)
                buf = fh.read(end - start) + buf
                end = start
                lines = buf.split(b"\n")
                first = _first_wall(lines if start == 0 else lines[1:])
                if since is None or (first is not None and first <= since):
                    break
    except OSError:
        return [], None
    lines = buf.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]                     # a read that did not reach the top starts mid-line
    heard_from = first if (start == 0 and since is not None and first is not None and first > since) else None
    out = []
    for ln in lines:
        if '"played"' not in ln:
            continue
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        if isinstance(o, dict) and o.get("stage") == "played":
            out.append(o)
    return out, heard_from
