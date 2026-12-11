#!/usr/bin/env python
"""The 6 h memory proof on one boot: does the server's memory level off, or keep climbing?

    python scripts/memproof.py [--session main] [--boot <id>] [--h0 <vmscan.json> --h6 <vmscan.json>]

Read-only, one JSON object. From the timing log's stamps for the boot (the newest `server_boot` by default):
  baseline   the first `proc_memory` row after the recognizer's first use (his first speech, when it loads ~3.3 GiB
             private and ~3.2 GiB GPU at once); before it there is no baseline and the proof has not started
  line       the pass line, baseline private + PASS_GROWTH_MIB
  rows       how many rows since the baseline, the hours they span, the latest, the highest, and the last hour's slope
  recycles   each `gpu_recycled` on the boot after the baseline, with the private memory in the rows either side of it
  verdict    "not_started" (no baseline), "fail" (a row at or over the line, or the server's own GPU grown by the
             line's margin), "running" (under it, short of PROOF_H), "pass" (PROOF_H or more, every row under the line,
             the server's own GPU under its line), "pass_gpu_unmeasured" (the same, but the GPU rule could not be
             read: no own GPU readings in the log and no scans, or scans of two different processes; never reported
             as a plain pass), "pass_gpu_partly_measured" (the same with own readings that start late, more than
             one row after the baseline: the span before them is unmeasured)
  gpu        the GPU side: the whole GPU's used memory (nvidia-smi, every process) at the baseline, latest and
             highest, and each step of GPU_STEP_MIB or more between two readings with the server's private change
             beside it (a step across rows with no reading is listed with `across_gap`); and the GPU rule
The GPU rule reads the server's OWN dedicated GPU. From the log first: each `proc_memory` row's `gpu_own_mib` (read
in process since gpu-own-recycle), its base the first own reading after the baseline, failing when any row reaches
base + PASS_GROWTH_MIB (`source: "log"`). A boot with no own readings falls back to --h0 and --h6 (two
`scripts/vmscan.py --server` outputs, the scans at the start and the end: their private commit and dedicated GPU,
and the change between them), failing when that grew by PASS_GROWTH_MIB or more. With neither, "unmeasured".

Why the GPU rule reads the server's own GPU and not the log's `gpu_used_mib`: that number is the whole GPU. On one
boot measured it rose 1,894 MiB between 09:56 and 09:57 while the server's private memory moved 7 MiB; Windows charges
a process's GPU memory to its commit, so the server's own GPU moves its private memory with it, and that step was
another program's. A rule on the whole GPU would fail the server for it.
The steps keep the private change beside each GPU step so a reader can see which moved together.

Why a tool: the first read of this proof was a script in another agent's scratchpad (memcheck.py), which went with it,
so the h6 read would have been rebuilt by hand (vela).
"""
from __future__ import annotations

import argparse
import json
import os
from collections.abc import Iterable
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = os.path.join(os.path.dirname(ROOT), "command-bridge")

# The growth that fails the proof: the same 2 GB the server recycles the voice's GPU pool at
# (config.GPU_RECYCLE_GROWTH_MIB_DEFAULT), so a run that never needed a recycle passes, and one whose recycles don't
# bring private memory back under it fails.
PASS_GROWTH_MIB = 2048
# How long the run must hold under the line to pass (the measured run planned: 6 h or more, orb on).
PROOF_H = 6.0
# The smallest whole-GPU change between two rows that is listed as a step. One decode or clip moves the pools by tens
# of MiB; the steps that mattered on boot d54 were 332 to 1,894 MiB.
GPU_STEP_MIB = 300


def boot_stamps(lines: Iterable[str], boot: str | None = None) -> tuple[str | None, list[dict]]:
    """The boot's stamps, in order: the one named, or the newest `server_boot` in the log."""
    rows = []
    for line in lines:
        if '"server_boot"' not in line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    if not rows:
        return None, []
    boot = boot or rows[-1].get("server_boot")
    return boot, [r for r in rows if r.get("server_boot") == boot]


