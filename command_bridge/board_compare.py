"""command_bridge.board_compare — the board from the gatherer beside the board from fleet.py's parser (TNI spec 005 AC8).

Stage 2 of spec 005 ("migrate") moves the repo canvas, the cards and the dots onto the gatherer's `/entities`, with
fleet.py's own parser still present and compared against, per lane, before stage 3 removes it. JJ:
"I would like all the functionality that enables Command Bridge around visualizing what each agent and sub-agent is
doing ... Everything from the session logs without the need for a hook."

The comparison is strict: every lane's files, commands (with their `last_in/out_*`), `counts`, `last_commit_epoch`,
and each sub-agent's own totals, field for field. Spec 005's three named differences are taken out of fleet.py's
reading, never waved through, and each is counted on every line:
- **a call counted once** and **a quoted word is never a program**: the comparison reads with both applied
  (`fleet._ingest_line(spec005=True)`); `allowed.double_count` / `allowed.quoted_names` say how many calls each changed.
- **the 6 MB tail cap**: the comparison reads each log from the first record inside the window
  (`from_window=True`), so the cap can't hide or explain anything; `allowed.tail_cap_bytes` says how much of the
  window the board's own 6 MB tail misses. (Allowing "fleet.py reads short" on a capped lane let a gatherer
  over-count, a file only the gatherer had, and runs 100 times too high all pass: the stage-2 verifier.)

What the contract can't carry is listed, not compared: `counts.bash` and `counts.search` (`NOT_IN_CONTRACT`).
The two windows are lined up: fleet.py reads from the gatherer document's own window start (`t - window_s`), and an
entry touched within SETTLE_S of the document's `t` is `in_flight` (in one reading and not yet the other), counted
and not compared. A lane with nothing compared is `empty`, never `equal`.

STDLIB ONLY, like `fleet`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time

FILE_FIELDS = ("read", "edit", "write", "chars", "last_op", "t")
CMD_FIELDS = ("n", "in_chars", "out_chars", "t", "last_in_t", "last_in_chars", "last_out_t", "last_out_chars")
TIME_FIELDS = {"t", "last_in_t", "last_out_t"}
COUNT_KEYS = ("read", "edit", "write", "commits")
NOT_IN_CONTRACT = ("counts.bash", "counts.search")
COMMIT_COMMANDS = ("git commit", "mycommit apply")
T_TOL_S = 0.002
"""The gatherer states times to the millisecond; fleet.py takes the log's ISO time as is."""
SETTLE_S = 3.0
"""Spec 005 NFR1: a line reaches the gatherer's document within 2 s. Anything touched after the document's `t` minus
this may be in one reading and not the other, so it is counted as in flight, not as a difference."""
MAX_DIFFS = 20
"""Diffs written per lane per comparison: enough to read what differs, not a copy of the board."""


def lanes_of(board: dict) -> dict:
    """{lane: activity}, the freshest registry row of each lane winning, as `server._fleet_activity` picks it."""
    out: dict = {}
    for row in board.get("lanes") or []:
        name, act = row.get("lane"), row.get("activity") or {}
        if not name:
            continue
        prev = out.get(name)
        if prev is not None and (prev.get("last_activity_epoch") or 0) >= (act.get("last_activity_epoch") or 0):
            continue
        out[name] = act
    return out


def _field_equal(field: str, a, b) -> bool:
    if field in TIME_FIELDS:
        return a is None and b is None or (a is not None and b is not None and abs(a - b) <= T_TOL_S)
    if field == "last_op":
        return a == b
    return (a or 0) == (b or 0)


def _entries(gatherer: dict, fleet: dict, horizon: float, prefix: str, out: dict,
             doc_t: float | None = None, now: float | None = None) -> None:
    """Every file and command of one activity pair into `out` (diffs, compared, in_flight, flight).

    FUTURE-STAMPED is a difference of its own, never "in flight" (the stage-2 verifier: such an entry was skipped
    and never compared): a gatherer entry stamped after its own document's time `doc_t`, which it can't have seen,
    or an entry on either side stamped after the comparison's `now` (a log time ahead of the clock)."""
    doc_t = horizon + SETTLE_S if doc_t is None else doc_t
    for kind, fields, name in (("file", FILE_FIELDS, "files"), ("command", CMD_FIELDS, "commands")):
        gmap, fmap = gatherer.get(name) or {}, fleet.get(name) or {}
        for key in sorted(set(gmap) | set(fmap)):
            g, f = gmap.get(key), fmap.get(key)
            gt, ft = (g or {}).get("t") or 0.0, (f or {}).get("t") or 0.0
            ahead = [side for side, t, limit in (("gatherer", gt, doc_t), ("gatherer", gt, now), ("fleet", ft, now))
                     if limit is not None and t > limit + T_TOL_S]
            if ahead:
                out["compared"] += 1
                out["diffs"].append({"kind": kind, "key": prefix + key, "field": "future",
                                     "gatherer": gt or None, "fleet": ft or None, "ahead": sorted(set(ahead))})
                continue
            if max(gt, ft) > horizon:
                out["in_flight"] += 1
                out["flight"].append((kind, key, g, f))
                continue
            out["compared"] += 1
            if g is None or f is None:
                out["diffs"].append({"kind": kind, "key": prefix + key, "field": None,
                                     "gatherer": g is not None, "fleet": f is not None})
                continue
            for fld in fields:
                if not _field_equal(fld, g.get(fld), f.get(fld)):
                    out["diffs"].append({"kind": kind, "key": prefix + key, "field": fld,
                                         "gatherer": g.get(fld), "fleet": f.get(fld)})


