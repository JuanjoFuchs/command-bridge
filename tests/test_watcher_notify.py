"""Spec 055: the canvas folder watcher wakes on OS change notifications instead of polling 5x a second.

JJ, 2026-10-15 14:47-14:49, cutting file operations further: "Yes, I would use watchdog too. I don't
know why we chose not to." The scan, debounce, hash-diff and ignore rules are unchanged; what changes is
WHEN a scan runs: on a change event, every POLL while something is settling, and otherwise only every
FALLBACK_POLL (a safety net for drives that deliver no events). If the observer cannot start or dies,
the watcher polls at POLL as before.
"""
import sys
import time

from command_bridge.canvas import folder as fs
from command_bridge.canvas import watcher as wmod


def _wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _watcher(tmp_path):
    (tmp_path / "magnus").mkdir()
    store = fs.FolderStore(tmp_path)
    got = []
    w = wmod.Watcher(store, lambda lane, f: got.append((lane, f["id"])), lambda *a: None)
    return w, got


def test_a_new_frame_lands_by_notification(tmp_path):
    w, got = _watcher(tmp_path)
    w.start()
    try:
        assert _wait_for(lambda: w.status()["engine"] == "watchdog")
        time.sleep(0.3)
        (tmp_path / "magnus" / "plan.md").write_text("# plan", encoding="utf-8")
        assert _wait_for(lambda: ("magnus", "plan") in got), got
    finally:
        w.stop()


def test_an_idle_folder_is_not_rescanned_five_times_a_second(tmp_path, monkeypatch):
    w, _got = _watcher(tmp_path)
    scans = []
    real = w.scan
    monkeypatch.setattr(w, "scan", lambda now=None: scans.append(time.monotonic()) or real(now))
    w.start()
    try:
        assert _wait_for(lambda: w.status()["engine"] == "watchdog")
        time.sleep(0.5)
        before = len(scans)
        time.sleep(1.5)
        assert len(scans) - before <= 1, f"{len(scans) - before} scans in 1.5 s of quiet"
    finally:
        w.stop()


def test_without_watchdog_it_polls_as_before(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "watchdog.observers", None)      # import fails
    w, got = _watcher(tmp_path)
    w.start()
    try:
        assert _wait_for(lambda: w.status()["engine"] == "poll")
        assert w.status()["poll_s"] == wmod.POLL
        (tmp_path / "magnus" / "plan.md").write_text("# plan", encoding="utf-8")
        assert _wait_for(lambda: ("magnus", "plan") in got), got
    finally:
        w.stop()


def test_a_dead_observer_falls_back_to_polling(tmp_path):
    w, got = _watcher(tmp_path)
    w.start()
    try:
        assert _wait_for(lambda: w.status()["engine"] == "watchdog")
        obs = w._observer
        assert obs is not None
        obs.stop()                                                        # it dies
        obs.join(2)
        # Within the idle wait already in progress (FALLBACK_POLL) it notices, and polls from then on.
        (tmp_path / "magnus" / "late.md").write_text("# late", encoding="utf-8")
        assert _wait_for(lambda: ("magnus", "late") in got, timeout=wmod.FALLBACK_POLL + 2), got
        assert w.status()["engine"] == "poll" and w.status()["poll_s"] == wmod.POLL
    finally:
        w.stop()
