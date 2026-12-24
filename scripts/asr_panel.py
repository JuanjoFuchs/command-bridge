#!/usr/bin/env python
"""Several recognizers over the same kept turns of his, judged by meaning against the text he got live.

    python scripts/asr_panel.py run [--session main] [--engines cohere-nano-auto,cohere-2b-auto,parakeet-v3-int8]
                                    [--turns ID,ID ...] [--no-shadow] [--provider cpu] [--limit N]
    python scripts/asr_panel.py score <session>.asr-ab/versus.panel.jsonl <verdicts.json>

THE QUESTION: which engine to put in front of his speech once Spanish (and maybe Chinese) is in. Each engine decodes
the same kept turn audio (`<session>.turn-audio/<id>.wav`), one model in memory at a time, on the CPU by default
(the GPU holds the live voice); asr_ab.py's `heard_by` saves each engine's text clip by clip, so a stopped run loses
one clip and a rerun decodes only what is missing. The turns are the second pass's shadow turns (every turn in
`<session>.second-pass.jsonl`) plus any named with --turns (his new Spanish and mixed turns, by id).

THE YARDSTICK is the text he got live (the shadow log's `today`, else the turn log's text), never another engine: the
research rule is that a new model is tested on what the one in use gets wrong today. Per turn and engine, the words
that differ from it, and their class by cohere_judge.py's rule: no_meaning_change (fillers, forms, spellings), name,
or everyday. A turn where any engine's class is name or everyday goes on the sheet to judge.

THE VERDICTS, one per judged turn, name every reading that is RIGHT: {"<turn>": {"right": ["live", "cohere-2b-auto"],
"why": "..."}}, or {"cannot_tell": true, "why": "..."}; never a guess. Scored per engine, on the turns where it
changed the meaning: `fixes` (it right, live wrong), `breaks` (live right, it wrong), `both_wrong`, `cannot_tell`,
`unjudged`, split into name and everyday, and its decode time against the second pass's 2 s cap.

Local only: nothing is downloaded (the models load from the local cache), and every row stays in the session folder
(`<session>.asr-ab/versus.panel.jsonl`, which the server expires with his kept audio). Run it with a Python that has
torch and transformers for the Cohere engines (config.second_pass_python()); a parakeet-only run needs sherpa-onnx.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asr_ab  # noqa: E402
import cohere_judge  # noqa: E402

DEFAULT_ENGINES = ("cohere-nano-auto", "cohere-2b-auto", "parakeet-v3-int8")
CAP_S = 2.0
"""The second pass's wait for its reading (the Cohere Nano decision); a reading later than this misses the turn."""
JUDGED = ("name", "everyday")
OUTCOMES = ("fixes", "breaks", "both_right", "both_wrong", "cannot_tell", "unjudged")
"""`both_right`: the engine's words differ and the judge found both readings say what he meant; never counted as
can't tell, which is kept for a turn the evidence does not settle."""


def ops(live: str | None, heard: str | None) -> list[dict[str, str]]:
    """PURE. Every run of words the engine heard differently from the live text, in cohere_judge's shape: `parakeet`
    is the live side, `cohere` the engine's (its classify reads only those two keys)."""
    a, b = cohere_judge.words(live), cohere_judge.words(heard)
    return [{"op": op, "parakeet": " ".join(a[i1:i2]), "cohere": " ".join(b[j1:j2])}
            for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes() if op != "equal"]


def panel_row(turn: int, wall: str | None, live: str | None, heard: dict[str, dict[str, Any]],
              names: set[str]) -> dict[str, Any]:
    """PURE. One turn: the live text, each engine's text, decode time and class against the live text, and whether
    any reading looks Spanish (asr_ab's first-pass guess, which misses short and mixed turns)."""
    engines = {}
    for e, h in heard.items():
        diff = ops(live, h.get("text"))
        engines[e] = {"text": h.get("text"), "latency_s": h.get("latency_s"), "diff": diff,
                      "class": cohere_judge.classify(diff, names) if diff else "no_meaning_change"}
    texts = [live, *(h.get("text") for h in heard.values())]
    return {"turn": turn, "wall": wall, "dur": next((h.get("dur") for h in heard.values() if h.get("dur")), None),
            "live": live, "engines": engines,
            "judge": any(v["class"] in JUDGED for v in engines.values()),
            "spanish": any(asr_ab.looks_spanish(t or "") for t in texts)}


