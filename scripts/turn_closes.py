"""How his turns close, per day: how many closed mid-thought, and how long he waited from his last speech to the
close. The before and after of the early-exit floor trial (config.TURN_MIN_SILENCE_MS) come from here.

    python scripts/turn_closes.py [--session main] [--since <YYYY-MM-DD[THH:MM]>] [--until ...] [--gap 5]

(a time splits a day where a change went live; a bare --until date takes that whole day.)

A turn CLOSED MID-THOUGHT when the turn after it carries on (it starts within --gap seconds of this one's end, on
the same server run, and its first word is lower case: the recognizer capitalizes a sentence's first word), or when
the turn is a bare filler ("Um."). The WAIT is `trailing_silence_ms` on `utterance_end`, stamped from the
turn-close-hold change on; days before it say "not stamped". Per day also: the closes by `end_reason`, and JOINED,
the turns the join trial (COMMAND_BRIDGE_TURN_JOIN) made of several parts.

The gap is read on the wall clock, from the timing log: a turn starts where its first part's audio starts and ends
at its last part's `utterance_end`. The turn log's t_start and t_end are on the audio buffer's clock, which leaves
out the quiet between utterances (a pause of seconds can read as none), so they are used only for a turn the timing log
has nothing on.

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
    """PURE. Turns in log order ({id, text, t_start, t_end, run?}) -> ids of the turns that closed mid-thought. Two
    turns on different server runs (`run`) never carry on: each run's clock starts again."""
    out = []
    for i, t in enumerate(turns):
        nxt = turns[i + 1] if i + 1 < len(turns) else None
        follows = False
        if nxt is not None and nxt.get("run") == t.get("run"):
            try:
                g = float(nxt["t_start"]) - float(t["t_end"])
                follows = 0 <= g <= gap_s and carries_on(nxt.get("text") or "")
            except (KeyError, TypeError, ValueError):
                follows = False
        if follows or bare_filler(t.get("text") or ""):
            out.append(t["id"])
    return out


def wall_clock(records: list[dict[str, Any]]) -> dict[int, tuple[float, float, str]]:
    """PURE. Timing records in log order (utterance_end, turn_held, turn_logged) -> {turn id: (start, end, run)} in
    seconds on that run's clock. A turn ends at its last part's utterance_end (the one its turn_logged names) and
    starts where its first part's audio starts: the part a turn_held of `parts` 1 names when it was joined. One held
    turn per run is enough: the server holds one turn at a time (`TunnelState.held_turn` is a single slot, and a part
    that does not join the held turn logs it first), so a second parts-1 turn_held only comes after the first is out."""
    ends: dict[str, dict[str, Any]] = {}
    first: dict[str, str] = {}                      # run -> the utt the held turn in hand began with
    out: dict[int, tuple[float, float, str]] = {}
    for r in records:
        utt, run, stage = r.get("utt"), str(r.get("server_boot") or ""), r.get("stage")
        if not utt:
            continue
        if stage == "utterance_end" and isinstance(r.get("mono"), (int, float)) and isinstance(r.get("audio_s"), (int, float)):
            ends[utt] = r
        elif stage == "turn_held" and r.get("parts") == 1:
            first[run] = utt
        elif stage == "turn_logged" and isinstance(r.get("turn"), int):
            joined = int(r.get("parts") or 1) > 1
            last, head = ends.get(utt), ends.get(first.pop(run, "") if joined else utt)
            if last is not None and head is not None:
                out[r["turn"]] = (float(head["mono"]) - float(head["audio_s"]), float(last["mono"]), run)
    return out


