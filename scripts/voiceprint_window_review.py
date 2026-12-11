"""Review the voiceprint window: his voice scores and barge-ins, before against after a change, by mic (the card,
the design note's "Watch the 10 s voiceprint window for a week, then keep or revert it").

COMMAND_BRIDGE_VOICEPRINT_MAX_S=10 went live at the restart. This compares two periods, by mic, for turns
over 10 s (where the window cuts) and turns of 10 s or less (untouched, the control): mean and median similarity and the
share under the 0.50 accept line, plus barge-ins and their scores; and, once the server stamps it (`proc_memory`,
`voice_scored.rss_mb`), the server's memory across each period. Reads the timing log only: no model, no server.

    python scripts/voiceprint_window_review.py [--log sessions/main.timing.jsonl] [--change 2026-11-13T18:14] [--days 7]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
from collections import defaultdict
from typing import Any

ACCEPT = 0.50
LONG_S = 10.0


def review(rows: Any, change: str, days: float = 7.0) -> dict[str, Any]:
    """Pure: timing-log rows in, the comparison out. `change` is the wall-clock minute it went live (YYYY-MM-DDTHH:MM)."""
    t0 = dt.datetime.fromisoformat(change)
    before = ((t0 - dt.timedelta(days=days)).isoformat(timespec="minutes"), change)
    after = (change, (t0 + dt.timedelta(days=days)).isoformat(timespec="minutes"))

    def period(w: str) -> str | None:
        m = w[:16]
        return "before" if before[0] <= m < before[1] else "after" if after[0] <= m < after[1] else None

    scores: dict[tuple, list[float]] = defaultdict(list)
    barges: dict[str, list[float]] = defaultdict(list)
    memory: dict[str, list[float]] = defaultdict(list)
    last_len = None
    for r in rows:
        st, w = r.get("stage"), str(r.get("wall") or "")
        if st == "utterance_end":
            last_len = r.get("audio_s")
        p = period(w)
        if not p:
            continue
        if st == "voice_scored" and isinstance(r.get("similarity"), (int, float)):
            length = r.get("audio_s", last_len)
            if isinstance(length, (int, float)):
                scores[(p, r.get("mic") or "?", length > LONG_S)].append(float(r["similarity"]))
            if isinstance(r.get("rss_mb"), (int, float)):
                memory[p].append(float(r["rss_mb"]))
        elif st == "barge_in" and isinstance(r.get("score"), (int, float)):
            barges[p].append(float(r["score"]))
        elif st == "proc_memory" and isinstance(r.get("rss_mb"), (int, float)):
            memory[p].append(float(r["rss_mb"]))

    groups = []
    for (p, mic, long), s in sorted(scores.items(), key=lambda kv: (kv[0][1], kv[0][2], kv[0][0] != "before")):
        groups.append({"period": p, "mic": mic, "turns": ">10s" if long else "<=10s", "n": len(s),
                       "mean": round(statistics.mean(s), 3), "median": round(statistics.median(s), 3),
                       "below_accept": round(sum(x < ACCEPT for x in s) / len(s), 3)})
    return {"change": change, "days": days, "groups": groups,
            "barges": {p: {"n": len(b), "mean": round(statistics.mean(b), 3) if b else None,
                           "min": round(min(b), 3) if b else None} for p, b in barges.items()},
            "memory_rss_mb": {p: {"n": len(m), "min": min(m), "max": max(m)} for p, m in memory.items()} or None}


def main() -> int:
    ap = argparse.ArgumentParser(description="Review the voiceprint window: voice scores and barge-ins, before vs after.")
    ap.add_argument("--log", default="sessions/main.timing.jsonl")
    ap.add_argument("--change", default="2026-11-13T18:14", help="when it went live, YYYY-MM-DDTHH:MM local wall time")
    ap.add_argument("--days", type=float, default=7.0)
    a = ap.parse_args()

    def rows():
        with open(a.log, encoding="utf-8") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue

    print(json.dumps(review(rows(), a.change, a.days), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
