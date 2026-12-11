"""The board's fetch asks the gatherer for a delta since the document it holds (TNI `/entities?since=<seq>`).

The gatherer republishes its whole entities document (1.2 MB on the live machine) about every second while agents work,
and only one or two of its 1,002 records change between snapshots; a whole read and parse is about 11 ms of CPU. A delta
carries the changed records whole and the ids gone; the reader merges it into a NEW document. Made-up data until the
shared TNI fixture lands (the scrubbed recorded document as s1, a hand-made s2); a stub gatherer on an ephemeral port.
"""
import copy
import http.server
import json
import os
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

from command_bridge import fleet, gatherer_board
from tests import gatherer_path

REAL_FETCH = gatherer_board.fetch_entities


def _pair():
    """doc(s1), doc(s2) and the delta s1 -> s2: one sub-agent changed, one gone, one new, and s2's agents in another
    order than a merge leaves them (so the board must not depend on the order)."""
    s1 = gatherer_path.recorded()
    s1["seq"], s1["t"], s1["run"] = 100, 1000020000.0, "run-a"
    subs = [a for a in s1["agents"] if a.get("parent")]
    assert len(subs) >= 2, "the fixture has sub-agents to change"
    changed = copy.deepcopy(subs[0])
    changed["state"] = "done"
    changed["files"] = {**(changed.get("files") or {}), "/made/up/new.py": {"edit": 1, "t": 1000019990.0}}
    gone_id = subs[1]["id"]
    new = {**copy.deepcopy(subs[0]), "id": "made-up-new-sub", "started": 1000019000.0, "files": {}, "commands": {}}
    s2 = copy.deepcopy(s1)
    s2["seq"], s2["t"] = 107, 1000020003.5
    s2["agents"] = [changed if a["id"] == changed["id"] else a for a in s2["agents"] if a["id"] != gone_id]
    s2["agents"] = [new] + s2["agents"][::-1]                           # another order than the merge's
    delta = {"schema": 1, "kind": "delta", "seq": 107, "t": 1000020003.5, "since": 100, "run": "run-a",
             "window_s": s1.get("window_s"),
             "changed": [changed, new], "gone": [gone_id]}
    return s1, s2, delta


def _by_id(doc):
    return {a["id"]: a for a in doc["agents"]}


def test_a_delta_merged_into_the_held_document_holds_the_same_records_as_the_whole_one():
    s1, s2, delta = _pair()
    before = json.dumps(s1, sort_keys=True)
    merged = gatherer_board.apply_delta(s1, delta)
    assert merged is not None and merged is not s1
    assert _by_id(merged) == _by_id(s2), "replaced, dropped and added, record for record"
    assert (merged["seq"], merged["t"]) == (107, 1000020003.5)
    assert gatherer_board.entities_tag(merged) == gatherer_board.entities_tag(s2), "the next If-None-Match matches"
    assert json.dumps(s1, sort_keys=True) == before, "the held document, read by other threads, is never edited"


def test_the_board_from_a_merged_document_is_the_board_from_the_whole_one():
    s1, s2, delta = _pair()
    registry = [{"lane": "lane-a", "harness": "claude-code", "session_id": a["id"], "pane": f"w:p{i}"}
                for i, a in enumerate(x for x in s2["agents"] if not x.get("parent"))]
    merged = gatherer_board.apply_delta(s1, delta)
    assert merged is not None
    now = 1000020010.0
    original = fleet.annotate_git_lanes
    try:
        fleet.annotate_git_lanes = lambda many: list(many)            # no git in a light test
        a = gatherer_board.build_board(merged, registry, now)
        b = gatherer_board.build_board(s2, registry, now)
    finally:
        fleet.annotate_git_lanes = original
    for k in ("generated",):
        a.pop(k, None)
        b.pop(k, None)
    assert a == b, "sub-agent rows come out in start order, whatever order the document holds them in"


SHARED = os.path.join(os.path.dirname(__file__), "fixtures", "entities-delta")


def _shared(name: str) -> dict:
    """The fixture both sides read: made by TNI's scripts/entities_delta_fixture.ts (its --check says if current),
    copied here, so the two readings of one contract can't drift apart unseen."""
    with open(os.path.join(SHARED, f"{name}.json"), encoding="utf-8") as fh:
        return json.load(fh)


def test_the_shared_fixture_s1_plus_its_delta_is_s2_in_the_snapshot_order():
    s1, delta, s2 = _shared("s1"), _shared("delta"), _shared("s2")
    merged = gatherer_board.apply_delta(s1, delta)
    assert merged is not None
    def order(a):
        return (a.get("started") or 0, str(a["id"]))
    assert sorted(merged["agents"], key=order) == sorted(s2["agents"], key=order) == s2["agents"], \
        "TNI's snapshot order is start time, then id: the same key the board sorts sub-agents by"
    assert {k: v for k, v in merged.items() if k != "agents"} == {k: v for k, v in s2.items() if k != "agents"}, \
        "every document field (seq, t, window_s, oldest, terminals) is the current snapshot's"


def test_every_document_field_the_delta_carries_replaces_the_held_one():
    """Not seq and t alone: the window, its oldest edge and the terminals move too, and the board reads window_s."""
    s1, delta = _shared("s1"), _shared("delta")
    moved = {**delta, "oldest": delta["oldest"] + 60, "window_s": 3600, "terminals": ["gamma"]}
    merged = gatherer_board.apply_delta(s1, moved)
    assert merged is not None
    assert (merged["oldest"], merged["window_s"], merged["terminals"]) == (delta["oldest"] + 60, 3600, ["gamma"])
    assert not {"kind", "since", "changed", "gone"} & set(merged), "a delta's own fields never enter the document"


