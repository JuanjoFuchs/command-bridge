"""Property tests for the turn log's cursor contract (`store.py`).

The examples in `test_store.py` and `test_read_turns_incremental.py` pin the cases someone thought
of. These state the CONTRACT and let Hypothesis look for the case nobody thought of:

1. **Exactly once.** For any log, any interleaving of appends and reads, and any mix of watchers
   (per lane, `addressed_only` or not), resuming from the returned cursor delivers every turn meant
   for that watcher exactly once, in id order, and never a turn meant for someone else. The cost of
   breaking it is a conversation that goes silent: a skipped turn is words nobody answers.
2. **The incremental read is invisible.** However the writer's bytes land (a line split anywhere,
   even inside a UTF-8 character), `read_turns` answers what a fresh parse of the same bytes
   answers. The cache exists for speed (2026-10-07); it must never change an answer.
3. **Garbage never stops the read path.** A line that is not a turn is skipped, never fatal — the
   module's own promise — so no corruption of one line can silence `watch` for every line after it.

Expected values come from an INDEPENDENT model of the lane table in `ai-docs/reference/turn-log.md`
(absent -> default lane, null -> nobody, "everyone" -> all), not from `store.turn_is_for`.
"""
from __future__ import annotations

import json
import os
import string
import tempfile
import threading
import time
from datetime import datetime

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from command_bridge import store

SESSION = "s"
DEFAULT = "claude"
LANES = ["claude", "codex", "atlas"]
ABSENT = object()   # the turn has no `lane` key at all (logged before lanes existed)