def per_day(turns: list[dict[str, Any]], closes: list[dict[str, Any]], gap_s: float = GAP_S) -> dict[str, Any]:
    """PURE. {day: {turns, mid_thought, mid_thought_ids, joined, wait_ms: {n, median, p90} | "not stamped",
    end_reason}}. `closes` are utterance_end records ({wall, trailing_silence_ms?}) and turn_logged records ({wall,
    end_reason, parts?}); any other stage is passed over."""
    days: dict[str, dict[str, Any]] = {}
    mids = set(mid_thought(turns, gap_s))

    def on(wall: Any) -> dict[str, Any]:
        return days.setdefault(str(wall or "")[:10], {"turns": 0, "mid_thought_ids": [], "joined": 0, "waits": [], "end": {}})
    for t in turns:
        d = on(t.get("wall"))
        d["turns"] += 1
        if t["id"] in mids:
            d["mid_thought_ids"].append(t["id"])
    for c in closes:
        if c.get("stage") not in ("utterance_end", "turn_logged"):
            continue
        d = on(c.get("wall"))
        if c.get("stage") == "utterance_end" and isinstance(c.get("trailing_silence_ms"), (int, float)):
            d["waits"].append(c["trailing_silence_ms"])
        if c.get("stage") == "turn_logged" and c.get("end_reason"):
            d["end"][c["end_reason"]] = d["end"].get(c["end_reason"], 0) + 1
        if c.get("stage") == "turn_logged" and int(c.get("parts") or 1) > 1:
            d["joined"] += 1
    out = {}
    for day in sorted(days):
        d = days[day]
        w = sorted(d["waits"])
        out[day] = {"turns": d["turns"], "mid_thought": len(d["mid_thought_ids"]), "mid_thought_ids": d["mid_thought_ids"],
                    "joined": d["joined"],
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


def _bound(value: str | None, name: str, end: bool) -> str | None:
    """`--since`/`--until` as the logs' `wall` is written (`2001-03-14T10:30:00-05:00`), so it compares as text: a
    date, or a date and a time (`T` or a space between). ONE HALF-OPEN WINDOW: a turn counts from `--since` up to but
    not including `--until`, so a split at one moment counts every turn exactly once, and a turn at the split belongs
    to after (both ends inclusive counted a turn inside the split minute on both sides). A bare `--until` date is the
    start of the NEXT day, so that day is in; compared as written it dropped the whole day. A space sorts before `T`,
    so `2001-03-14 10:30` silently kept the whole morning: it is read as `T`. What is compared is the moment PARSED,
    written back zero-padded as the logs write it: `2001-03-4` parses as March 4 but, compared as written, sorted
    after `2001-03-14`. Anything else is refused, never guessed."""
    if not value:
        return None
    import datetime as _dt
    text = value.strip().replace(" ", "T", 1)
    for fmt, out in (("%Y-%m-%d", "%Y-%m-%d"), ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M"),
                     ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S")):
        try:
            moment = _dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        if end and fmt == "%Y-%m-%d":
            return (moment + _dt.timedelta(days=1)).strftime(out)
        return moment.strftime(out)
    raise ValueError(f"--{name} {value!r}: give a date (2001-03-14) or a date and time (2001-03-14T10:30)")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--sessions", default=None, help="the sessions folder (default: this checkout's)")
    ap.add_argument("--since", default=None)
    ap.add_argument("--until", default=None)
    ap.add_argument("--gap", type=float, default=GAP_S)
    a = ap.parse_args(argv)
    sessions = Path(a.sessions) if a.sessions else Path(__file__).resolve().parents[1] / "sessions"
    try:
        since, until = _bound(a.since, "since", False), _bound(a.until, "until", True)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
        return 2

    def window(d: dict) -> bool:
        wall = str(d.get("wall") or "")
        return bool(wall) and not (since and wall < since) and not (until and wall >= until)   # [since, until)
    try:
        turns = _jsonl(sessions / f"{a.session}.jsonl", lambda d: isinstance(d.get("id"), int) and window(d))
        closes = _jsonl(sessions / f"{a.session}.timing.jsonl",
                        lambda d: d.get("stage") in ("utterance_end", "turn_held", "turn_logged") and window(d))
    except OSError as exc:
        print(json.dumps({"error": f"cannot read the logs in {sessions}: {exc}"}))
        return 2
    clock = wall_clock(closes)

    def timed(t: dict[str, Any]) -> dict[str, Any]:
        start, end, run = clock.get(t["id"], (t.get("t_start"), t.get("t_end"), None))
        return {"id": t["id"], "text": t.get("raw_text") or t.get("text") or "", "t_start": start, "t_end": end,
                "run": run, "wall": t.get("wall")}
    turns = [timed(t) for t in turns]
    print(json.dumps({"gap_s": a.gap, "days": per_day(turns, closes, a.gap)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