def score(rows: list[dict[str, Any]], verdicts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """PURE. Per engine and class, on the turns where that engine changed the meaning, and its decode times. A verdict
    with neither `right` nor `cannot_tell` is refused, so a typo is never read as a verdict."""
    names = sorted({e for r in rows for e in r["engines"]})
    table = {e: {c: dict.fromkeys(OUTCOMES, 0) for c in JUDGED} for e in names}
    for r in rows:
        v = verdicts.get(str(r["turn"]))
        if v is not None and "right" not in v and not v.get("cannot_tell"):
            raise ValueError(f"turn {r['turn']}: a verdict names the readings that are right, or says cannot_tell")
        right = set((v or {}).get("right") or [])
        unknown = right - set(names) - {"live"}
        if unknown:
            raise ValueError(f"turn {r['turn']}: {sorted(unknown)} is not a reading of this turn")
        for e, got in r["engines"].items():
            if got["class"] not in JUDGED:
                continue
            cell = table[e][got["class"]]
            if v is None:
                cell["unjudged"] += 1
            elif v.get("cannot_tell"):
                cell["cannot_tell"] += 1
            elif e in right and "live" not in right:
                cell["fixes"] += 1
            elif "live" in right and e not in right:
                cell["breaks"] += 1
            else:
                cell["both_right" if {e, "live"} <= right else "both_wrong"] += 1
    speed = {}
    for e in names:
        ts = sorted(r["engines"][e]["latency_s"] for r in rows if r["engines"].get(e, {}).get("latency_s") is not None)
        speed[e] = {"decoded": len(ts), "p50_s": asr_ab.pct(ts, .5), "p90_s": asr_ab.pct(ts, .9),
                    "max_s": ts[-1] if ts else None, "within_cap": sum(t <= CAP_S for t in ts)}
    return {"turns": len(rows), "to_judge": sum(r["judge"] for r in rows),
            "spanish_turns": [r["turn"] for r in rows if r["spanish"]],
            "table": table,
            "net": {e: sum(table[e][c]["fixes"] - table[e][c]["breaks"] for c in JUDGED) for e in names},
            "speed": speed, "cap_s": CAP_S}


def live_texts(shadow: list[dict[str, Any]], turns: list[dict[str, Any]]) -> dict[int, tuple[str | None, str | None]]:
    """{turn: (text he got live, wall)}: the shadow log's `today` (what the turn carried) first, else the turn log."""
    out: dict[int, tuple[str | None, str | None]] = {int(t["id"]): (t.get("text"), t.get("wall"))
                                                       for t in turns if isinstance(t.get("id"), int)}
    for s in shadow:
        if "turn" in s:
            out[int(s["turn"])] = (s.get("today", s.get("final")), s.get("wall"))
    return out


def run(sessions: Path, session: str, engines: list[str], extra: list[int], shadow_turns: bool, provider: str,
        limit: int, make: dict[str, Callable[[str], asr_ab.Decode]] | None = None,
        names_root: Path | None = None) -> dict[str, Any]:
    """`names_root`: the checkout whose hotwords-names.txt lists the names (default: the one holding `sessions`)."""
    if provider != "cpu":
        raise SystemExit("the panel runs on the CPU only: the GPU holds his live voice")
    make = make or asr_ab.ENGINES
    for e in engines:
        if e not in make:
            raise SystemExit(f"unknown engine {e}: one of {', '.join(make)}")
    set_dir = str(sessions / f"{session}.turn-audio")
    out_path = os.path.join(asr_ab.work_dir(set_dir), "versus.panel.jsonl")
    asr_ab.check_inside(set_dir, out_path)
    shadow = cohere_judge.read_jsonl(sessions / f"{session}.second-pass.jsonl")
    turns = cohere_judge.read_jsonl(sessions / f"{session}.jsonl")
    live = live_texts(shadow, turns)
    ids = sorted(({int(s["turn"]) for s in shadow if "turn" in s} if shadow_turns else set()) | set(extra))
    missing = [i for i in ids if not os.path.exists(os.path.join(set_dir, f"{i}.wav"))]
    ids = [i for i in ids if i not in missing]
    ids = ids[:limit] if limit else ids
    audio = {str(i): asr_ab.read_wav(os.path.join(set_dir, f"{i}.wav")) for i in ids}
    manifest = {i: {"id": i, "set": "regular", "dur": round(x.size / asr_ab.SR, 2)} for i, x in audio.items()}
    said = {str(i): live.get(i, (None, None))[1] or time.strftime(
        "%Y-%m-%dT%H:%M:%S%z", time.localtime(os.path.getmtime(os.path.join(set_dir, f"{i}.wav")))) for i in ids}
    heard = {e: asr_ab.heard_by(e, provider, asr_ab.work_dir(set_dir), manifest, audio, make[e], said)
             for e in engines}                       # one model in memory at a time
    lanes = sessions / f"{session}.lanes.json"
    names = cohere_judge.read_names(names_root or sessions.resolve().parent, list(json.loads(lanes.read_text(encoding="utf-8")))
                                    if lanes.exists() else [], [])
    rows = [panel_row(i, said[str(i)], live.get(i, (None, None))[0], {e: heard[e][str(i)] for e in engines}, names)
            for i in ids]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    return {"out": out_path, "turns": len(rows), "missing_audio": missing, "engines": engines, "provider": provider,
            **{k: v for k, v in score(rows, {}).items() if k != "table"}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--sessions", required=True,
                   help="the sessions folder of the checkout whose turns these are (<checkout>/sessions"
                        "); required, since a default worked out from where this file sits is wrong in a worktree")
    r.add_argument("--session", default="main")
    r.add_argument("--engines", default=",".join(DEFAULT_ENGINES), help="comma-separated: " + ", ".join(asr_ab.ENGINES))
    r.add_argument("--turns", default="", help="more turn ids, comma-separated (his new Spanish and mixed turns)")
    r.add_argument("--no-shadow", action="store_true", help="only the --turns, not the shadow log's turns")
    r.add_argument("--provider", default="cpu", choices=("cpu",), help="cpu only: the GPU holds the live voice")
    r.add_argument("--limit", type=int, default=0, help="the first N turns only (a smoke run)")
    s = sub.add_parser("score")
    s.add_argument("panel")
    s.add_argument("verdicts", help='JSON: {"<turn>": {"right": [readings], "why"} or {"cannot_tell": true, "why"}}')
    a = ap.parse_args(argv)
    if a.cmd == "run":
        out = run(Path(a.sessions), a.session, [e.strip() for e in a.engines.split(",") if e.strip()],
                  [int(t) for t in a.turns.split(",") if t.strip()], not a.no_shadow, a.provider, a.limit)
    else:
        out = score(cohere_judge.read_jsonl(Path(a.panel)), json.loads(Path(a.verdicts).read_text(encoding="utf-8")))
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
