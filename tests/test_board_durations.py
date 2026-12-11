"""The boards' real durations: a command running now, how long each run took, and how it ended.

JJ: "Is the Sunflower Two tab also using the real durations from the updated gatherer?" · "Yes,
do all of that." The gatherer (TNI 1ff708b) gives each result that completes a call its `duration_s` and `outcome`,
and each entity its `open_calls`. Both boards read the gatherer path, so both carry, per lane, `running` (its open
calls, sub-agents' included, as the totals are) and `ended` (each command's latest end).

`tests/fixtures/gatherer-durations-v1.json` is a recorded `/entities` and a slice of the live `/events`:
the 431 calls whose results carry a duration, those results, and every agent's `open_calls`. Scrubbed: ids, call ids
and paths are fakes, programs and subcommands outside a public list are `cmd<n>`/`sub<n>`; agent names, tools
and outcomes are as recorded; every time, duration and length is invented, in the recorded order. In it: a long foreground command (magnus's `command-bridge watch`, 35.4 s),
background jobs (hubble's `command-bridge watch`, ended 138.5 s after it began, its session gone: `abandoned`),
errors (magnus's `command-bridge brief`), an interrupt (a Read, which runs no program), and a sub-agent's open calls
(vela's).
"""
import json
import os

from command_bridge import fleet
from command_bridge import gatherer_board as gb

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "gatherer-durations-v1.json"), encoding="utf-8"))
DOC, EVENTS = FIX["entities"], FIX["events"]
BY_ID = {a["id"]: a for a in DOC["agents"]}
ROOT = {a["name"]: a["id"] for a in DOC["agents"] if not a["parent"] and a["name"]}


def lane_of(aid):
    a = BY_ID.get(aid)
    while a and a["parent"]:
        a = BY_ID.get(a["parent"])
    return a and a["name"]


def ring():
    r = gb.MessageRing()                               # the server's own sizes (ENDED_KEEP), nothing larger
    for e in EVENTS:
        r.add(e)
    return r


def test_each_command_end_carries_its_real_duration_and_outcome():
    ended = list(ring().ended)
    def find(lane, cmd, sub, dur):
        return [e for e in ended if lane_of(e["agent"]) == lane and e["cmd"] == cmd
                and e["sub"] == sub and abs(e["duration_s"] - dur) < 0.05]
    long_ = find("magnus", "command-bridge", "watch", 35.4)                    # a long foreground command
    assert len(long_) == 1 and long_[0]["outcome"] == "ok" and not long_[0]["bg"]
    job = find("hubble", "command-bridge", "watch", 138.5)                       # a background job, to its real end
    assert len(job) == 1 and job[0]["bg"] and job[0]["outcome"] == "abandoned"
    # its receipt (the `started` result, no duration) came first and did not end it: the call outlived it
    calls = {e["call"]: e for e in EVENTS if e["kind"] == "call"}
    receipts = [e for e in EVENTS if e["kind"] == "result" and e.get("job") == "started"
                and lane_of(calls[e["call"]]["agent"]) == "hubble" and calls[e["call"]]["sub"] == "watch"]
    assert receipts and all("duration_s" not in e for e in receipts)
    briefs = [e for e in ended if lane_of(e["agent"]) == "magnus" and e["sub"] == "brief"]
    assert {e["outcome"] for e in briefs} == {"ok", "error"}                     # errors among its briefs, as recorded
    # an interrupt on a Read runs no program: no command dot is touched by it
    interrupted = [e for e in EVENTS if e["kind"] == "result" and e.get("outcome") == "interrupted"]
    assert interrupted and not [e for e in ended if e["outcome"] == "interrupted"]
    assert all(calls[i["call"]]["cmd"] is None for i in interrupted)


def test_an_ended_agents_open_calls_are_not_running():
    """The verifier: 6 of 9 running dots were open calls of vela's sub-agents the gatherer had already marked
    ended (an `npx` read "running" for 4h 45m). As recorded here: those sub-agents are ended and still list open
    calls; none of them runs."""
    now = DOC["t"]
    stale = [(c["cmd"], c["t"]) for a in DOC["agents"] if a["parent"] and a["ended"] and lane_of(a["id"]) == "vela"
             for c in a["open_calls"] if c["cmd"]]
    assert len(stale) > 10
    running = {(r["cmd"], r["t"]) for r in gb.runs_of(DOC["agents"], ROOT["vela"], [], now)["running"]}
    assert not running & set(stale)
    own = {(c["cmd"], c["t"]) for c in BY_ID[ROOT["vela"]]["open_calls"] if c["cmd"]}
    assert own and own <= running                                                  # the live session's still run


def test_a_live_sub_agents_open_calls_run_for_its_lane():
    agents = json.loads(json.dumps(DOC["agents"]))
    sub = next(a for a in agents if a["parent"] and a["ended"] and lane_of(a["id"]) == "vela"
               and any(c["cmd"] for c in a["open_calls"]))
    sub.update(ended=None, state="working")
    sub["last"] = {"tool": "Bash", "op": "run", "path": None, "cmd": "x", "sub": None, "call": "c", "t": DOC["t"]}
    running = {(r["cmd"], r["t"]) for r in gb.runs_of(agents, ROOT["vela"], [], DOC["t"])["running"]}
    assert {(c["cmd"], c["t"]) for c in sub["open_calls"] if c["cmd"]} <= running


