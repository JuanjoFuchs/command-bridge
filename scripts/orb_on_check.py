"""Did the clips held while he was away play the moment he turned the orb on, already prepared? Read after the fact.

    python scripts/orb_on_check.py [--session main] [--at <YYYY-MM-DDTHH:MM[:SS]>] [--log <timing.jsonl>]

The orb-on is the first `channel` stamp that opens it (open true, was_open false) at or after --at, or the last one in
the log. The clips HELD at that moment are those stamped `lane_held` or `undelivered_queued` (or named by
`undelivered_restored`) before it and not yet sent, retracted, dropped or played. After it, the check reads:

- SENT AT ONCE: every held clip has a `clip_sent` after the orb, and before his first `utterance_end` after it, so
  nothing waited for him to speak;
- PREPARED AHEAD: no `synthesized` or `synthesized_all` stamp between the orb and the last of those sends;
- HEARD: each sent clip has a `played` receipt after its send;
- OLDEST FIRST: the sends come in the order the clips were held.

Edits while held (`clip_edited`) are listed, and the gap from the orb to each send is given in seconds. The log is
read in its own order (one server writes it), on the wall clock for the gaps. Only the stamps this reads are parsed,
so a log of a few hundred MB is read in seconds.

Exit 0 when every check passes, 1 when one fails or nothing was held, 2 when the log can't be read or holds no orb-on.
Reads the timing log only: no server, no model, nothing written."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from typing import Any

STAGES = ("startup_done", "channel", "lane_held", "undelivered_queued", "undelivered_restored", "clip_sent", "clip_retracted",
          "clip_dropped", "played", "clip_edited", "synthesized", "synthesized_all", "utterance_end")
_STAGE = re.compile(r'"stage"\s*:\s*"(' + "|".join(STAGES) + r')"')


def rows_of(path: str) -> list[dict[str, Any]]:
    """The stamps this check reads, in the log's order."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not _STAGE.search(line):
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("stage") in STAGES:
                out.append(r)
    return out


def wall(r: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(r.get("wall"))).timestamp()
    except ValueError:
        return 0.0


def opens(r: dict[str, Any]) -> bool:
    return r.get("stage") == "channel" and r.get("open") is True and r.get("was_open") is False


def restored_ids(r: dict[str, Any]) -> list[str]:
    """The clip ids a restore names: a map {lane: [clips]} as the server writes it, or a plain list."""
    ids = r.get("ids") or ()
    if isinstance(ids, dict):
        return [str(c) for clips in ids.values() for c in (clips or ())]
    return [str(c) for c in ids]


def boot_start(rows: list[dict[str, Any]], k: int) -> int:
    """Where the server run holding row k began: its restore if it had one, else its startup_done; 0 with no boot
    in the log. A held clip lives in the server's memory, so one stamped in an earlier run is not held now unless
    this run's restore names it again."""
    boots = [i for i in range(k) if rows[i]["stage"] == "startup_done"]
    if not boots:
        return 0
    b = boots[-1]
    prev = boots[-2] if len(boots) > 1 else -1
    sid = rows[b].get("server_boot")
    for i in range(b - 1, prev, -1):
        r = rows[i]
        if r["stage"] == "undelivered_restored" and r.get("server_boot") in (None, sid):
            return i
    return b


def check(rows: list[dict[str, Any]], at: float | None = None) -> dict[str, Any]:
    """The verdict for one orb-on: `at` (epoch seconds) picks the first opening at or after it, else the last one."""
    orbs = [i for i, r in enumerate(rows) if opens(r) and (at is None or wall(r) >= at)]
    if not orbs:
        return {"ok": False, "code": "no_orb_on", "error": "no channel opening in the log" + (" after --at" if at else "")}
    k = orbs[0] if at is not None else orbs[-1]
    orb = rows[k]

    start = boot_start(rows, k)
    held: dict[str, int] = {}                               # clip id -> where it was held (its order)
    edited: set[str] = set()
    for i, r in enumerate(rows[:k]):
        if i < start:
            continue
        s = r["stage"]
        if s in ("lane_held", "undelivered_queued") and r.get("clip"):
            held.setdefault(str(r["clip"]), i)
        elif s == "undelivered_restored":
            for c in restored_ids(r):
                held.setdefault(c, i)
        elif s == "clip_sent" and r.get("id"):
            held.pop(str(r["id"]), None)
        elif s in ("clip_dropped", "played") and r.get("clip"):
            held.pop(str(r["clip"]), None)
        elif s == "clip_retracted":
            for c in r.get("clips") or ():
                held.pop(str(c), None)
        elif s == "clip_edited" and r.get("clip"):
            edited.add(str(r["clip"]))

    after = rows[k + 1:]
    spoke = next((j for j, r in enumerate(after) if r["stage"] == "utterance_end"), None)
    sent = {}
    for j, r in enumerate(after):
        if r["stage"] == "clip_sent" and str(r.get("id")) in held and str(r.get("id")) not in sent:
            sent[str(r["id"])] = j
    heard = {str(r.get("clip")) for r in after if r["stage"] == "played" and r.get("clip")}
    last = max(sent.values()) if sent else None
    synth = [r for r in after[: (last or 0) + 1] if r["stage"] in ("synthesized", "synthesized_all")] if sent else []
    order_held = sorted(held, key=lambda c: held[c])
    order_sent = sorted(sent, key=lambda c: sent[c])

    unsent = [c for c in order_held if c not in sent]
    waited = [c for c in order_sent if spoke is not None and sent[c] > spoke]
    unheard = [c for c in order_sent if c not in heard]
    fails = []
    if not held:
        fails.append("nothing was held when the orb came on")
    if unsent:
        fails.append(f"never sent: {unsent}")
    if waited:
        fails.append(f"sent only after he spoke: {waited}")
    if synth:
        fails.append(f"{len(synth)} synthesis stamp(s) between the orb and the last send: not prepared ahead")
    if unheard:
        fails.append(f"no played receipt: {unheard}")
    if order_sent != [c for c in order_held if c in sent]:
        fails.append(f"not oldest first: held {order_held}, sent {order_sent}")
    t0 = wall(orb)
    return {"ok": not fails, "orb_on": orb.get("wall"), "held": order_held, "edited_while_held": sorted(edited & set(held)),
            "gaps_s": {c: round(wall(after[sent[c]]) - t0, 3) for c in order_sent}, "he_spoke_after_s":
            round(wall(after[spoke]) - t0, 3) if spoke is not None else None, "fails": fails}


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--at", default=None, help="the first orb-on at or after this local time (default: the last one)")
    ap.add_argument("--log", default=None, help="a timing log (default: the session's)")
    a = ap.parse_args()
    if a.log:
        path = a.log
    else:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from command_bridge import config
        path = os.path.join(config.session_dir(), f"{a.session}.timing.jsonl")
    try:
        rows = rows_of(path)
    except OSError as e:
        print(json.dumps({"ok": False, "code": "no_log", "error": str(e)}))
        sys.exit(2)
    at = datetime.fromisoformat(a.at).astimezone().timestamp() if a.at else None
    out = check(rows, at)
    print(json.dumps(out, indent=1))
    sys.exit(0 if out.get("ok") else (2 if out.get("code") == "no_orb_on" else 1))


if __name__ == "__main__":
    main()