def compare_lane(gatherer: dict, fleet: dict, horizon: float, g_subs: dict | None = None,
                 f_subs: dict | None = None, doc_t: float | None = None, now: float | None = None) -> dict:
    """One lane -> {verdict, diffs, in_flight, compared, allowed, not_in_contract}. PURE.

    `g_subs`/`f_subs`: {sub-agent id: its own activity} (the gatherer's entity; fleet.py's transcripts of it and its
    sub-agents merged). `verdict`: `equal`, `differs`, or `empty` (nothing compared). A diff is {kind, key, field,
    gatherer, fleet}; `field` None when the key is in one only."""
    acc: dict = {"diffs": [], "compared": 0, "in_flight": 0, "flight": []}
    _entries(gatherer, fleet, horizon, "", acc, doc_t, now)
    lane_flight = acc["flight"]
    # counts: fleet.py's own tally against the gatherer's (summed from its files), less what is in flight
    gc, fc = dict(gatherer.get("counts") or {}), dict(fleet.get("counts") or {})
    for kind, _key, g, f in lane_flight:
        if kind == "file":
            for k in ("read", "edit", "write"):
                gc[k] = (gc.get(k) or 0) - ((g or {}).get(k) or 0)
                fc[k] = (fc.get(k) or 0) - ((f or {}).get(k) or 0)
    commit_flying = any(kind == "command" and key in COMMIT_COMMANDS for kind, key, _g, _f in lane_flight)
    for k in COUNT_KEYS:                    # (lane-level: not entries, so they never make an empty lane "compared")
        if k == "commits" and commit_flying:
            continue
        if (gc.get(k) or 0) != (fc.get(k) or 0):
            acc["diffs"].append({"kind": "count", "key": k, "field": k, "gatherer": gc.get(k), "fleet": fc.get(k)})
    gl, fl = gatherer.get("last_commit_epoch"), fleet.get("last_commit_epoch")
    if max(gl or 0.0, fl or 0.0) <= horizon:
        if not _field_equal("t", gl, fl):
            acc["diffs"].append({"kind": "commit", "key": "last_commit_epoch", "field": "last_commit_epoch",
                                 "gatherer": gl, "fleet": fl})
    # sub-agents: the same ones, each with the same totals of its own
    g_subs, f_subs = g_subs or {}, f_subs or {}
    busy = {s for s, a in g_subs.items() if a.get("files") or a.get("commands")} | \
           {s for s, a in f_subs.items() if a.get("files") or a.get("commands")}
    for sid in sorted(busy):
        if sid not in g_subs or sid not in f_subs:
            acc["compared"] += 1
            acc["diffs"].append({"kind": "subagent", "key": sid, "field": None,
                                 "gatherer": sid in g_subs, "fleet": sid in f_subs})
            continue
        _entries(g_subs[sid], f_subs[sid], horizon, sid + ":", acc, doc_t, now)
    s5 = fleet.get("spec005") or {}
    compared = acc["compared"]
    verdict = "differs" if acc["diffs"] else ("equal" if compared else "empty")
    return {"verdict": verdict, "diffs": acc["diffs"], "in_flight": acc["in_flight"], "compared": compared,
            "subagents": len(busy),
            "allowed": {"double_count": int(s5.get("copies") or 0), "quoted_names": int(s5.get("quoted") or 0),
                        "tail_cap_bytes": int(fleet.get("tail_cap_bytes") or 0)},
            "not_in_contract": list(NOT_IN_CONTRACT)}


