"""The session state file is never seen half-written.

`<session>.watch.json` holds every agent's bookkeeping for a session: the watch backoff, the `next_why`
memo and the canvas_check memo (spec 061). Some 29 agents read and write it at once. It was written with
`open(path, "w")`, which empties the file before the new contents land, and `_session_state` reads a
missing, empty or garbled file as `{}` — so a reader in that window got `{}` and wrote back only its own
fields, and every other memo was gone (2026-11-13: a frame's wall_of_text, its file untouched since
13:08, was reported again at 15:17). Now the writer writes a temp file and swaps it in.
"""
import json
import os
import threading
from typing import Any

from command_bridge import cli


def test_a_reader_at_any_point_of_a_write_sees_a_whole_state(monkeypatch):
    """A reader at every point of a write reads the whole old state or the whole new one: before the write starts,
    halfway through the new contents, just before the swap, and after it.

    THE POINTS ARE FORCED, NOT RACED. A reader thread racing the writer left it to the scheduler whether a read ever
    landed inside a write: a clock-bound count, then a count of distinct writes seen, then a lock step between the two
    threads, and under a loaded one-core suite the last still starved and timed out, proving nothing either way. Here
    the writer's own `json.dump` writes half the new state, flushes it, and reads the state file from inside the write
    before it finishes; `os.replace` reads just before and just after the swap. Same reads on any load. The first swap
    is refused with the PermissionError Windows gives while another process holds the file open (the shape of the loss
    the temp file was built against): a reader meanwhile still reads the old state, and the write retries and lands."""
    session = "atomic"
    big = {f"lane{i}": {f"frame{j}": "x" * 40 for j in range(60)} for i in range(40)}   # ~150 KB
    cli._update_session_state(session, canvas_reported=big, empty_streak=1)
    assert cli._session_state(session).get("empty_streak") == 1, "the precondition: it is on disk"

    reads: list[tuple[str, Any]] = []

    def read(point: str) -> None:
        got = cli._session_state(session)
        reads.append((point, got.get("empty_streak") if got.get("canvas_reported") == big else "partial"))

    real_dump, real_replace = json.dump, os.replace

    def dump_halfway(obj, fh, *a, **k):
        text = json.dumps(obj, *a, **k)
        fh.write(text[:len(text) // 2])
        fh.flush()
        read("mid-write")
        fh.write(text[len(text) // 2:])

    refused: list[bool] = []
    state_file = os.path.normcase(os.path.abspath(cli._backoff_path(session)))
    open_refusals: list[bool] = []
    real_open = open

    def open_seen(file, mode="r", *a, **k):
        """The READER's side of a swap: Windows refuses to open the file in the instant it is replaced. Armed once."""
        if (open_refusals == [True] and "r" in mode and "+" not in mode
                and os.path.normcase(os.path.abspath(str(file))) == state_file):
            open_refusals.append(False)
            raise PermissionError(13, "being replaced")
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr(cli, "open", open_seen, raising=False)        # cli's own name for open, nobody else's

    def replace_seen(src, dst):
        if not refused:                              # the first swap is refused, as another process holding the file
            refused.append(True)                     # open makes it on Windows: the write must retry, never be lost
            open_refusals.append(True)               # and the read there finds the file mid-swap: it must retry too,
            read("before swap")                      # never take the file as empty (the loss the temp file fixed)
            raise PermissionError(13, "in use by another process")
        read("retried swap")
        real_replace(src, dst)
        read("after swap")

    monkeypatch.setattr(cli.json, "dump", dump_halfway)
    monkeypatch.setattr(cli.os, "replace", replace_seen)
    read("before write")
    cli._update_session_state(session, empty_streak=2)
    monkeypatch.setattr(cli.json, "dump", real_dump)
    monkeypatch.setattr(cli.os, "replace", real_replace)
    monkeypatch.delattr(cli, "open")

    assert open_refusals == [True, False], "the reader's open at the swap was refused once (a check, not a reading)"

    assert [p for p, _ in reads] == ["before write", "mid-write", "before swap", "retried swap", "after swap"], \
        f"every point was read (a write that skips the temp file, the swap or its retry reads fewer): {reads}"
    assert reads == [("before write", 1), ("mid-write", 1), ("before swap", 1), ("retried swap", 1), ("after swap", 2)], reads


def test_the_write_leaves_no_temp_file_behind(tmp_path):
    cli._update_session_state("tidy", empty_streak=3)
    folder = os.path.dirname(cli._backoff_path("tidy"))
    # the lock file stays (an empty file the next writer locks again, cli._StateLock); no temp file does
    assert sorted(n for n in os.listdir(folder) if n.startswith("tidy.")) == ["tidy.watch.json", "tidy.watch.json.lock"]
    with open(cli._backoff_path("tidy"), encoding="utf-8") as fh:
        assert json.load(fh) == {"empty_streak": 3}


def _interleave(monkeypatch, first, second):
    """`first` runs until its first read of the state, then waits up to 0.5 s for `second` to finish whole.
    Unlocked, `second` finishes inside that window and `first` then writes what it read before it; locked,
    `second` waits for `first`, and the window passes."""
    real = cli._session_state
    first_read, second_done = threading.Event(), threading.Event()
    held = []

    def read(session):
        got = real(session)
        if threading.current_thread().name == "first" and not held:
            held.append(True)
            first_read.set()
            second_done.wait(0.5)
        return got
    monkeypatch.setattr(cli, "_session_state", read)

    def run_second():
        first_read.wait(5)
        second()
        second_done.set()
    a = threading.Thread(target=first, name="first")
    b = threading.Thread(target=run_second, name="second")
    a.start()
    b.start()
    a.join(10)
    b.join(10)
    return real


def test_two_writers_at_once_lose_nothing(monkeypatch):
    """A lane's first `delivered` cursor was lost to another agent's write landing between its read and its
    replace, so the bare `next` its watch printed was refused `no_cursor`. One writer at a time keeps both."""
    cli._set_state_entry("race", "delivered", "vela", 1)
    real = _interleave(monkeypatch,
                       lambda: cli._set_state_entry("race", "delivered", "fable", 102),
                       lambda: cli._set_state_entry("race", "delivered", "magnus", 104))
    assert real("race")["delivered"] == {"vela": 1, "fable": 102, "magnus": 104}


def test_a_watch_records_its_cursor_against_the_map_as_it_is_now(monkeypatch):
    """`_record_delivered` reads the map to see whether its cursor moved; what it writes is its own lane's entry,
    never the whole map as it read it, which would put back every other lane's entry as it was then."""
    import types
    cli._set_state_entry("stale", "delivered", "vela", 1)
    args = types.SimpleNamespace(session="stale", lane="fable")
    real = _interleave(monkeypatch,
                       lambda: cli._record_delivered(args, {"cursor": 102}),
                       lambda: cli._set_state_entry("stale", "delivered", "magnus", 104))
    assert real("stale")["delivered"] == {"vela": 1, "fable": 102, "magnus": 104}
    assert cli._delivered_cursor(real("stale"), "fable") == 102      # the bare re-arm resumes, not no_cursor


def test_taking_a_lanes_refused_says_hands_over_exactly_what_it_removed(monkeypatch):
    """`_take_unspoken` read the list, then dropped the key: a refusal recorded in between was dropped unseen."""
    import types
    cli._set_state_entry("take", "unspoken", "fable", [{"at": "1", "code": "unread_turns"}])
    args = types.SimpleNamespace(session="take", lane="fable")
    box = {}
    real = _interleave(monkeypatch,
                       lambda: box.update(got=cli._take_unspoken(args)),
                       lambda: cli._set_state_entry("take", "unspoken", "fable",
                                                    [{"at": "1", "code": "unread_turns"}, {"at": "2", "code": "user_speaking"}]))
    left = (real("take").get("unspoken") or {}).get("fable") or []
    assert sorted(u["at"] for u in box["got"] + left) == ["1", "2"], (box["got"], left)


def test_a_write_still_keeps_the_other_tenants_fields():
    cli._update_session_state("tenants", empty_streak=2)
    cli._update_session_state("tenants", next_why_sent={"a": 1})
    assert cli._session_state("tenants") == {"empty_streak": 2, "next_why_sent": {"a": 1}}
