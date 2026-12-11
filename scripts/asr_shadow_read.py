"""Read the shadow re-decode's day: did decoding a turn WHOLE ever find words its pieces lost?

    python scripts/asr_shadow_read.py [--session main | --log <timing log>] [--since 2026-12-04T18:00] [--until ...]
                                      [--json]

COMMAND_BRIDGE_ASR_SHADOW=1 makes the server decode again, whole, every logged turn that had an empty piece of
ASR_EMPTY_PIECE_STAMP_S or more, and stamp `asr_shadow` in the timing log with word counts only (`pieces_words`,
`whole_words`, `decode_ms`, `waited_ms`), or `skipped` (busy, stall). This reads those stamps in a window and answers
the question the whole-turn fallback (692b863) asks: on how many turns would it have found words, how many, and at what
decode cost. It reads the timing log only, never his words, and needs no server.

Exit 0 always when the log is readable (it reports, it does not judge); 2 when the log can't be read."""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def summarize(stamps: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """PURE. The `asr_shadow` stamps of a window -> what the whole decode found against the pieces."""
    decoded, skipped = [], {}
    for s in stamps:
        if s.get("skipped"):
            skipped[s["skipped"]] = skipped.get(s["skipped"], 0) + 1
        elif isinstance(s.get("whole_words"), int) and isinstance(s.get("pieces_words"), int):
            decoded.append(s)
    gains = [s["whole_words"] - s["pieces_words"] for s in decoded]
    found = [s for s, g in zip(decoded, gains, strict=False) if g > 0]
    ms = [s.get("decode_ms") for s in decoded if isinstance(s.get("decode_ms"), (int, float))]
    return {
        "turns": len(decoded) + sum(skipped.values()),
        "decoded": len(decoded),
        "skipped": skipped,
        "found_words_on": len(found),
        "words_found": sum(g for g in gains if g > 0),
        "lost_words_on": sum(1 for g in gains if g < 0),
        "decode_ms_median": statistics.median(ms) if ms else None,
        "decode_ms_max": max(ms) if ms else None,
        "found_turns": [{"turn": s.get("turn"), "pieces_words": s["pieces_words"], "whole_words": s["whole_words"],
                         "at": s.get("wall")} for s in found],
    }


def read_stamps(path: Path, since: str | None, until: str | None) -> list[dict[str, Any]]:
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"asr_shadow"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            wall = str(d.get("wall") or "")
            if d.get("stage") != "asr_shadow" or (since and wall < since) or (until and wall > until):
                continue
            out.append(d)
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--since", default=None, help="ISO local time, e.g. 2026-12-04T18:00")
    ap.add_argument("--until", default=None)
    ap.add_argument("--log", default=None, help="a timing log file, instead of the session's in this checkout")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.log:
        path = Path(a.log)
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # this checkout's package, from any cwd
        from command_bridge import timing
        path = Path(timing.path(a.session))
    try:
        stamps = read_stamps(path, a.since, a.until)
    except OSError as exc:
        print(json.dumps({"error": f"cannot read {path}: {exc}"}))
        return 2
    out = summarize(stamps)
    if a.json:
        print(json.dumps(out, indent=1))
    else:
        print(f"{out['turns']} shadow turns: {out['decoded']} decoded, skipped {out['skipped'] or 'none'}; "
              f"the whole decode found words on {out['found_words_on']} ({out['words_found']} words), lost words on "
              f"{out['lost_words_on']}; decode median {out['decode_ms_median']} ms, max {out['decode_ms_max']} ms")
        for t in out["found_turns"]:
            print(f"  turn {t['turn']}: pieces {t['pieces_words']} words, whole {t['whole_words']}  ({t['at']})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
