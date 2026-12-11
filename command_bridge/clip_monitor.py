"""command_bridge.clip_monitor — check the clip queue's rules against what the timing log says happened.

JJ approved eight rules for the clip queue ("These rules make sense"), as step 1 of the
TLA+ and deterministic-simulation trial. This is step 2's
runtime monitor: it reads `sessions/<session>.timing.jsonl` and reports every place the recorded history breaks
a rule. It checks the real server, the one agents keep editing, rather than a model of it.

Only what the log records can be checked. A rule the log can't see is reported `checked: false` with the reason,
never as passing: a monitor that reads silence as "fine" is a blind instrument.

The rules, as he approved them:
  1. Every clip ends heard, taken back, or reported dropped.
  2. A restart, barge-in, lane switch or reconnect loses no unheard clip.
  3. No clip plays twice.
  4. One clip on air at a time.
  5. Each agent's clips play in the order it said them.
  6. No clip starts while you're talking.
  7. Heard means your page confirmed it played.
  8. Every unheard clip is reported back to its agent.

Pure: `check(records)` takes the parsed log lines and returns the report. No server, no clock.
"""
from __future__ import annotations

import datetime
from collections.abc import Iterable
from typing import Any

EXAMPLES = 5
"""How many violations each rule lists in full; the count covers the rest."""

PENDING_S = 600.0
"""A clip whose last event is this close to the log's end is still in play, not lost: an agent may be holding it
for review, or it is waiting for him to come back to the lane."""


RESTART_WINDOW_S = 300.0
"""A clip that stopped partway this soon before a server restart is put down to the restart (rule 2); one that
stopped long before it was lost on its own (rule 1), since the receipt sweep would have returned it within seconds."""


def _when(rec: dict) -> float:
    w = rec.get("wall")
    try:
        return datetime.datetime.fromisoformat(w).timestamp() if w else 0.0
    except ValueError:
        return 0.0


def _said_at(cid: str) -> int:
    """A clip id is `clip-<epoch ms when it was made>-<counter>`, so it carries the order it was said in."""
    try:
        return int(str(cid).split("-")[1])
    except (IndexError, ValueError):
        return 0


def _ids(rec: dict) -> list[str]:
    stage = rec.get("stage")
    if stage in ("clip_sent", "clip_unheard"):
        return [rec["id"]] if rec.get("id") else []
    if stage in ("played", "lane_held", "clip_dropped", "clip_edited"):
        return [rec["clip"]] if rec.get("clip") else []
    if stage in ("lane_held_flushed", "undelivered_flushed"):
        return list(rec.get("ids") or [])
    if stage == "clip_retracted":
        return [c if isinstance(c, str) else c.get("id") for c in rec.get("clips") or [] if c]
    return []


ENDS = {"played": "heard", "clip_dropped": "dropped", "clip_retracted": "taken_back"}


