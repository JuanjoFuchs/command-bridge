"""A shadow day of the second pass, as numbers (command_bridge/second_pass.py writes the rows).

    python scripts/second_pass_read.py [--session main] [--sessions <dir>] [--since 2026-01-05T00:00] [--until ...]
        [--sheet]

Two questions. IS IT QUICK ENOUGH: how long after he stopped speaking the second reading came, what share came inside
the cap, and parakeet's own final beside it. WHAT DID IT CHANGE: in how many turns parakeet's final, and the second
pass, heard words the live preview did not, how many of the second pass's readings are new, and how often a guard
held. A reading that differs is not yet a better or a worse one: `--sheet` writes every turn where any two readings
differ to `<session>.second-pass-sheet.jsonl`, one JSON line each with empty `said` and `verdict` fields, for someone
who heard him to judge. A sheet already there is being judged, so it is never overwritten.

Prints one JSON object with no words of his in it; the sheet holds them, so it has one name, in the sessions folder,
where the server expires its rows with his kept audio. Nothing leaves the machine.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from command_bridge import brackets, config, second_pass  # noqa: E402  (after sys.path)

LENGTHS = ((0, 5), (5, 10), (10, 20), (20, 10_000))


def pct(xs: list[float], q: float) -> float | None:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None


def times(xs: list[float]) -> dict[str, Any]:
    return {"p50": pct(xs, .5), "p90": pct(xs, .9), "max": round(max(xs), 2) if xs else None}


def heard_apart(a: str | None, b: str | None) -> bool:
    """Two readings differ in words, by the bracket rule (never punctuation, case, fillers or number forms)."""
    return bool(a and b and brackets.bracket(a, b)[1])


def read(path: str, since: str | None = None, until: str | None = None) -> list[dict[str, Any]]:
    """The rows of a window, the latest one per turn; a line cut short is skipped."""
    rows: dict[Any, dict[str, Any]] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            wall = str(r.get("wall") or "")
            if not (since and wall < since) and not (until and wall >= until):
                rows[r.get("turn")] = r
    return list(rows.values())


def differs(r: dict[str, Any]) -> bool:
    return (heard_apart(r.get("preview"), r.get("final")) or heard_apart(r.get("preview"), r.get("second"))
            or heard_apart(r.get("final"), r.get("second")))


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """PURE. The day's numbers. A turn the second pass never read counts against the cap: he would have waited it.
    A turn held to be joined is in no time and no share: its wait before the log is not the pass's."""
    ok = [r for r in rows if "second" in r]
    asked = [r for r in rows if not r.get("held")]
    timed = [r for r in asked if "second" in r]
    early = sum(1 for r in timed if r["in_time"])
    by_len = {}
    for lo, hi in LENGTHS:
        part = [r for r in timed if lo <= (r.get("audio_s") or 0) < hi]
        if part:
            by_len[f"{lo}+ s" if hi > 1000 else f"{lo}-{hi} s"] = {
                "turns": len(part), "in_time": sum(1 for r in part if r["in_time"]),
                **times([r["close_to_second_s"] for r in part])}
    return {
        "turns": len(rows), "read": len(ok), "held": len(rows) - len(asked),
        "not_read": dict(collections.Counter(str(r.get("error")) for r in rows if "second" not in r)),
        "cap_s": config.SECOND_PASS_CAP_S,
        "in_time": early, "in_time_pct": round(100 * early / len(asked), 1) if asked else None,
        "close_to_second_s": times([r["close_to_second_s"] for r in timed]),
        "decode_s": times([r["decode_s"] for r in ok if r.get("decode_s") is not None]),
        "parakeet_final_s": times([r["final_s"] for r in rows if r.get("final_s") is not None]),
        "by_length": by_len,
        "final_heard_other_words": sum(1 for r in ok if heard_apart(r.get("preview"), r.get("final"))),
        "second_heard_other_words": sum(1 for r in ok if heard_apart(r.get("preview") or r.get("final"), r["second"])),
        "second_added_a_reading": sum(1 for r in ok if r.get("brackets_added")),
        "guards": dict(collections.Counter(r["guard"] for r in ok if r.get("guard"))),
        "to_judge": sum(1 for r in ok if differs(r)),
    }


def sheet(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """PURE. The turns to judge, with a place for what he said and which reading had it."""
    keep = ("turn", "wall", "audio_s", "preview", "final", "second", "recorded", "would", "guard")
    return [{**{k: r.get(k) for k in keep}, "said": "", "verdict": ""} for r in rows if "second" in r and differs(r)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--sessions", default=None, help="default: the session folder the server uses")
    ap.add_argument("--since", default=None, help="local time, e.g. 2026-01-05T08:30")
    ap.add_argument("--until", default=None)
    ap.add_argument("--sheet", action="store_true", help="write the turns to judge, beside the log")
    a = ap.parse_args(argv)
    sessions = a.sessions or config.session_dir()
    path, out = (os.path.join(sessions, a.session + kind) for kind in (second_pass.LOG, second_pass.SHEET))
    if not os.path.exists(path):
        raise SystemExit(f"no {path}: the shadow has not run for this session")
    if a.sheet and os.path.exists(out):
        raise SystemExit(f"{out} is being judged: delete it first")
    rows = read(path, a.since, a.until)
    if a.sheet:
        with open(out, "x", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in sheet(rows)))
    print(json.dumps(summary(rows), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
