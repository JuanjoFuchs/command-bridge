"""The canvas watcher wakes only for a change a scan could turn into a frame.

The live server's counters: the canvas-watcher thread at 92 s of CPU in 3.35 hours. Every event under the canvas
root woke a listing of every lane folder (38 of them), and agents write their own bookkeeping there all the time:
`_msgs/` commit messages, `_runs/` and `_plants/` files, `_history.md`. None of it can become a frame, so none of it
needs a scan. `_status.*` and `_sequence.*` are frames and still wake it; so does a live frame folder's content.
"""
import time

import pytest

from command_bridge.canvas import folder as fs
from command_bridge.canvas import watcher as wmod

ROOT = "C:/canvas"


@pytest.mark.parametrize("kind,path,dest,wakes", [
    ("modified", "magnus/plan.md", None, True),                 # a frame
    ("created", "magnus/chart.vl.json", None, True),
    ("deleted", "magnus/old.png", None, True),
    ("modified", "magnus/_status.md", None, True),              # the `_` files that are frames
    ("modified", "magnus/_sequence.txt", None, True),
    ("modified", "magnus/board.live/data.json", None, True),    # inside a live frame folder
    ("created", "magnus", None, True),                          # a new lane folder
    ("deleted", "magnus", None, True),
    ("moved", "magnus/x.md.tmp.123", "magnus/x.md", True),      # an atomic save lands under its real name
    ("modified", "magnus/_history.md", None, False),            # an agent's bookkeeping
    ("modified", "procyon/_msgs/fix-msg.txt", None, False),
    ("created", "procyon/_plants/batch.json", None, False),
    ("modified", "procyon/_runs/cpu.md", None, False),
    ("modified", "procyon/_msgs", None, False),                 # the folder of it
    ("modified", "magnus/index.json", None, False),             # the store's own index
    ("modified", "magnus/notes.txt.swp", None, False),
    ("modified", "magnus", None, False),                        # a lane folder's own stamp: its file's event says it
    ("modified", "magnus/README", None, False),                 # no kind a frame can be
    ("modified", "magnus/notes.md/inner.md", None, False),      # inside a folder that is not a live frame
])
def test_which_changes_wake_a_scan(kind, path, dest, wakes):
    assert wmod.wakes(ROOT, kind, f"{ROOT}/{path}", f"{ROOT}/{dest}" if dest else None) is wakes


def test_a_path_outside_the_root_wakes_it_rather_than_risk_a_miss():
    assert wmod.wakes(ROOT, "modified", "C:/elsewhere/x.md", None) is True     # same drive
    assert wmod.wakes(ROOT, "modified", "D:/elsewhere/x.md", None) is True     # another drive


def _wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_bookkeeping_writes_wake_no_scan_and_a_frame_still_lands(tmp_path, monkeypatch):
    (tmp_path / "procyon" / "_msgs").mkdir(parents=True)
    store = fs.FolderStore(tmp_path)
    got = []
    w = wmod.Watcher(store, lambda lane, f: got.append((lane, f["id"])), lambda *a: None)
    scans = []
    real = w.scan
    monkeypatch.setattr(w, "scan", lambda now=None: scans.append(time.monotonic()) or real(now))
    w.start()
    try:
        assert _wait_for(lambda: w.status()["engine"] == "watchdog")
        time.sleep(0.5)
        before = len(scans)
        for n in range(20):
            (tmp_path / "procyon" / "_msgs" / f"m{n}.txt").write_text("x" * n, encoding="utf-8")
            (tmp_path / "procyon" / "_history.md").write_text("h" * n, encoding="utf-8")
            time.sleep(0.05)
        time.sleep(0.6)
        assert len(scans) - before <= 1, f"{len(scans) - before} scans for 40 bookkeeping writes"
        (tmp_path / "procyon" / "_status.md").write_text("# status", encoding="utf-8")
        assert _wait_for(lambda: ("procyon", "_status") in got), got
    finally:
        w.stop()