def compare_boards(gatherer_board: dict, fleet_board: dict, horizon: float, doc: dict | None = None,
                   cutoff: float = 0.0, now: float | None = None) -> dict:
    """{lane: compare_lane(...)} over every lane either board has; with the gatherer's `doc`, sub-agents too, and its
    `t` as the time no gatherer entry may be stamped after. PURE."""
    doc_t = float(doc["t"]) if doc and doc.get("t") else None
    from . import gatherer_board as gb
    g, f = lanes_of(gatherer_board), lanes_of(fleet_board)
    agents = [a for a in ((doc or {}).get("agents") or []) if isinstance(a, dict) and a.get("id")]
    out = {}
    for lane in sorted(set(g) | set(f)):
        ga, fa = g.get(lane) or {}, f.get(lane) or {}
        g_subs, f_subs = {}, {}
        own = fa.get("subs") or {}
        if ga.get("entity"):
            tree = {s["id"]: s for s in gb._descendants(agents, ga["entity"])}
            g_subs = {sid: gb.activity_of(s, cutoff) for sid, s in tree.items()}
            for sid in set(tree) | set(own):
                parts = [own[x] for x in [sid] + [d["id"] for d in gb._descendants(agents, sid)] if x in own]
                if parts:
                    f_subs[sid] = _merged(parts)
        else:
            f_subs = dict(own)
        out[lane] = compare_lane(ga, fa, horizon, g_subs, f_subs, doc_t, now)
    return out


def _merged(parts: list) -> dict:
    from . import fleet
    acc: dict = {"files": {}, "commands": {}, "counts": {}}
    for p in parts:
        acc = fleet._merge_activity(acc, p)
    return acc


def fleet_board(registry: list, since_utc: dt.datetime) -> dict:
    """fleet.py's board, read fresh over the whole window from `since_utc` (no tail cap) with spec 005's two other
    differences applied, on a private store (the board's own parser state is untouched). Each lane's activity also
    carries `subs`, each sub-agent transcript's own. No git: the comparison is of totals."""
    from . import fleet
    store: dict = {}
    seen: dict = {}
    lanes = []
    for reg in registry:
        if not isinstance(reg, dict):
            continue
        key = (reg.get("harness"), reg.get("log_path"))
        act = seen.get(key)
        if act is None:
            act = (fleet._read_claude_session(str(reg.get("log_path") or ""), since_utc, store=store, spec005=True,
                                              from_window=True)
                   if reg.get("harness") == "claude-code" else {"error": f"no reader for harness {reg.get('harness')}"})
            seen[key] = act
        lanes.append({"lane": reg.get("lane"), "activity": act})
    return {"lanes": lanes}


def run_once(doc: dict | None = None, registry: list | None = None) -> dict:
    """Read the gatherer, then fleet.py over the same window, compare, and append one line per lane to
    `config.fleet_compare_log()`. Returns the summary line it also appends."""
    from . import config, fleet, gatherer_board
    t0 = time.time()
    doc = gatherer_board.fetch_entities() if doc is None else doc
    registry = fleet._load_registry() if registry is None else registry
    doc_t = float(doc.get("t") or t0)
    window_s = float(doc.get("window_s") or gatherer_board.WINDOW_H * 3600)
    gb = gatherer_board.build_board(doc, registry, doc_t, hours=window_s / 3600)
    fb = fleet_board(registry, dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=doc_t - window_s))
    lanes = compare_boards(gb, fb, doc_t - SETTLE_S, doc, doc_t - window_s, now=time.time())
    now = time.time()
    counts = {"equal": 0, "differs": 0, "empty": 0}
    lines = []
    for lane, r in lanes.items():
        counts[r["verdict"]] += 1
        lines.append({"t": round(now, 3), "lane": lane, "seq": doc.get("seq"), "verdict": r["verdict"],
                      "compared": r["compared"], "in_flight": r["in_flight"], "subagents": r["subagents"],
                      "allowed": r["allowed"], "not_in_contract": r["not_in_contract"],
                      "diffs": r["diffs"][:MAX_DIFFS], "n_diffs": len(r["diffs"])})
    summary = {"t": round(now, 3), "summary": True, "seq": doc.get("seq"), "doc_t": doc_t, "window_s": window_s,
               "registry": len(registry), "lanes": len(lanes), **counts,
               "compared": sum(r["compared"] for r in lanes.values()), "read_s": round(now - t0, 2)}
    path = config.fleet_compare_log()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for line in lines + [summary]:
            fh.write(json.dumps(line) + "\n")
    return summary


_RUN = {"at": 0.0}
_RUN_LOCK = threading.Lock()


def maybe_run(every_s: float | None = None) -> dict | None:
    """`run_once` when FLEET_COMPARE_EVERY_S has passed and none is running; else None. Never raises: it runs beside
    the board's broadcast, which must not fail over it. An error is returned (and logged as a line)."""
    from . import config
    every_s = config.FLEET_COMPARE_EVERY_S if every_s is None else every_s
    if every_s <= 0 or time.time() - _RUN["at"] < every_s or not _RUN_LOCK.acquire(blocking=False):
        return None
    try:
        _RUN["at"] = time.time()
        return run_once()
    except Exception as exc:
        err = {"t": round(time.time(), 3), "summary": True, "error": f"{type(exc).__name__}: {exc}"}
        try:
            with open(config.fleet_compare_log(), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(err) + "\n")
        except OSError:
            pass
        return err
    finally:
        _RUN_LOCK.release()