PROPS = settings(
    deadline=None,  # disk I/O on Windows is jittery; a deadline would flake, not find bugs
    max_examples=150,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def _base() -> tempfile.TemporaryDirectory:
    # A fresh directory per EXAMPLE: pytest's tmp_path is per test function and would carry the
    # previous example's log (and the read cache's entry for it) into the next one.
    return tempfile.TemporaryDirectory()


def expected_owner(lane):
    """Who receives a turn, straight from the turn-log reference's table."""
    if lane is ABSENT:
        return {DEFAULT}
    if lane is None:
        return set()
    if lane == "everyone":
        return set(LANES)
    return {lane}


lane_values = st.sampled_from([ABSENT, None, "everyone", *LANES])
spoken = st.text(st.characters(codec="utf-8", exclude_categories=("Cs",)), max_size=40)
turn_spec = st.tuples(spoken, st.booleans(), lane_values)   # (text, addressed, lane)

# One watcher: which lane it reads (None = the un-laned, whole-session reader) and whether it
# drops unaddressed turns.
watcher = st.tuples(st.sampled_from([None, *LANES]), st.booleans())


def _append(base, text, addressed, lane):
    if lane is ABSENT:
        return store.append_turn(SESSION, text, 0, 1, addressed, base=base)
    return store.append_turn(SESSION, text, 0, 1, addressed, base=base, lane=lane, stamp_lane=True)


def _wanted(spec, watch_lane, addressed_only):
    _text, addressed, lane = spec
    if addressed_only and not addressed:
        return False
    return watch_lane is None or watch_lane in expected_owner(lane)


@PROPS
@given(
    script=st.lists(st.one_of(turn_spec.map(lambda t: ("append", t)),
                              st.integers(0, 3).map(lambda i: ("read", i))), max_size=40),
    watchers=st.lists(watcher, min_size=1, max_size=4),
    use_watch=st.booleans(),
)
def test_every_turn_reaches_its_watcher_exactly_once(script, watchers, use_watch):
    with _base() as base:
        cursors = [-1] * len(watchers)
        got: list[list[int]] = [[] for _ in watchers]
        specs: list = []

        def read(i):
            lane, addressed_only = watchers[i]
            # Pass only what this watcher sets, so the DEFAULTS are exercised too: a bare
            # `turns_since(session, cursor)` must be the unfiltered, whole-session read.
            kw = {"base": base}
            if addressed_only:
                kw["addressed_only"] = True
            if lane is not None:
                kw.update(lane=lane, default_lane=DEFAULT)
            if use_watch:
                turns, new = store.watch(SESSION, cursors[i], timeout=0, **kw)
            else:
                turns, new = store.turns_since(SESSION, cursors[i], **kw)
            assert new >= cursors[i], "the cursor went backwards"
            assert new == len(specs) - 1, "the cursor did not land on the head of the log"
            got[i].extend(int(t["id"]) for t in turns)
            cursors[i] = new

        for op, arg in script:
            if op == "append":
                specs.append(arg)
                _append(base, *arg)
            elif arg < len(watchers):
                read(arg)
        for i in range(len(watchers)):          # every watcher drains once at the end
            read(i)

        for i, (lane, addressed_only) in enumerate(watchers):
            want = [n for n, s in enumerate(specs) if _wanted(s, lane, addressed_only)]
            assert got[i] == want, f"watcher {watchers[i]} got {got[i]}, owed {want}"


@PROPS
@given(n=st.integers(0, 30))
def test_ids_are_contiguous_from_zero_and_the_head_is_the_last(n):
    with _base() as base:
        assert store.last_turn_id(SESSION, base) == -1
        ids = [store.append_turn(SESSION, "x", 0, 1, True, base=base)["id"] for _ in range(n)]
        assert ids == list(range(n))
        assert store.last_turn_id(SESSION, base) == n - 1
        assert store.next_id(SESSION, base) == n


def _line(i, text):
    return (json.dumps({"id": i, "session": SESSION, "text": text, "addressed": True},
                       ensure_ascii=False) + "\n").encode("utf-8")


def _fresh_parse(data: bytes) -> list[dict]:
    """What the log says, computed WITHOUT the cache: every complete line that parses, plus a
    final unterminated line if it already parses (the documented tail rule)."""
    out = []
    *complete, tail = data.split(b"\n")
    for raw in complete:
        try:
            out.append(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            pass
    if tail.strip():
        try:
            out.append(json.loads(tail.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            pass
    return out


@PROPS
@given(texts=st.lists(spoken, max_size=12), cuts=st.lists(st.integers(0, 10_000), max_size=12))
def test_the_incremental_read_answers_what_a_fresh_parse_answers(texts, cuts):
    data = b"".join(_line(i, t) for i, t in enumerate(texts))
    points = sorted({c % (len(data) + 1) for c in cuts} | {len(data)})
    with _base() as base:
        path = store.log_path(SESSION, base)
        open(path, "wb").close()
        done = 0
        for p in points:
            with open(path, "ab") as fh:
                fh.write(data[done:p])
            done = p
            assert store.read_turns(SESSION, base) == _fresh_parse(data[:p]), f"after {p} bytes"
        assert [t["id"] for t in store.read_turns(SESSION, base)] == list(range(len(texts)))


# Lines a crash, a torn write or a hand edit could leave behind. Each is valid UTF-8; some are
# valid JSON that is not a turn object, which is the case a "skip what does not parse" rule misses.
garbage = st.sampled_from([
    b'{"id": 3, "text": "tor',        # a torn write
    b"null", b"5", b'"text"', b"[]", b"true",
    b'{"id": "seven"}',               # an object whose id is not a number
    b"{}", b'{"text": "no id"}',      # an object with no id at all: never delivered, never the head
    b"\xff\xfe",                      # not UTF-8
    b"",
])


@PROPS
@given(rows=st.lists(st.one_of(spoken.map(lambda t: ("turn", t)), garbage.map(lambda g: ("junk", g))),
                     max_size=15))
def test_a_line_that_is_not_a_turn_never_stops_the_read(rows):
    with _base() as base:
        path = store.log_path(SESSION, base)
        good, nid = [], 0
        with open(path, "wb") as fh:
            for kind, val in rows:
                if kind == "turn":
                    fh.write(_line(nid, val))
                    good.append(nid)
                    nid += 1
                else:
                    fh.write(val + b"\n")
        turns, cursor = store.turns_since(SESSION, -1, base=base)
        assert [t["id"] for t in turns] == good
        assert store.last_turn_id(SESSION, base) == (good[-1] if good else -1)
        assert store.next_id(SESSION, base) == (good[-1] + 1 if good else 0)
        laned, _ = store.turns_since(SESSION, -1, base=base, lane=DEFAULT, default_lane=DEFAULT)
        assert [t["id"] for t in laned] == good


times = st.floats(min_value=0, max_value=1e6, allow_nan=False)
optional_tag = st.one_of(st.just(""), st.text(string.ascii_lowercase, min_size=1, max_size=8))


@PROPS
@given(text=spoken, t0=times, t1=times, addressed=st.booleans(), final=st.booleans(),
       reason=optional_tag, lane=lane_values, source=optional_tag, speaker=optional_tag)
def test_a_turn_reads_back_exactly_as_appended_with_the_documented_schema(
        text, t0, t1, addressed, final, reason, lane, source, speaker):
    """The schema in turn-log.md is what agents parse. What `append_turn` returns is what every
    reader gets back, and the OPTIONAL keys follow the presence rule: `lane` only when stamped,
    `source` / `speaker` only when set — their presence is itself the signal."""
    # Only what is set is passed, so the DEFAULTS are under test too: a plain voice turn, appended
    # with no `source`, must carry no `source` key and an empty `reason`.
    kw = {k: v for k, v in {"reason": reason, "source": source, "speaker": speaker}.items() if v}
    kw["final"] = final
    if lane is not ABSENT:
        kw.update(lane=lane, stamp_lane=True)
    with _base() as base:
        t = store.append_turn(SESSION, text, t0, t1, addressed, base=base, **kw)
        assert store.read_turns(SESSION, base) == [t]
    assert (t["session"], t["text"], t["addressed"], t["final"], t["reason"]) == \
        (SESSION, text, addressed, final, reason)
    for got, want in ((t["t_start"], t0), (t["t_end"], t1)):
        assert abs(got - want) <= 0.0005 + 1e-9, "times are kept to the millisecond"
        assert abs(got * 1000 - round(got * 1000)) < 1e-6
    assert datetime.fromisoformat(t["wall"]).utcoffset() is not None, "wall carries its offset"
    assert ("lane" in t) is (lane is not ABSENT)
    if lane is not ABSENT:
        assert t["lane"] == lane
    assert t.get("source", "") == source and (("source" in t) is bool(source))
    assert t.get("speaker", "") == speaker and (("speaker" in t) is bool(speaker))


@PROPS
@given(first=st.lists(spoken, min_size=1, max_size=8), second=st.lists(spoken, max_size=8),
       keep=st.integers(0, 8))
def test_a_replaced_log_is_read_as_the_new_file(first, second, keep):
    """`os.replace` of the log (a restore, a migration) must never be answered from the old
    file's cache — even when the new one starts with the same lines and is longer."""
    with _base() as base:
        path = store.log_path(SESSION, base)
        old = b"".join(_line(i, t) for i, t in enumerate(first))
        with open(path, "wb") as fh:
            fh.write(old)
        store.read_turns(SESSION, base)                         # warm the cache
        shared = first[:keep]
        new = b"".join(_line(i, t) for i, t in enumerate(shared + ["changed"] + second))
        tmp = path + ".new"
        with open(tmp, "wb") as fh:
            fh.write(new)
        _replace(tmp, path)
        assert store.read_turns(SESSION, base) == _fresh_parse(new)


def _replace(src: str, dst: str) -> None:
    """`os.replace`, retried briefly: on Windows a scanner can hold a just-written file for a
    moment (WinError 5, measured 1 in 3,000), which is the test's environment failing, not the
    read path. Hypothesis reported it as a flaky failure until this retried."""
    for _ in range(50):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(0.01)
    os.replace(src, dst)


def test_watch_waits_out_its_timeout_on_a_quiet_log(tmp_path):
    """An empty `watch` is a heartbeat AFTER the timeout, not an immediate return — an agent
    looping on an instant empty would spin instead of block."""
    start = time.monotonic()
    turns, cursor = store.watch(SESSION, -1, timeout=0.3, poll=0.02, base=str(tmp_path))
    assert (turns, cursor) == ([], -1)
    assert time.monotonic() - start >= 0.3


def test_watch_returns_a_turn_that_arrives_while_it_waits(tmp_path):
    base = str(tmp_path)
    threading.Timer(0.1, lambda: store.append_turn(SESSION, "late", 0, 1, True, base=base)).start()
    start = time.monotonic()
    turns, cursor = store.watch(SESSION, -1, timeout=5, poll=0.02, base=base)
    assert [t["text"] for t in turns] == ["late"] and cursor == 0
    assert time.monotonic() - start < 4, "returned on the turn, not on the timeout"
