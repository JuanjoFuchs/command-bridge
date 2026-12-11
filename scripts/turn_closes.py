"""How his turns close, per day: how many closed mid-thought, and how long he waited from his last speech to the
close. The before and after of the early-exit floor trial (config.TURN_MIN_SILENCE_MS) come from here.

    python scripts/turn_closes.py [--session main] [--since <YYYY-MM-DD>] [--until ...] [--gap 5]

A turn CLOSED MID-THOUGHT when the turn after it carries on (it starts within --gap seconds of this one's end, on
the same server run, and its first word is lower case: the recognizer capitalizes a sentence's first word), or when
the turn is a bare filler ("Um."). The WAIT is `trailing_silence_ms` on `utterance_end`, stamped from the
turn-close-hold change on; days before it say "not stamped". Per day also: the closes by `end_reason`.

Reads the turn log and the timing log only: no server, no model. Exit 0, or 2 when a log can't be read."""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any

FILLERS = frozenset({"um", "uh", "huh", "mm", "hmm", "mhm", "mm-hmm", "uh-huh", "ah", "er"})
GAP_S = 5.0
"""The next turn carries this one on only if it starts within this long of this one's end."""


def _first_word(text: str) -> str:
    return ((text or "").split() or [""])[0].strip(".,!?;:\"'()")


def carries_on(text: str) -> bool:
    """The recognizer capitalizes a sentence's first word: a lower-case first word continues the turn before."""
    w = _first_word(text)
    return w[:1].isalpha() and w[:1].islower() and w.lower() not in ("i", "um", "uh")


def bare_filler(text: str) -> bool:
    ws = [w.strip(".,!?;:\"'()").lower() for w in (text or "").split()]
    return bool(ws) and all(w in FILLERS for w in ws)


def mid_thought(turns: list[dict[str, Any]], gap_s: float = GAP_S) -> list[int]:
    """PURE. Turns in log order ({id, text, t_start, t_end}) -> ids of the turns that closed mid-thought."""
    out = []
    for i, t in enumerate(turns):
        nxt = turns[i + 1] if i + 1 < len(turns) else None
        follows = False
        if nxt is not None:
            try:
                g = float(nxt["t_start"]) - float(t["t_end"])
                follows = 0 <= g <= gap_s and carries_on(nxt.get("text") or "")
            except (KeyError, TypeError, ValueError):
                follows = False
        if follows or bare_filler(t.get("text") or ""):
            out.append(t["id"])
    return out


def per_day(turns: list[dict[str, Any]], closes: list[dict[str, Any]], gap_s: float = GAP_S) -> dict[str, Any]:
    """PURE. {day: {turns, mid_thought, mid_thought_ids, wait_ms: {n, median, p90} | "not stamped", end_reason}}.
    `closes` are utterance_end records ({wall, trailing_silence_ms?}) and turn_logged records ({wall, end_reason})."""
    days: dict[str, dict[str, Any]] = {}
    mids = set(mid_thought(turns, gap_s))
    for t in turns:
        d = days.setdefault(str(t.get("wall", ""))[:10], {"turns": 0, "mid_thought_ids": [], "waits": [], "end": {}})
        d["turns"] += 1
        if t["id"] in mids:
            d["mid_thought_ids"].append(t["id"])
    for c in closes:
        d = days.setdefault(str(c.get("wall", ""))[:10], {"turns": 0, "mid_thought_ids": [], "waits": [], "end": {}})
        if c.get("stage") == "utterance_end" and isinstance(c.get("trailing_silence_ms"), (int, float)):
            d["waits"].append(c["trailing_silence_ms"])
        if c.get("stage") == "turn_logged" and c.get("end_reason"):
            d["end"][c["end_reason"]] = d["end"].get(c["end_reason"], 0) + 1
    out = {}
    for day in sorted(days):
        d = days[day]
        w = sorted(d["waits"])
        out[day] = {"turns": d["turns"], "mid_thought": len(d["mid_thought_ids"]), "mid_thought_ids": d["mid_thought_ids"],
                    "wait_ms": ({"n": len(w), "median": statistics.median(w), "p90": w[min(len(w) - 1, int(0.9 * len(w)))]}
                                if w else "not stamped"),
                    "end_reason": d["end"]}
    return out


def _jsonl(path: Path, keep) -> list[dict[str, Any]]:
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if keep(d):
                out.append(d)
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--sessions", default=None, help="the sessions folder (default: this checkout's)")
    ap.add_argument("--since", default=None)
    ap.add_argument("--until", default=None)
    ap.add_argument("--gap", type=float, default=GAP_S)
    a = ap.parse_args(argv)
    sessions = Path(a.sessions) if a.sessions else Path(__file__).resolve().parents[1] / "sessions"

    def window(d: dict) -> bool:
        wall = str(d.get("wall") or "")
        return bool(wall) and not (a.since and wall < a.since) and not (a.until and wall > a.until)
    try:
        turns = _jsonl(sessions / f"{a.session}.jsonl", lambda d: isinstance(d.get("id"), int) and window(d))
        closes = _jsonl(sessions / f"{a.session}.timing.jsonl",
                        lambda d: d.get("stage") in ("utterance_end", "turn_logged") and window(d))
    except OSError as exc:
        print(json.dumps({"error": f"cannot read the logs in {sessions}: {exc}"}))
        return 2
    turns = [{"id": t["id"], "text": t.get("raw_text") or t.get("text") or "", "t_start": t.get("t_start"),
              "t_end": t.get("t_end"), "wall": t.get("wall")} for t in turns]
    print(json.dumps({"gap_s": a.gap, "days": per_day(turns, closes, a.gap)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