def check(records: Iterable[dict]) -> dict[str, Any]:
    recs = [r for r in records if isinstance(r, dict) and r.get("stage")]
    start = next((i for i, r in enumerate(recs) if r.get("stage") == "clip_sent"), None)
    if start is None:
        return {"window": None, "rules": {}, "note": "no clip_sent stamps: this log predates the send records"}
    since = _when(recs[start])          # clips whose story ended before the send records began are not judged
    end = max(_when(r) for r in recs)

    events: dict[str, list[tuple[float, str, dict]]] = {}
    barges: list[float] = []
    restarts: list[float] = []
    boot = None
    for r in recs:
        if r.get("server_boot") and r["server_boot"] != boot:
            if boot is not None:
                restarts.append(_when(r))
            boot = r["server_boot"]
    for r in recs:
        t, stage = _when(r), r["stage"]
        if stage in ("barge_in", "inflight_returned"):
            barges.append(t)
        for cid in _ids(r):
            events.setdefault(cid, []).append((t, stage, r))
    for evs in events.values():
        evs.sort(key=lambda e: e[0])

    rules: dict[str, Any] = {}

    def report(key: str, found: list[dict], checked: bool = True, why: str = "") -> None:
        rules[key] = {"checked": checked, "violations": len(found), "examples": found[:EXAMPLES]}
        if why:
            rules[key]["why"] = why

    # 1 and 2: every clip the server held or sent ends heard, taken back or dropped. One that stops partway,
    # well before the log ends, vanished; one that crossed a server restart doing so is rule 2's.
    lost, lost_on_restart = [], []
    for cid, evs in events.items():
        stages = {s for _, s, _ in evs}
        if not stages & {"lane_held", "clip_sent", "lane_held_flushed", "undelivered_flushed"}:
            continue
        if stages & set(ENDS):
            continue
        last_t, last_stage, last = evs[-1]
        if end - last_t < PENDING_S or last_t < since:
            continue
        later_boot = any(0 <= rt - last_t <= RESTART_WINDOW_S for rt in restarts)
        row = {"id": cid, "lane": last.get("lane"), "last": last_stage, "at": last.get("wall")}
        (lost_on_restart if later_boot else lost).append(row)
    report("1_every_clip_ends", lost)
    report("2_nothing_lost_across_restart_barge_switch_reconnect", lost_on_restart)

    # 3: a clip sent again after a receipt said it had played was heard twice.
    twice = []
    for cid, evs in events.items():
        heard = [t for t, s, r in evs if s == "played" and not r.get("cut")]   # a cut receipt: he stopped it
        if not heard:
            continue
        again = [e for e in evs if e[1] == "clip_sent" and e[0] > heard[0]]
        if again:
            twice.append({"id": cid, "lane": again[0][2].get("lane"), "played_at": _iso(heard[0]),
                          "sent_again_at": again[0][2].get("wall")})
    report("3_no_clip_plays_twice", twice)

    # 4: the page queues what it is sent and plays it in turn, so a live clip sent before the last one's receipt is
    # by design (only the hold flushes one at a time). What the log can show is the page finishing them out of turn:
    # the later-sent clip's receipt landing before the earlier one's, which means they overlapped or swapped.
    sends = sorted(((t, r) for r in recs if r.get("stage") == "clip_sent" for t in [_when(r)]), key=lambda x: x[0])

    def receipt(cid: Any, after: float) -> float | None:
        ts = [t for t, s, _ in events.get(cid, []) if s == "played" and t >= after]
        return min(ts) if ts else None

    overlap = []
    for (t1, a), (t2, b) in zip(sends, sends[1:], strict=False):
        if a.get("id") == b.get("id") or a.get("server_boot") != b.get("server_boot"):
            continue
        if any(t1 <= bt <= t2 for bt in barges):
            continue
        ra, rb = receipt(a.get("id"), t1), receipt(b.get("id"), t2)
        if ra is not None and rb is not None and rb < ra:
            overlap.append({"sent_first": a.get("id"), "finished_first": b.get("id"), "at": b.get("wall")})
    report("4_one_clip_on_air", overlap,
           why="from receipts only: a later-sent clip finishing before an earlier one; the page's speaker is unseen")

    # 5: within a lane, a clip said earlier and already waiting must not be overtaken by one said later.
    first_send = {cid: next(t for t, s, _ in evs if s == "clip_sent")
                  for cid, evs in events.items() if any(s == "clip_sent" for _, s, _ in evs)}
    lane_of = {cid: next((e[2].get("lane") for e in evs if e[2].get("lane")), None) for cid, evs in events.items()}
    waiting_since = {cid: next((t for t, s, _ in evs if s == "lane_held"), None) for cid, evs in events.items()}
    gone = {cid: next((t for t, s, _ in evs if s in ("clip_dropped", "clip_retracted", "clip_edited")), None)
            for cid, evs in events.items()}
    order = []
    by_lane: dict[str, list[str]] = {}
    for cid in first_send:
        by_lane.setdefault(lane_of.get(cid) or "?", []).append(cid)
    for lane, cids in by_lane.items():
        for b in cids:
            for a in cids:
                if _said_at(a) >= _said_at(b) or a == b:
                    continue
                held = waiting_since.get(a)
                if held is None or held > first_send[b] or first_send[a] <= first_send[b]:
                    continue
                left = gone.get(a)
                if left is not None and left <= first_send[b]:
                    continue
                order.append({"lane": lane, "said_first": a, "played_first": b, "at": _iso(first_send[b])})
    report("5_in_the_order_said", order,
           why="sees a clip as waiting only from a `lane_held` stamp; a hold the log doesn't stamp is invisible here")

    report("6_none_while_he_talks", [], checked=False,
           why="the timing log stamps no start of his speech per clip; checked in tests/test_props_clip_queue.py")
    report("7_heard_means_a_receipt", [], checked=False,
           why="the log records receipts, not the server's belief; a clip leaving flight without one is checked in "
               "tests/test_props_clip_queue.py")

    # 8: an unheard clip goes back on its lane's hold (its next watch reports it) or is dropped with a report.
    silent = []
    for cid, evs in events.items():
        for i, (t, s, r) in enumerate(evs):
            if s != "clip_unheard":
                continue
            after = {s2 for _, s2, _ in evs[i + 1:]}
            if not after and end - t >= PENDING_S:
                silent.append({"id": cid, "lane": r.get("lane"), "unheard_at": r.get("wall")})
    report("8_unheard_reported_back", silent,
           why="the return to the hold is in the server, not the log; this checks the clip is not left with no "
               "event after it")

    return {"window": {"from": _iso(since), "to": _iso(end), "clips": len(events),
                       "sends": len(sends)},
            "rules": rules}


def _iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")