def recognizer_first_use(stamps: list[dict]) -> dict | None:
    """The boot's `engine_loaded` asr first_use stamp: his first speech, when the recognizer loads."""
    return next((s for s in stamps if s.get("stage") == "engine_loaded" and s.get("engine") == "asr"
                 and s.get("phase") == "first_use"), None)


def baseline(stamps: list[dict]) -> tuple[dict | None, dict | None]:
    """(the recognizer's first use, the first `proc_memory` row at or after it). Either is None until it exists: no row
    before the recognizer loads is ever the baseline, since its load would then read as growth. Ordered by the boot's
    monotonic clock, as everything after it is: a wall time has whole milliseconds, so a row stamped in the same
    millisecond just before the load would read as after it (mizar)."""
    asr = recognizer_first_use(stamps)
    if asr is None:
        return None, None
    return asr, next((s for s in stamps if s.get("stage") == "proc_memory"
                      and float(s.get("mono", 0)) >= float(asr.get("mono", 0))), None)


def _hours(a: dict, b: dict) -> float:
    """Hours between two stamps of one boot, from their monotonic clock."""
    return (float(b.get("mono", 0)) - float(a.get("mono", 0))) / 3600


def _mib(r: dict) -> int:
    return round(float(r.get("private_mb", 0)))


def _priv(r: dict | None) -> int | None:
    return None if r is None else _mib(r)


def _brief(r: dict | None) -> dict | None:
    return None if r is None else {"wall": r.get("wall"), "private_mib": _priv(r), "gpu_used_mib": r.get("gpu_used_mib")}


def gpu_steps(rows: list[dict]) -> list[dict]:
    """Each change of GPU_STEP_MIB or more in the whole GPU between two readings in a row, with the server's private
    change over the same span. A row with no GPU reading is BRIDGED, not a break: the step from the reading before it to
    the one after is listed with `across_gap` true and `rows_without_gpu` (dropped, a run's biggest move could vanish
    because one row in the middle had no reading)."""
    out = []
    prev, missing = None, 0
    for r in rows:
        g = r.get("gpu_used_mib")
        if g is None:
            # (rows before the first reading count here too, but the first reading resets the count before any step is
            # taken, so they never mark one: a pre-read found the old `prev` guard on this changed
            # nothing, and test_rows_with_no_gpu_reading_before_the_first_one_are_no_gap pins the behaviour)
            missing += 1
            continue
        if prev is not None and abs(g - prev["gpu_used_mib"]) >= GPU_STEP_MIB:
            out.append({"from": prev.get("wall"), "to": r.get("wall"), "gpu_change_mib": g - prev["gpu_used_mib"],
                        "private_change_mib": _mib(r) - _mib(prev), "across_gap": missing > 0,
                        **({"rows_without_gpu": missing} if missing else {})})
        prev, missing = r, 0
    return out


