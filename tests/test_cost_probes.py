"""Two counters, to place two costs before any fix (the lead: "No fix until a counter shows the cause").

A lead's say with --answers or --show still waits about 0.6 s in `_owed_said` with ~47 ms of CPU: waiting, not
computing, and nothing says on what. And `git status` ran more a minute after a change meant to make it run less, with
no way to tell which repository ran it. So the owed step is charged by part (its lock wait, the folder scan, the
ledger read, the count, the shown frame's hash, the record), and git's counts are kept per repository.
"""
from __future__ import annotations

import threading
import time

from command_bridge import gitruns, loopcost, owed


def _parts():
    return {r[0]: r for r in ((n, *v) for n, v in loopcost.STATE["parts"].items())}


def test_the_owed_count_is_charged_by_part(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    owed._cache.clear()
    lane = tmp_path / "s.canvas" / "lead"
    lane.mkdir(parents=True)
    (lane / "plan.md").write_text("# plan", encoding="utf-8")
    loopcost.STATE["parts"].clear()
    owed.owed("s", "lead", lane)
    owed.frame_sha(lane, "plan")
    owed.record("s", "said", clip="c1", lane="lead", answers=[])
    got = set(_parts())
    assert {"owed.lock_wait", "owed.baseline", "owed.scan", "owed.load", "owed.count", "owed.frame_sha",
            "owed.record"} <= got, got


def test_the_lock_wait_is_its_own_part_and_counts_the_wait(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    owed._cache.clear()
    loopcost.STATE["parts"].clear()
    held = threading.Event()
    done = threading.Event()

    def holder():
        with owed._locked():
            held.set()
            time.sleep(0.3)
        done.set()
    threading.Thread(target=holder).start()
    held.wait(2)
    owed.record("s", "said", clip="c1", lane="lead", answers=[])
    done.wait(2)
    calls, cpu, wall = loopcost.STATE["parts"]["owed.lock_wait"][:3]
    assert wall >= 0.2, f"the 0.3 s the holder kept the lock shows as wait: {wall:.3f} s"
    assert cpu < 0.1


def test_git_counts_are_kept_per_repository():
    gitruns.reset()
    gitruns.note(["git", "-C", "D:/repo/a", "status", "--porcelain"])
    gitruns.note(["git", "-C", "D:/repo/a", "status", "--porcelain"])
    gitruns.note(["git", "-C", "D:/repo/b", "diff"])
    gitruns.note(["git", "status"])
    snap = gitruns.snapshot()
    assert snap["counts"] == {"status": 3, "diff": 1}, "the totals as before"
    assert snap["by_root"][0] == {"root": "D:/repo/a", "counts": {"status": 2}}
    assert {"root": "D:/repo/b", "counts": {"diff": 1}} in snap["by_root"]
    assert {"root": "(cwd)", "counts": {"status": 1}} in snap["by_root"]


def test_the_repository_is_the_last_dash_C_with_dash_c_pairs_skipped():
    assert gitruns.root_of(["git", "-c", "k=v", "-C", "D:/a", "status"]) == "D:/a"
    assert gitruns.root_of(["git", "-C", "D:/a", "-C", "D:/b", "status"]) == "D:/b"
    assert gitruns.root_of(["git", "status", "-C", "D:/x"]) == "(cwd)", "after the subcommand it is not git's -C"


def test_the_per_repository_table_is_bounded():
    gitruns.reset()
    for n in range(gitruns.ROOTS_MAX + 50):
        gitruns.note(["git", "-C", f"D:/r{n}", "status"])
    assert len(gitruns.CALLS["by_root"]) <= gitruns.ROOTS_MAX + 1
    assert sum(sum(v.values()) for v in gitruns.CALLS["by_root"].values()) == gitruns.ROOTS_MAX + 50, \
        "past the bound, counted under (other), never dropped"
    assert len(gitruns.snapshot()["by_root"]) <= gitruns.ROOTS_SHOWN
