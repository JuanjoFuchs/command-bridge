#!/usr/bin/env python
"""His short commands said again, per day: is a short command heard right the first time?

    python scripts/short_redos.py [--session main] [--days 14] [--log PATH]

A REDO is an addressed turn of SHORT_WORDS words or fewer followed within REDO_S seconds by another such turn with
different words that shares its last word or another word that is not a filler: "Oil the milk." then "Boil the
milk.". It stands in for "he had to say it again", which nothing else in the log records. Per
day it prints the short turns, the redos, and their share, newest last; one JSON object, read from the session's turn
log only, nothing written and none of his words printed.

Why: a short command's first sound was misread right after silence, and from the lead-in fix on
(config.SHORT_TURN_LEAD_S) whether it helps is read here, day by day.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

SHORT_WORDS = 4
REDO_S = 15.0
COMMON = frozenset({"the", "a", "an", "it", "i", "and", "yes", "yeah", "ok", "okay", "uh", "um", "so", "to"})
"""Words two different turns share by chance: never enough on their own to call the second a redo of the first."""


def words(text: str) -> list[str]:
    """Lower-case words, the second pass's bracket (`[or: ...]`) left out."""
    return re.findall(r"[a-z0-9']+", re.sub(r"\[or:[^\]]*\]", "", (text or "").lower()))


def is_redo(a: list[str], b: list[str]) -> bool:
    """`b` says `a` again: both short, different, and sharing the last word or a word that is not common."""
    if not a or not b or len(a) > SHORT_WORDS or len(b) > SHORT_WORDS or a == b:
        return False
    return a[-1] == b[-1] or bool((set(a) & set(b)) - COMMON)


def per_day(turns: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{day: {short, redone, share}} over the addressed turns, in order."""
    out: dict[str, dict[str, Any]] = defaultdict(lambda: {"short": 0, "redone": 0})
    prev: tuple[float, list[str]] | None = None
    for t in turns:
        if not t.get("addressed") or not t.get("wall"):
            continue
        at = datetime.datetime.fromisoformat(t["wall"])
        w = words(t.get("text", ""))
        day = at.date().isoformat()
        if 0 < len(w) <= SHORT_WORDS:
            out[day]["short"] += 1
            if prev and at.timestamp() - prev[0] <= REDO_S and is_redo(prev[1], w):
                out[day]["redone"] += 1
        prev = (at.timestamp(), w)
    for d in out.values():
        d["share"] = round(d["redone"] / d["short"], 3) if d["short"] else None
    return dict(sorted(out.items()))


def read_turns(path: str, session: str) -> Iterable[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("session", session) == session:
                yield r


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--days", type=int, default=14, help="the last N days that have turns")
    ap.add_argument("--log", default=None, help="default <repo>/sessions/<session>.jsonl")
    args = ap.parse_args(argv)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = args.log or os.path.join(root, "sessions", f"{args.session}.jsonl")
    days = per_day(read_turns(path, args.session))
    keep = dict(list(days.items())[-args.days:]) if args.days > 0 else days
    print(json.dumps({"log": path, "redo_within_s": REDO_S, "short_words": SHORT_WORDS, "days": keep}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