def test_the_shared_fixture_s2_and_the_merged_document_make_the_same_board():
    s1, delta, s2 = _shared("s1"), _shared("delta"), _shared("s2")
    merged = gatherer_board.apply_delta(s1, delta)
    assert merged is not None
    registry = [{"lane": a["id"], "harness": "claude-code", "session_id": a["id"], "pane": f"w:{a['id']}"}
                for a in s2["agents"] if not a.get("parent")]
    original = fleet.annotate_git_lanes
    try:
        fleet.annotate_git_lanes = lambda many: list(many)
        a = gatherer_board.build_board(merged, registry, s2["t"])
        b = gatherer_board.build_board(s2, registry, s2["t"])
    finally:
        fleet.annotate_git_lanes = original
    a.pop("generated", None)
    b.pop("generated", None)
    assert a == b


@pytest.mark.parametrize("bad", [
    {"kind": None}, {"since": 99}, {"schema": 2}, {"changed": "nope"}, {"gone": None},
    {"changed": [{"state": "no id"}]},
    {"run": "run-b"}, {"run": None},          # another gatherer run: an equal seq there is another document
])
def test_a_delta_that_cant_be_applied_is_refused(bad):
    s1, _s2, delta = _pair()
    assert gatherer_board.apply_delta(s1, {**delta, **bad}) is None


class _Gatherer(http.server.BaseHTTPRequestHandler):
    """Answers /entities: the whole s2, a delta when asked `since` (if `deltas`), a 304 to s2's tag. `asked` keeps
    every query."""
    s2: dict = {}
    delta: dict = {}
    deltas = True
    asked: list = []

    def do_GET(self):
        q = parse_qs(urlsplit(self.path).query)
        type(self).asked.append(q)
        tag = gatherer_board.entities_tag(self.s2)
        if self.headers.get("If-None-Match") == tag:
            self.send_response(304)
            self.end_headers()
            return
        body = self.delta if (self.deltas and "since" in q) else self.s2
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):  # noqa: A002
        pass


@pytest.fixture
def gatherer(monkeypatch):
    s1, s2, delta = _pair()
    _Gatherer.s2, _Gatherer.delta, _Gatherer.deltas, _Gatherer.asked = s2, delta, True, []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Gatherer)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setattr(gatherer_board, "fetch_entities", REAL_FETCH)
    yield s1, s2, delta
    srv.shutdown()
    srv.server_close()


def test_holding_a_document_the_fetch_asks_since_its_seq_and_merges_the_delta(gatherer):
    s1, s2, _delta = gatherer
    doc = gatherer_board.fetch_entities(held=s1)
    assert _Gatherer.asked == [{"since": ["100"], "run": ["run-a"]}], "the held seq and the run it came from"
    assert _by_id(doc) == _by_id(s2) and gatherer_board.LAST_FETCH["kind"] == "delta"
    assert 0 < gatherer_board.LAST_FETCH["bytes"] < len(json.dumps(s2)) / 10, "a few records, not the document"


def test_a_delta_from_another_seq_is_refetched_whole_in_the_same_fetch(gatherer):
    s1, s2, delta = gatherer
    _Gatherer.delta = {**delta, "since": 42}
    doc = gatherer_board.fetch_entities(held=s1)
    assert _Gatherer.asked == [{"since": ["100"], "run": ["run-a"]}, {}]
    assert doc == s2 and gatherer_board.LAST_FETCH["kind"] == "whole"


def test_a_delta_from_another_gatherer_run_is_refetched_whole(gatherer):
    """A restarted gatherer renumbers from its start: an equal seq from another run is another document."""
    s1, s2, delta = gatherer
    _Gatherer.delta = {**delta, "run": "run-b"}
    doc = gatherer_board.fetch_entities(held=s1)
    assert _Gatherer.asked == [{"since": ["100"], "run": ["run-a"]}, {}] and doc == s2


def test_a_held_document_with_no_run_is_read_whole_without_since(gatherer):
    s1, s2, _delta = gatherer
    held = {k: v for k, v in s1.items() if k != "run"}
    doc = gatherer_board.fetch_entities(held=held)
    assert _Gatherer.asked == [{}] and doc == s2 and gatherer_board.LAST_FETCH["kind"] == "whole"


def test_a_gatherer_that_knows_no_since_answers_whole_and_is_read_as_before(gatherer):
    s1, s2, _delta = gatherer
    _Gatherer.deltas = False
    doc = gatherer_board.fetch_entities(held=s1)
    assert doc == s2 and gatherer_board.LAST_FETCH["kind"] == "whole"


def test_nothing_held_asks_the_whole_document_and_an_unchanged_one_is_a_304(gatherer):
    _s1, s2, _delta = gatherer
    doc = gatherer_board.fetch_entities()
    assert _Gatherer.asked == [{}] and doc == s2
    again = gatherer_board.fetch_entities(held=doc)
    assert again is doc and gatherer_board.LAST_FETCH["kind"] == "unchanged"


def test_a_delta_fetch_is_counted_with_its_bytes(gatherer, monkeypatch):
    s1, _s2, _delta = gatherer
    monkeypatch.setattr(fleet, "_GDOC", {"doc": s1, "at": 0.0, "inflight": False})
    fleet._fetch_gatherer_doc()
    c = fleet.gatherer_fetch_counts()
    assert (c["delta"], c["whole"], c["unchanged"]) == (1, 0, 0) and c["bytes"] > 0
