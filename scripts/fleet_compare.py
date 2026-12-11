"""TNI spec 005 AC8: for N minutes live, the board built from the gatherer beside the board built by fleet.py's parser.

JJ: "I would like all the functionality that enables Command Bridge around visualizing what each agent
and sub-agent is doing ... Everything from the session logs without the need for a hook."

**What it proves.** Every sample reads the live gatherer's `/entities`, builds the board from it exactly as the server's
`fleet.cached_board` does (`gatherer_board.build_board`, one row per registry record, sub-agents included), then reads
the same window of the live session logs with fleet.py (sub-agent transcripts included) and compares every lane
strictly (`board_compare`): files, commands with their latest runs, counts, the last commit, and each sub-agent's own
totals. Spec 005's three named differences are taken out of fleet.py's reading and counted on each line, never waved
through: a call counted once (`api-request-blob` copies), a quoted word never a program, and the 6 MB tail cap (the
comparison reads each log from the window's first record and says how many bytes the board's tail misses). Anything
touched within 3 s of the document's time is in flight and not compared. Each lane of each sample is a line in
`--out`, with the entries it compared. The run FAILS when any lane of any sample `differs`, when the registry has no
records, or when a sample compared nothing (a lane that compared nothing is `empty`, never `equal`).

**Real:** the live gatherer (only read, `GET /entities`), the live fleet registry (only read) and the live session logs
(only read). Starts no server; never touches the live Command Bridge on 8765.

    python scripts/fleet_compare.py --registry <fleet registry panes dir> [--minutes 10] [--every 55]
                                    [--gatherer http://127.0.0.1:8792] [--out <compare.jsonl>]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="TNI spec 005 AC8: the gatherer's board beside fleet.py's, live")
    ap.add_argument("--registry", required=True, help="the fleet registry's panes directory (read only)")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--every", type=float, default=55.0, help="seconds between samples (11 in 10 minutes)")
    ap.add_argument("--gatherer", default="http://127.0.0.1:8792")
    ap.add_argument("--out", default=os.path.join(tempfile.gettempdir(), "cb-fleet-compare.jsonl"))
    a = ap.parse_args(argv)

    scratch = tempfile.mkdtemp(prefix="cb-compare-")
    os.environ.update(COMMAND_BRIDGE_FLEET_REGISTRY=a.registry, COMMAND_BRIDGE_GATHERER_URL=a.gatherer,
                      COMMAND_BRIDGE_DIR=scratch, COMMAND_BRIDGE_ENV_FILE=os.path.join(scratch, "no.env"))
    from command_bridge import board_compare, config

    if not os.path.isdir(a.registry) or not any(f.endswith(".json") for f in os.listdir(a.registry)):
        print(f"FAIL  no registry records in {a.registry}: nothing to compare")
        return 1
    end = time.time() + a.minutes * 60
    samples, differing, hollow = 0, 0, 0
    while True:
        s = board_compare.run_once()
        samples += 1
        lines = [json.loads(x) for x in open(config.fleet_compare_log(), encoding="utf-8")]
        mine = [ln for ln in lines if not ln.get("summary") and ln["t"] == s["t"]]
        with open(a.out, "a", encoding="utf-8") as fh:
            for ln in mine + [s]:
                fh.write(json.dumps(ln) + "\n")
        allowed = {k: sum(int(ln["allowed"][k]) for ln in mine)
                   for k in ("double_count", "quoted_names", "tail_cap_bytes")}
        print(f"sample {samples}  seq {s['seq']}  registry {s['registry']}  lanes {s['lanes']}  equal {s['equal']}  "
              f"differs {s['differs']}  empty {s['empty']}  entries compared {s['compared']}  read {s['read_s']} s  "
              f"named differences taken out {allowed}", flush=True)
        if not s["lanes"] or not s["compared"]:
            hollow += 1
            print("   NOTHING COMPARED: a wrong --registry, or a gatherer with nothing in its window", flush=True)
        for ln in mine:
            mark = {"differs": "DIFFERS", "equal": "equal  ", "empty": "empty  "}[ln["verdict"]]
            print(f"   {mark} {ln['lane']}: {ln['compared']} compared, {ln['in_flight']} in flight, "
                  f"{ln['subagents']} sub-agents" + (f", {ln['n_diffs']} differences, first {ln['diffs'][:3]}"
                                                      if ln["verdict"] == "differs" else ""), flush=True)
            differing += ln["verdict"] == "differs"
        if time.time() + a.every > end:
            break
        time.sleep(max(0.0, a.every - s["read_s"]))
    ok = not differing and not hollow
    print(f"{'PASS' if ok else 'FAIL'}  {samples} samples, {differing} lane-samples differ, {hollow} compared nothing; "
          f"log {a.out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