def gpu_rule(scans: dict | None, rows: list[dict] | None = None) -> dict[str, Any]:
    """The GPU rule on the server's own dedicated GPU: fail at PASS_GROWTH_MIB or more of growth.

    From the LOG first (fix 3): since gpu-own-recycle every `proc_memory` row carries `gpu_own_mib`,
    the server's own GPU read in process, so the rule needs no vmscan pair. Its base is the first own reading since the
    baseline (the counter opens on its own thread at boot, so the baseline row itself may have none), and any later row
    at or over base + PASS_GROWTH_MIB fails, as a private row over the line does. A boot with no own readings (an older
    server) falls back to the scan pair."""
    own = [r for r in (rows or []) if r.get("gpu_own_mib") is not None]
    if own:
        base, line = own[0], own[0]["gpu_own_mib"] + PASS_GROWTH_MIB
        top = max(own, key=lambda r: r["gpu_own_mib"])
        over = [r for r in own if r["gpu_own_mib"] >= line]
        out = {"source": "log", "base_mib": base["gpu_own_mib"], "base_wall": base.get("wall"),
               "latest_mib": own[-1]["gpu_own_mib"], "highest_mib": top["gpu_own_mib"],
               "change_mib": own[-1]["gpu_own_mib"] - base["gpu_own_mib"], "readings": len(own)}
        # A LATE BASE SAYS SO: rows since the baseline with no own reading before the
        # first one are a span nobody measured; under the line after it is not under the line for the whole run.
        lead = rows.index(base) if rows and base in rows else 0
        late = ""
        # MORE THAN ONE TICK: the counter opens on its own thread at boot (gpu_own.warm), so the
        # baseline row can miss it on any boot; one row without a reading is that, not a late base.
        if lead > 1:
            hours = round(_hours((rows or [])[0], base), 2)
            out["late"] = {"rows_unmeasured": lead, "hours": hours, "from": (rows or [])[0].get("wall"),
                           "to": base.get("wall")}
            late = f"; its base is late: the first own reading came at {base.get('wall')}, {hours} h before it unmeasured"
        if over:
            return {**out, "verdict": "fail",
                    "detail": f"the server's own GPU reached {over[0]['gpu_own_mib']} MiB at {over[0].get('wall')}, "
                              f"{over[0]['gpu_own_mib'] - base['gpu_own_mib']} over its {base['gpu_own_mib']} MiB base, "
                              f"at or over {PASS_GROWTH_MIB}{late}"}
        return {**out, "verdict": "under",
                "detail": f"the server's own GPU peaked {top['gpu_own_mib'] - base['gpu_own_mib']} MiB over its "
                          f"{base['gpu_own_mib']} MiB base, under {PASS_GROWTH_MIB}{late}"}
    if scans is None:
        return {"verdict": "unmeasured", "detail": "no --h0/--h6 scans: the log has only the whole GPU"}
    if not scans.get("same_process"):
        return {"verdict": "unmeasured", "detail": "the two scans are of different processes"}
    change = scans.get("gpu_dedicated_change_mib")
    if change is None:
        return {"verdict": "unmeasured", "detail": "a scan has no dedicated GPU reading"}
    if change >= PASS_GROWTH_MIB:
        return {"verdict": "fail", "change_mib": change,
                "detail": f"the server's own GPU grew {change} MiB, at or over {PASS_GROWTH_MIB}"}
    return {"verdict": "under", "change_mib": change,
            "detail": f"the server's own GPU grew {change} MiB, under {PASS_GROWTH_MIB}"}


