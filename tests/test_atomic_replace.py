"""One atomic write for the canvas and live frames, with a bounded retry while another process holds the target.

Windows refuses to rename over a file another process has open (WinError 5): a frame-apps test hit it on tasks.html
(procyon, 2026-11-18), and the archive hit it on index.json (regulus). vela 13:50: one shared helper, a few tries
under a second, then raise as before. A reader thread holding the target open stands in for the canvas watcher.
"""
from __future__ import annotations

import os
import threading
import time

import pytest

from command_bridge import live
from command_bridge.canvas import folder as fs

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the rename-over-an-open-file refusal is Windows'")


def _hold(path, seconds: float) -> threading.Thread:
    opened = threading.Event()

    def run():
        with open(path, "rb"):
            opened.set()
            time.sleep(seconds)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    opened.wait(2)
    return t


@pytest.mark.parametrize("write", [
    lambda p: fs._atomic_write(p, b"new"),
    lambda p: live.atomic_write(p, "new"),
], ids=["canvas", "live"])
def test_a_reader_holding_the_file_briefly_does_not_fail_the_write(tmp_path, write):
    target = tmp_path / "frame.html"
    target.write_text("old", encoding="utf-8")
    t = _hold(target, 0.3)
    write(target)                                              # waits out the reader instead of raising
    t.join()
    assert target.read_text(encoding="utf-8") == "new"
    assert not [p for p in tmp_path.iterdir() if p.name != "frame.html"], "no temp file left"


def test_a_file_held_for_long_still_raises_within_a_second(tmp_path):
    target = tmp_path / "index.json"
    target.write_text("old", encoding="utf-8")
    t = _hold(target, 3.0)
    t0 = time.monotonic()
    with pytest.raises(PermissionError):
        fs._atomic_write(target, b"new")
    assert time.monotonic() - t0 < 1.5
    t.join()
    assert target.read_text(encoding="utf-8") == "old"
