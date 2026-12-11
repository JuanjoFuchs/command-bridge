"""A board build maps again only the lanes whose records changed (gatherer_board._LANES).

On the live machine with no page, mapping the document onto the registry was about 80 ms of the server's CPU a build,
while a delta names one or two of a thousand records. A document merged from a delta keeps the held document's record
objects for every record it didn't name, so a lane whose session and sub-agents are the same objects keeps its
activity; a whole document maps every lane. Each mapping runs inside the part `board.source.lane_build`, whose calls
count them. The shared TNI fixture (s1, its delta, s2): lead-1 and a sub-agent change, lead-3 goes, lead-4 is new,
lead-2 is untouched.
"""
import copy
import json
import os

import pytest

from command_bridge import fleet, gatherer_board, loopcost

SHARED = os.path.join(os.path.dirname(__file__), "fixtures", "entities-delta")


def _shared(name):
    with open(os.path.join(SHARED, f"{name}.json"), encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture
def docs(monkeypatch):
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many: [dict(f) for f in many])   # no git here
    monkeypatch.setitem(loopcost.STATE, "parts", {})
    s1, delta, s2 = _shared("s1"), _shared("delta"), _shared("s2")
    roots = sorted({a["id"] for d in (s1, s2) for a in d["agents"] if not a.get("parent")})
    registry = [{"lane": r, "harness": "claude-code", "session_id": r, "pane": f"w:{r}"} for r in roots]
    return s1, delta, s2, registry


def _mapped() -> int:
    row = loopcost.STATE["parts"].get("board.source.lane_build")
    return row[0] if row else 0


def _build(doc, registry, now):
    before = _mapped()
    b = gatherer_board.build_board(doc, registry, now)
    b.pop("generated", None)
    return b, _mapped() - before


def _fresh(doc, registry, now, monkeypatch):
    """The board as a build with nothing kept makes it."""
    monkeypatch.setattr(gatherer_board, "_LANES", {})
    return _build(doc, registry, now)[0]


def test_a_merged_document_maps_again_only_the_lanes_it_changed_and_makes_the_same_board(docs, monkeypatch):
    s1, delta, s2, registry = docs
    now = s2["t"]
    _, first = _build(s1, registry, now)
    assert first == 3, "the first build maps every session the document holds"
    merged = gatherer_board.apply_delta(s1, delta)
    assert merged is not None
    board, mapped = _build(merged, registry, now)
    assert mapped == 2, "lead-1 (changed, with its sub-agent) and lead-4 (new); lead-2 kept"
    assert board == _fresh(s2, registry, now, monkeypatch)


def test_the_same_document_again_maps_nothing(docs):
    s1, _delta, s2, registry = docs
    a, _ = _build(s1, registry, s2["t"])
    b, mapped = _build(s1, registry, s2["t"])
    assert mapped == 0 and a == b


def test_a_whole_document_maps_every_lane_again(docs, monkeypatch):
    s1, _delta, s2, registry = docs
    _build(s1, registry, s2["t"])
    whole = copy.deepcopy(s2)
    board, mapped = _build(whole, registry, s2["t"])
    assert mapped == 3, "all new objects: every session the document holds"
    assert board == _fresh(s2, registry, s2["t"], monkeypatch)


def test_a_lane_whose_oldest_entry_left_the_window_is_mapped_again(docs, monkeypatch):
    s1, _delta, _s2, registry = docs
    now = s1["t"]
    _build(s1, registry, now)
    cutoff = now - gatherer_board.WINDOW_H * 3600
    oldest = min(o for o in (gatherer_board._oldest_kept(a, cutoff) for a in s1["agents"] if not a.get("parent"))
                 if o is not None)
    later = oldest + gatherer_board.WINDOW_H * 3600 + 1            # that entry is now out of the window
    board, mapped = _build(s1, registry, later)
    assert mapped >= 1
    assert board == _fresh(s1, registry, later, monkeypatch)


def test_runs_are_read_every_build_even_for_a_kept_lane(docs, monkeypatch):
    s1, _delta, s2, registry = docs
    _build(s1, registry, s2["t"])
    lane = "lead-2"
    gatherer_board.STREAM.ended.append({"agent": lane, "cmd": "pytest", "sub": None, "seq": 99, "duration_s": 3.0,
                                        "outcome": "ok", "end": s2["t"]})
    board, mapped = _build(s1, registry, s2["t"])
    assert mapped == 0
    row = next(r for r in board["lanes"] if r["lane"] == lane)
    assert [e["cmd"] for e in row["activity"]["ended"]] == ["pytest"], "a run that ended since shows on a kept lane"
    assert board == _fresh(s1, registry, s2["t"], monkeypatch)


