"""`lane_unanswered` reads only the turns it has not already weighed (the 2026-11-13 CPU find).

magnus: JJ kept seeing 100% CPU. py-spy put the server's event loop in `lane_unanswered` in 6 of 10
dumps: it walked the WHOLE turn log once per lane on every snapshot (22,303 turns x 15 lanes, ~70 ms), and
the status pump snapshots every second, five times a second while he talks, plus every `/status`. The log is
read incrementally already; the walk over it was not. Now each lane keeps where it stopped and only the new
turns are weighed, and a lane whose read cursor moved restarts from that cursor (ids are in log order), never
from the top of the log. The output is unchanged: the reference below is the old walk, verbatim in effect.
"""
import random

import pytest

from command_bridge import server, store


def _reference(st) -> dict:
    """The pre-fix algorithm: every turn, every lane."""
    import time
    now = time.time()
    out = {}
    turns = store.read_turns(st.session)
    for lane in st.lanes.names:
        since_id = st.lane_read_through.get(lane)
        if since_id is None:
            since_id = st.baseline_turn_id
        oldest = None
        for turn in turns:
            if not turn.get("addressed") or int(turn.get("id", -1)) <= since_id:
                continue
            if not store.turn_is_for(turn, lane, st.lanes.default):
                continue
            at = st._turn_wall_seconds(turn)
            if at is not None:
                oldest = at if oldest is None else min(oldest, at)
        if oldest is not None:
            out[lane] = round(max(0.0, now - oldest), 1)
    return out


def _same(a: dict, b: dict) -> bool:
    return a == b


@pytest.fixture
def both(st, monkeypatch):
    """`(scan, reference)` read at ONE instant: the clock is frozen for the pair, so they can be compared exactly.

    They used to read `time.time()` each, and under load (the full suite at below-normal priority) more
    than the 0.2 s tolerance passed between the two, so a correct scan read 6.6 s against the walk's 6.8 s and the
    test failed on main and branches alike. The ages come from the same turns, so with one clock they are equal."""
    import time

    def read():
        t = time.time()
        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: t)
            return st.lane_unanswered(), _reference(st)
    return read


@pytest.fixture
def st(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "claude")
    s = server.TunnelState("t", token=None)        # no log yet: baseline -1, the walk-from-the-top case
    s.lanes = server.lanes_mod.LaneRegistry("claude")
    for name in ("codex", "orion", "vela"):
        s.lanes.add(name)
    return s


def _say(lane, addressed=True, text="x"):
    store.append_turn("t", text, 0.0, 1.0, addressed, lane=lane, stamp_lane=True)


def test_it_answers_exactly_what_the_whole_log_walk_answered(st, both):
    rng = random.Random(7)
    lanes = ["claude", "codex", "orion", "vela", store.BROADCAST, None]
    for step in range(400):
        _say(rng.choice(lanes), addressed=rng.random() < 0.8)
        if rng.random() < 0.15:                      # a lane answers: its read cursor moves
            last = store.last_turn_id("t")
            st.lane_read_through[rng.choice(["claude", "codex", "orion", "vela"])] = rng.randint(-1, last)
        if step % 7 == 0:
            assert _same(*both()), step
    assert _same(*both())


def test_a_slow_machine_between_the_two_reads_changes_nothing(st, both, monkeypatch):
    """The failure, forced: the clock moves a second between the scan and the walk. Mutation: read the two
    on their own clocks again (drop the freeze in `both`) and this goes red."""
    import time
    for lane in ("claude", "codex"):
        _say(lane)
    real, calls = time.time, [0]

    def drifting():
        calls[0] += 1
        return real() + calls[0]                     # every read a second later than the one before
    monkeypatch.setattr(time, "time", drifting)
    assert _same(*both())


class _Counting(dict):
    seen = 0

    def get(self, *a, **kw):
        if a and a[0] == "addressed":
            _Counting.seen += 1
        return super().get(*a, **kw)


@pytest.fixture
def counted(monkeypatch):
    real = store.read_turns
    wrapped: dict[int, _Counting] = {}

    def read(session, base=None):
        return [wrapped.setdefault(id(t), _Counting(t)) for t in real(session, base)]
    monkeypatch.setattr(server.store, "read_turns", read)

    def visits(fn):
        _Counting.seen = 0
        fn()
        return _Counting.seen
    return visits


def test_a_snapshot_with_no_new_turns_weighs_none_of_the_old_ones(st, counted):
    for i in range(300):
        _say(["claude", "codex", "orion"][i % 3])
    counted(st.lane_unanswered)                      # the first pass may walk them, once
    assert counted(st.lane_unanswered) == 0, "a lane with no cursor must not re-walk the log every snapshot"
    _say("codex")
    assert counted(st.lane_unanswered) <= len(st.lanes.names), "one new turn, weighed once per lane at most"


def test_a_moved_cursor_restarts_from_the_cursor_not_the_top(st, counted):
    for _ in range(300):
        _say("claude")
    counted(st.lane_unanswered)
    st.lane_read_through["claude"] = store.last_turn_id("t") - 3
    assert counted(st.lane_unanswered) <= 3
    assert "claude" in st.lane_unanswered()
    st.lane_read_through["claude"] = store.last_turn_id("t")
    assert "claude" not in st.lane_unanswered(), "answering clears the debt"


def test_a_rewritten_log_is_read_again(st, both):
    for _ in range(5):
        _say("claude")
    assert "claude" in st.lane_unanswered()
    with open(store.log_path("t"), "w", encoding="utf-8"):
        pass                                         # the log was replaced by an empty one
    assert st.lane_unanswered() == {}
    _say("codex")
    assert _same(*both()) and "codex" in st.lane_unanswered()


def test_a_log_replaced_by_a_longer_one_is_read_again(st, both):
    # Not shorter, so only noticing that the first turn is a different one can tell.
    for _ in range(5):
        _say("claude")
    assert "claude" in st.lane_unanswered()
    with open(store.log_path("t"), "w", encoding="utf-8"):
        pass
    for _ in range(8):
        _say("codex")
    got, ref = both()
    assert _same(got, ref) and "claude" not in got and "codex" in got