def proof(boot: str | None, stamps: list[dict], scans: dict | None = None) -> dict[str, Any]:
    """The proof's read of one boot, with the scan pair (`scan_pair`) when there is one. PURE: the caller reads the
    log and the scans."""
    asr, base = baseline(stamps)
    out: dict[str, Any] = {"boot": boot, "recognizer_first_use": asr.get("wall") if asr else None,
                           "baseline": _brief(base)}
    if scans is not None:
        out["scans"] = scans
    if base is None:
        out["verdict"] = "not_started"
        out["detail"] = ("no recognizer first use on this boot (he has not spoken)" if asr is None
                         else "no proc_memory row after the recognizer's first use yet")
        return out
    line = _mib(base) + PASS_GROWTH_MIB
    since = [s for s in stamps if s.get("stage") == "proc_memory" and float(s.get("mono", 0)) >= float(base.get("mono", 0))]
    last, top = since[-1], max(since, key=lambda r: float(r.get("private_mb", 0)))
    hours = _hours(base, last)
    hour_ago = [r for r in since if _hours(r, last) <= 1.0]
    slope = None
    if len(hour_ago) >= 2 and _hours(hour_ago[0], last) > 0:
        slope = round((float(last["private_mb"]) - float(hour_ago[0]["private_mb"])) / _hours(hour_ago[0], last))
    recycles = []
    for g in (s for s in stamps if s.get("stage") == "gpu_recycled" and float(s.get("mono", 0)) >= float(base.get("mono", 0))):
        before = [r for r in since if float(r.get("mono", 0)) <= float(g.get("mono", 0))]
        after = [r for r in since if float(r.get("mono", 0)) > float(g.get("mono", 0))]
        recycles.append({"wall": g.get("wall"), "why": g.get("why"), "gpu_before_mib": g.get("before_mib"),
                         "gpu_after_mib": g.get("after_mib"),
                         "private_before_mib": _priv(before[-1] if before else None),
                         "private_after_mib": _priv(after[0] if after else None)})
    over = [r for r in since if _mib(r) >= line]
    gpu_rows = [r for r in since if r.get("gpu_used_mib") is not None]
    rule = gpu_rule(scans, since)
    out.update({"line_mib": line, "rows": len(since), "hours": round(hours, 2), "latest": _brief(last),
                "highest": _brief(top), "growth_mib": _mib(last) - _mib(base),
                "slope_last_hour_mib_per_h": slope, "recycles": recycles,
                "gpu": {"whole_baseline_mib": base.get("gpu_used_mib"),
                        "whole_latest_mib": last.get("gpu_used_mib"),
                        "whole_highest_mib": max((r["gpu_used_mib"] for r in gpu_rows), default=None),
                        "steps": gpu_steps(since), "rule": rule}})
    if over:
        out["verdict"], out["detail"] = "fail", f"{len(over)} row(s) at or over the {line} MiB line, first at {over[0].get('wall')}"
    elif rule["verdict"] == "fail":
        out["verdict"], out["detail"] = "fail", rule["detail"]
    elif hours >= PROOF_H and rule["verdict"] == "unmeasured":
        # NEVER A PLAIN PASS WITH THE GPU UNMEASURED: the top line is what a reader
        # takes, so it carries the gap itself rather than leaving it in gpu.rule.
        out["verdict"], out["detail"] = "pass_gpu_unmeasured", (
            f"{round(hours, 2)} h under the {line} MiB line, highest {_mib(top)} MiB; GPU unmeasured: {rule['detail']}")
    elif hours >= PROOF_H and rule.get("late"):
        # A LATE BASE REACHES THE TOP LINE TOO, as an unmeasured GPU does: the span before it was not
        # measured, so the run is not a plain pass.
        out["verdict"], out["detail"] = "pass_gpu_partly_measured", (
            f"{round(hours, 2)} h under the {line} MiB line, highest {_mib(top)} MiB; GPU partly measured: "
            f"{rule['detail']}")
    elif hours >= PROOF_H:
        out["verdict"], out["detail"] = "pass", f"{round(hours, 2)} h under the {line} MiB line, highest {_mib(top)} MiB"
    else:
        out["verdict"], out["detail"] = "running", f"{round(hours, 2)} of {PROOF_H:g} h, under the {line} MiB line so far"
    return out


def scan_pair(h0: dict, h6: dict) -> dict[str, Any]:
    """Two vmscan outputs, the start and the end: private commit and dedicated GPU, and their change."""
    def take(s: dict) -> dict:
        return {"private_commit_mib": (s.get("totals_mib") or {}).get("private_commit"),
                "gpu_dedicated_mib": (s.get("gpu_mib") or {}).get("dedicated"), "pid": s.get("pid")}
    a, b = take(h0), take(h6)
    def change(k: str) -> int | None:
        return None if a[k] is None or b[k] is None else b[k] - a[k]
    return {"h0": a, "h6": b, "same_process": a["pid"] == b["pid"],
            "private_commit_change_mib": change("private_commit_mib"), "gpu_dedicated_change_mib": change("gpu_dedicated_mib")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--sessions", default=os.path.join(LIVE, "sessions"))
    ap.add_argument("--boot", default=None, help="a server_boot id (the newest by default)")
    ap.add_argument("--h0", default=None, help="scripts/vmscan.py --server output at the start")
    ap.add_argument("--h6", default=None, help="scripts/vmscan.py --server output at the end")
    a = ap.parse_args(argv)
    if bool(a.h0) != bool(a.h6):
        ap.error("--h0 and --h6 go together")
    with open(os.path.join(a.sessions, f"{a.session}.timing.jsonl"), encoding="utf-8", errors="replace") as f:
        boot, stamps = boot_stamps(f, a.boot)
    scans = None
    if a.h0:
        with open(a.h0, encoding="utf-8") as f0, open(a.h6, encoding="utf-8") as f6:
            scans = scan_pair(json.load(f0), json.load(f6))
    out = proof(boot, stamps, scans)
    print(json.dumps(out, indent=1))
    return 1 if out["verdict"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