def test_what_a_build_sets_on_a_kept_lane_never_reaches_what_is_kept(docs, monkeypatch):
    """The build replaces a lane's files with git's annotation and adds its runs: on its own copy of the activity, so
    the kept one stays the mapping alone. (Below that the values are shared read-only, as fleet's kept board shares its
    lane rows: a deep copy costs about what the mapping does.)"""
    s1, _delta, s2, registry = docs
    monkeypatch.setattr(fleet, "annotate_git_lanes",
                        lambda many: [{p: {**f, "dirty": True} for p, f in files.items()} for files in many])
    for _ in range(2):
        board, _ = _build(s1, registry, s2["t"])
        assert any(f.get("dirty") for r in board["lanes"] for f in r["activity"]["files"].values())
    for kept in gatherer_board._LANES.values():
        assert not any(f.get("dirty") for f in kept["base"]["files"].values()), "git's marks stay on the build's copy"
        assert "running" not in kept["base"] and "ended" not in kept["base"], "runs are read anew each build"


def test_a_session_no_longer_built_keeps_nothing(docs):
    s1, delta, s2, registry = docs
    _build(s1, registry, s2["t"])
    assert "lead-3" in gatherer_board._LANES
    _build(gatherer_board.apply_delta(s1, delta), registry, s2["t"])
    assert "lead-3" not in gatherer_board._LANES


def test_a_lane_that_only_gains_a_sub_agent_is_mapped_again(docs, monkeypatch):
    """Its session and every sub-agent it had are the same objects: only the count says it gained one."""
    s1, _delta, s2, registry = docs
    now = s2["t"]
    _build(s1, registry, now)
    sub = {"id": "made-up-sub", "parent": "lead-2", "type": "general-purpose", "state": "running", "started": now - 5,
           "files": {}, "commands": {}}
    grown = gatherer_board.apply_delta(s1, {"schema": 1, "kind": "delta", "since": s1["seq"], "seq": s1["seq"] + 1,
                                            "t": s1["t"] + 1, "run": s1["run"], "changed": [sub], "gone": []})
    assert grown is not None
    board, mapped = _build(grown, registry, now)
    assert mapped == 1
    row = next(r for r in board["lanes"] if r["lane"] == "lead-2")
    assert [s["id"] for s in row["activity"]["subagents"]] == ["made-up-sub"]
    assert board == _fresh(grown, registry, now, monkeypatch)


# --- the key holds only while nothing edits a held record in place: an edit keeps the object, and its lane would be
# kept stale. Every reader of the held document runs here over records that refuse any write.

class _Frozen(dict):
    def _no(self, *a, **k):
        raise AssertionError("a held record was edited in place")
    __setitem__ = __delitem__ = update = pop = popitem = clear = setdefault = __ior__ = _no  # type: ignore[assignment]


class _FrozenList(list):
    def _no(self, *a, **k):
        raise AssertionError("a held record's list was edited in place")
    __setitem__ = __delitem__ = append = extend = insert = remove = pop = clear = sort = reverse = __iadd__ = _no  # type: ignore[assignment]


def _freeze(v):
    if isinstance(v, dict):
        return _Frozen({k: _freeze(x) for k, x in v.items()})
    if isinstance(v, list):
        return _FrozenList(_freeze(x) for x in v)
    return v


def test_no_reader_of_the_held_document_edits_a_record_in_place(docs):
    s1, delta, s2, registry = docs
    held = dict(s1, agents=[_freeze(a) for a in s1["agents"]])
    gatherer_board.STREAM.ended.append({"agent": "lead-2", "cmd": "pytest", "sub": None, "seq": 7, "duration_s": 1.0,
                                        "outcome": "ok", "end": s2["t"]})
    _build(held, registry, s2["t"])
    merged = gatherer_board.apply_delta(held, delta)
    assert merged is not None
    _build(merged, registry, s2["t"])
    _build(merged, registry, s2["t"] + 60)
    gatherer_board.board_from_entities(merged, registry, s2["t"])
    gatherer_board.page_payload(merged, None, s2["t"], [{"type": "message", "from": "lead-1", "to": "lead-2",
                                                          "channel": "note", "seq": 1, "t": s2["t"]}])
    gatherer_board.entities_tag(merged)
