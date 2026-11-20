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
import sys
import threading
import time

from command_bridge import cli


def test_a_concurrent_reader_never_sees_an_empty_state():
    session = "atomic"
    big = {f"lane{i}": {f"frame{j}": "x" * 40 for j in range(60)} for i in range(40)}   # ~150 KB
    cli._update_session_state(session, canvas_reported=big, empty_streak=1)
    assert cli._session_state(session).get("empty_streak") == 1, "the precondition: it is on disk"

    stop = threading.Event()
    errors: list[BaseException] = []

    def writer():
        n = 0
        try:
            while not stop.is_set():
                n += 1
                cli._update_session_state(session, empty_streak=n)
        except BaseException as e:      # noqa: BLE001 — surfaced below
            errors.append(e)

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)          # interleave the reader inside each write
    th = threading.Thread(target=writer)
    th.start()
    empty = reads = 0
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            reads += 1
            if "canvas_reported" not in cli._session_state(session):
                empty += 1
    finally:
        stop.set()
        th.join()
        sys.setswitchinterval(old)
    assert not errors, errors
    assert reads > 50, "the reader must actually have raced the writer"
    assert empty == 0, f"{empty} of {reads} reads saw the state without its memo"


def test_the_write_leaves_no_temp_file_behind(tmp_path):
    cli._update_session_state("tidy", empty_streak=3)
    folder = os.path.dirname(cli._backoff_path("tidy"))
    assert [n for n in os.listdir(folder) if n.startswith("tidy.")] == ["tidy.watch.json"]
    with open(cli._backoff_path("tidy"), encoding="utf-8") as fh:
        assert json.load(fh) == {"empty_streak": 3}


def test_a_write_still_keeps_the_other_tenants_fields():
    cli._update_session_state("tenants", empty_streak=2)
    cli._update_session_state("tenants", next_why_sent={"a": 1})
    assert cli._session_state("tenants") == {"empty_streak": 2, "next_why_sent": {"a": 1}}
