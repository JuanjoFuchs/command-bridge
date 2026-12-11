"""The `sunflower ²` tab's board: the gatherer's entities document mapped to the lanes the sunflower draws.

JJ: "the sunflower but with the new gatherer ... so that I have the two tabs and I can compare."

`tests/fixtures/gatherer-entities.json` is a recorded `GET /entities` (TNI spec 005, schema 1) cut to two main
sessions and their sub-agents (one with a sub-agent of a sub-agent), paths and script names scrubbed, counts kept,
every time and length invented in the recorded order. The mapping is pure, so it is tested on that document directly.
"""
import copy
import json
import os

from command_bridge import gatherer_board as gb

DOC = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "gatherer-entities.json"), encoding="utf-8"))
NOW = DOC["t"]
ROOTS = {a["name"]: a for a in DOC["agents"] if not a["parent"]}
VELA, MAGNUS = ROOTS["vela"], ROOTS["magnus"]
REG = [{"lane": "vela", "session_id": VELA["id"], "registered_at": "2026-11-04T09:00:00"},
       {"lane": "magnus", "session_id": MAGNUS["id"], "registered_at": "2026-11-04T09:00:00"}]


def board(doc=DOC, reg=REG, hours=10_000):
    return gb.board_from_entities(doc, reg, NOW, hours)


def test_the_fixture_is_what_it_claims():
    """A sub-agent with files of its own, and a sub-agent of a sub-agent: the cases the mapping must not miscount."""
    subs = [a for a in DOC["agents"] if a["parent"]]
    assert any(a["files"] for a in subs)
    ids = {a["id"] for a in DOC["agents"]}
    assert any(a["parent"] in ids and a["parent"] not in {VELA["id"], MAGNUS["id"]} for a in subs)


def test_each_registered_session_is_its_lane_with_the_contracts_totals_unchanged():
    lanes = board()["lanes"]
    assert set(lanes) == {"vela", "magnus"}
    for name, ent in (("vela", VELA), ("magnus", MAGNUS)):
        act = lanes[name]
        assert act["files"] == ent["files"] and act["commands"] == ent["commands"]
        assert act["entity"] == ent["id"] and act["source"] == "gatherer"
        assert act["files_touched"] == len(ent["files"])
        assert act["counts"]["read"] == sum(f["read"] for f in ent["files"].values())
        assert act["last_activity_epoch"] == max([f["t"] for f in ent["files"].values()]
                                                 + [c["t"] for c in ent["commands"].values()])


def test_sub_agents_are_never_lanes_and_never_counted_twice():
    """A session's totals already hold its sub-agents' (spec 005 FR2). Merging a sub-agent's entry in again, or
    drawing it as a lane, would double every file it touched."""
    out = board()
    assert set(out["lanes"]) == {"vela", "magnus"} and out["unmapped"] == []
    sub = next(a for a in DOC["agents"] if a["parent"] == VELA["id"] and a["files"])
    p = next(iter(sub["files"]))
    assert out["lanes"]["vela"]["files"][p]["read"] == VELA["files"][p]["read"]


def test_each_lane_lists_its_sub_agents_at_every_depth():
    lanes = board()["lanes"]
    for name, ent in (("vela", VELA), ("magnus", MAGNUS)):
        want, todo = set(), [ent["id"]]
        while todo:
            at = todo.pop()
            kids = [a["id"] for a in DOC["agents"] if a["parent"] == at]
            want.update(kids)
            todo.extend(kids)
        got = {s["id"] for s in lanes[name]["subagents"]}
        assert got == want and want
    nested = next(s for s in lanes["magnus"]["subagents"] if s["parent"] != MAGNUS["id"])
    assert nested["type"] == "general-purpose"


def test_the_lane_is_command_bridges_word_not_the_gatherers():
    """The registry decides; the log's name stands in only for a session nobody registered; neither is unmapped."""
    reg = [{"lane": "worker-a", "session_id": VELA["id"]}]
    lanes = board(reg=reg)["lanes"]
    assert set(lanes) == {"worker-a", "magnus"}            # vela registered as worker-a; magnus by its name
    doc = copy.deepcopy(DOC)
    for a in doc["agents"]:
        if a["id"] == MAGNUS["id"]:
            a["name"] = None
    out = board(doc, reg=[])
    assert set(out["lanes"]) == {"vela"} and out["unmapped"] == [MAGNUS["id"]]


def test_a_relaunched_lane_keeps_its_freshest_session():
    reg = [{"lane": "one", "session_id": VELA["id"]}, {"lane": "one", "session_id": MAGNUS["id"]}]
    fresher = max((VELA, MAGNUS), key=lambda e: gb.activity_of(e)["last_activity_epoch"])
    assert board(reg=reg)["lanes"]["one"]["entity"] == fresher["id"]


def test_the_window_drops_what_fleet_py_would_not_have_read():
    hours = 1
    cut = NOW - hours * 3600
    act = board(hours=hours)["lanes"]["vela"]
    assert act["files"] == {p: f for p, f in VELA["files"].items() if f["t"] >= cut}
    assert len(act["files"]) < len(VELA["files"])           # the fixture really has older entries


def test_git_commit_is_the_commit_time():
    act = board()["lanes"]
    for name, ent in (("vela", VELA), ("magnus", MAGNUS)):
        gc = ent["commands"].get("git commit")
        assert act[name]["last_commit_epoch"] == (gc and (gc.get("last_in_t") or gc["t"]))


def test_a_parent_loop_ends_and_lists_each_sub_agent_once():
    """The document is another process's: two sub-agents naming each other as parent must not hang the server."""
    doc = copy.deepcopy(DOC)
    a, b = [x for x in doc["agents"] if x["parent"] == VELA["id"]][:2]
    b["parent"] = a["id"]
    doc["agents"].append(dict(a, parent=b["id"]))            # a second entry for `a`, under `b`: a -> b -> a
    subs = [s["id"] for s in board(doc)["lanes"]["vela"]["subagents"]]
    assert len(subs) == len(set(subs)) and {a["id"], b["id"]} <= set(subs)


def test_newest_registration_of_a_session_wins():
    reg = [{"lane": "old", "session_id": VELA["id"], "registered_at": "2026-11-01T00:00:00"},
           {"lane": "new", "session_id": VELA["id"], "registered_at": "2026-11-04T00:00:00"}]
    assert gb.lane_map(list(reversed(reg))) == {VELA["id"]: "new"}
