"""A Cohere-final trial (COMMAND_BRIDGE_FINAL_ASR=cohere-nano or cohere-2b), read from disk: no server, nothing reset.

    python scripts/final_asr_trial.py [--session main] [--sessions <dir>] [--since 2026-01-05T00:00] [--until ...]

The status counters reset at every restart, so the trial is read from what the server writes as it goes:
- `<session>.timing.jsonl`, one `final_read` row per turn: the engine, the turn's length, how long the turn waited for
  Cohere (`waited_s`), and the `fallback` reason when Cohere missed and parakeet's text was used;
- `<session>.jsonl`, the turn records: a turn Cohere wrote keeps `readings` {preview, final, parakeet}.

Prints one JSON object with no words of his in it: turns read, waits (p50, p90, max) overall and by turn length,
fallbacks by reason, and of the turns Cohere wrote, how many it heard differently from the live words he saw (a
bracket, by the bracket rule: never punctuation, case, fillers or number forms) and from parakeet's own final.
`--words` also writes each differing turn's changed words to `<session>.final-asr-trial.jsonl` in the sessions folder,
the one place his words go; the file is rewritten on each run. Nothing leaves this machine.
"""
from __future__ import annotations

import argparse
import collections
import difflib
import json
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from command_bridge import brackets  # noqa: E402  (after sys.path)

LENGTHS = ((0, 5), (5, 10), (10, 20), (20, 10_000))


def pct(xs: list[float], q: float) -> float | None:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None


def times(xs: list[float]) -> dict[str, Any]:
    return {"n": len(xs), "p50": pct(xs, .5), "p90": pct(xs, .9), "max": round(max(xs), 2) if xs else None}


def rows(path: str, since: str | None, until: str | None) -> list[dict[str, Any]]:
    """The JSON rows of a file inside the window (by `wall`); a line cut short is skipped, a missing file is none."""
    out = []
    try:
        fh = open(path, encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            wall = str(r.get("wall") or "")
            if isinstance(r, dict) and not (since and wall < since) and not (until and wall >= until):
                out.append(r)
    return out


def changed_words(a: str, b: str) -> list[dict[str, str]]:
    """PURE. Where `b` heard other words than `a`, each {a, b}, by the bracket rule's own test of a word change."""
    if not brackets.bracket(a, b)[1]:
        return []
    wa, wb = a.split(), b.split()
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=[w.lower().strip(".,?!") for w in wa],
                                                       b=[w.lower().strip(".,?!") for w in wb],
                                                       autojunk=False).get_opcodes():
        if op != "equal":
            out.append({"a": " ".join(wa[i1:i2]), "b": " ".join(wb[j1:j2])})
    return out


def summarize(timing_rows: list[dict[str, Any]], turns: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict]]:
    """PURE. The trial's numbers, and the per-turn word changes (his words, for the file only)."""
    reads = [r for r in timing_rows if r.get("stage") == "final_read"]
    waits = [float(r["waited_s"]) for r in reads if isinstance(r.get("waited_s"), (int, float)) and not r.get("fallback")]
    by_len: dict[str, list[float]] = {}
    for r in reads:
        if r.get("fallback") or not isinstance(r.get("waited_s"), (int, float)):
            continue
        a = float(r.get("audio_s") or 0)
        for lo, hi in LENGTHS:
            if lo <= a < hi:
                by_len.setdefault(f"{lo}-{hi if hi < 10_000 else ''}s", []).append(float(r["waited_s"]))
    fallbacks = collections.Counter(str(r["fallback"]) for r in reads if r.get("fallback"))
    cohere_turns = [t for t in turns if isinstance(t.get("readings"), dict) and "parakeet" in t["readings"]]
    detail, vs_live, vs_parakeet, words_live = [], 0, 0, 0
    for t in cohere_turns:
        rd = t["readings"]
        final, live, parakeet = rd.get("final") or "", rd.get("preview") or "", rd.get("parakeet") or ""
        cl = changed_words(live, final) if live else []
        cp = changed_words(parakeet, final) if parakeet else []
        vs_live += bool(cl)
        vs_parakeet += bool(cp)
        words_live += len(cl)
        if cl or cp:
            detail.append({"turn": t.get("id"), "wall": t.get("wall"), "live_to_cohere": cl, "parakeet_to_cohere": cp})
    engines = collections.Counter(str(r.get("engine")) for r in reads)
    return {"engines": dict(engines), "turns_read": len(reads), "cohere_wrote": len(reads) - sum(fallbacks.values()),
            "fallbacks": dict(fallbacks), "waited_s": times(waits),
            "waited_s_by_length": {k: times(v) for k, v in sorted(by_len.items())},
            "turns_with_both_readings": len(cohere_turns),
            "cohere_differs_from_live": vs_live, "changes_from_live": words_live,
            "cohere_differs_from_parakeet": vs_parakeet}, detail


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--sessions", default=os.environ.get("COMMAND_BRIDGE_DIR") or os.path.join(
        os.path.expanduser("~"), ".local", "share", "command-bridge", "sessions"))
    ap.add_argument("--since", default=None, help="ISO time, e.g. 2026-01-05T00:00")
    ap.add_argument("--until", default=None)
    ap.add_argument("--words", action="store_true", help="write the changed words to the sessions folder")
    a = ap.parse_args(argv)
    timing_rows = rows(os.path.join(a.sessions, f"{a.session}.timing.jsonl"), a.since, a.until)
    turns = rows(os.path.join(a.sessions, f"{a.session}.jsonl"), a.since, a.until)
    summary, detail = summarize(timing_rows, turns)
    if a.words:
        out = os.path.join(a.sessions, f"{a.session}.final-asr-trial.jsonl")
        with open(out, "w", encoding="utf-8") as fh:
            for d in detail:
                fh.write(json.dumps(d, ensure_ascii=False) + "\n")
        summary["words_file"] = out
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