def test_a_long_call_runs_while_its_session_is_alive_and_not_after():
    """The verifier: a long build or test run with nothing logged after it is still running while its session
    is alive, so age alone never darkens it. Over RUN_STALE_S AND its agent or its session idle or ended (the
    gatherer's FR9: an open call of its own reads `working`): left behind, not running."""
    now = 100_000.0
    old = now - gb.RUN_STALE_S - 60
    call = {"call": "c1", "tool": "Bash", "cmd": "npx", "sub": None, "t": old, "bg": False, "waits": None}

    def tree(session_state="working", sub_state=None):
        a = [{"id": "s", "parent": None, "ended": None, "state": session_state, "files": {}, "commands": {},
              "open_calls": [call] if sub_state is None else []}]
        if sub_state is not None:
            a.append({"id": "k", "parent": "s", "ended": None, "state": sub_state, "files": {}, "commands": {},
                      "open_calls": [call]})
        return a
    def run(agents):
        return len(gb.runs_of(agents, "s", [], now)["running"])
    assert run(tree("working")) == 1                                  # a 61-minute build, its session alive
    assert run(tree("waiting_person")) == 1
    assert run(tree("idle")) == 0                                     # idle beside an open call: left behind
    assert run(tree("working", sub_state="working")) == 1             # a sub-agent's long run, it alive
    assert run(tree("working", sub_state="idle")) == 0
    assert run(tree("idle", sub_state="working")) == 0                # its session gone idle
    fresh = [{**tree("idle")[0], "open_calls": [{**call, "t": now - 60}]}]
    assert run(fresh) == 1                                            # young: the state may lag the log
    # a background job runs while its session idles (orion's 4.5 h `browser.py launch`): lit until the session ends
    job = {**call, "bg": True, "t": now - 4.5 * 3600}
    idle_with_job = [{**tree("idle")[0], "open_calls": [job]}]
    assert run(idle_with_job) == 1
    assert run([{**idle_with_job[0], "state": "ended", "ended": now - 10}]) == 0
    # a sub-agent's background job, the sub-agent not marked ended: lit while the session lives, dark once it ends
    sub_job = tree("idle", sub_state="working")
    sub_job[1]["open_calls"] = [job]
    assert run(sub_job) == 1
    sub_job[0].update(state="ended", ended=now - 10)
    assert run(sub_job) == 0


def test_a_lanes_ends_include_its_sub_agents_and_keep_each_commands_latest():
    runs = gb.runs_of(DOC["agents"], ROOT["vela"], list(ring().ended), DOC["t"])
    sub_ended = [e for e in ring().ended if lane_of(e["agent"]) == "vela" and BY_ID[e["agent"]]["parent"]]
    assert sub_ended and {(e["cmd"], e["sub"]) for e in sub_ended} <= {(e["cmd"], e["sub"]) for e in runs["ended"]}
    keys = [(e["cmd"], e["sub"]) for e in runs["ended"]]
    assert len(keys) == len(set(keys))                                             # one per command
    mag = gb.runs_of(DOC["agents"], ROOT["magnus"], list(ring().ended))
    brief = next(e for e in mag["ended"] if e["sub"] == "brief")
    newest = max((e for e in ring().ended if lane_of(e["agent"]) == "magnus" and e["sub"] == "brief"),
                 key=lambda e: e["seq"])
    assert (brief["seq"], brief["outcome"], brief["duration_s"]) == (newest["seq"], newest["outcome"], newest["duration_s"])


def test_both_boards_carry_running_and_ended(monkeypatch):
    """The main board (`fleet.board_from_source` -> `gatherer_board.build_board`) and `sunflower ²`
    (`page_payload`) both carry each lane's `running` and `ended`, from the same document and stream."""
    r = ring()
    monkeypatch.setattr(gb, "STREAM", r)
    reg = [{"lane": name, "pane": f"w:{i}", "harness": "claude-code", "session_id": sid,
            "registered_at": "2026-11-04T09:00:00"} for i, (name, sid) in enumerate(sorted(ROOT.items()))]
    monkeypatch.setattr(gb, "fetch_entities", lambda timeout=None, held=None: json.loads(json.dumps(DOC)))
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", "http://127.0.0.1:9")   # a test names its gatherer (rig rule)
    monkeypatch.setattr(fleet, "_load_registry", lambda: [dict(x) for x in reg])
    monkeypatch.setattr(fleet, "_annotate_git", lambda files: files)
    monkeypatch.setattr(fleet.time, "time", lambda: DOC["t"])
    board = fleet.board_from_source()
    assert board["source"] == "gatherer"
    main = {row["lane"]: row["activity"] for row in board["lanes"]}
    side = gb.page_payload(DOC, None, now=DOC["t"])["lanes"]
    # every command whose newest end failed, as recorded
    newest: dict = {}
    for e in r.ended:
        k = (lane_of(e["agent"]), e["cmd"], e["sub"])
        if k not in newest or e["seq"] > newest[k]["seq"]:
            newest[k] = e
    failed = [k for k, e in newest.items() if e["outcome"] == "error"]
    assert failed
    for lanes in (main, side):
        assert [c["cmd"] for c in lanes["magnus"]["running"]] == [c["cmd"] for a in DOC["agents"]
                                                                  if lane_of(a["id"]) == "magnus"
                                                                  for c in a["open_calls"] if c["cmd"]]
        for lane, cmd, sub in failed:
            assert any(e["cmd"] == cmd and e["sub"] == sub and e["outcome"] == "error" for e in lanes[lane]["ended"])
        assert any(abs(e["duration_s"] - 138.5) < 0.05 and e["outcome"] == "abandoned" for e in lanes["hubble"]["ended"])
