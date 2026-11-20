"""Spec 054: `serve` must not churn the disk. JJ, 2026-10-15 14:32: "And we definitely should cut our
own churn ourselves."

Measured on the live server: ~22,600 non-read/write file operations a second, which kept Microsoft
Defender busy. Two loops made nearly all of it: the canvas watcher stat'ed every lane file twice
every 200 ms, and the fleet pass read each session log once per REGISTRY ENTRY (160 entries, 18
distinct logs) every 2 s, reopening logs that had not grown. These tests hold the property at the
filesystem boundary: no per-file stat call in a watcher scan, one read per distinct log per pass,
and no open of a log that has not grown.
"""
import datetime as dt
import json
import os

from command_bridge import fleet
from command_bridge.canvas import folder as fs
from command_bridge.canvas import watcher as wmod


def test_log_path_creates_its_directory_once(tmp_path, monkeypatch):
    """Spec 056: every `/status` resolved the log path three times, and each call ran
    os.makedirs(exist_ok=True), ~20 file operations. Every watching agent asks /status at
    least once a second."""
    from command_bridge import store
    made = []
    real = os.makedirs
    monkeypatch.setattr(os, "makedirs", lambda *a, **k: made.append(a[0]) or real(*a, **k))
    base = str(tmp_path / "sessions")
    p1 = store.log_path("dev", base)
    p2 = store.log_path("dev", base)
    assert p1 == p2 and os.path.isdir(base) and made == [base]


def _store(tmp_path, lanes=3, files=20):
    for i in range(lanes):
        d = tmp_path / f"lane{i}"
        d.mkdir()
        for j in range(files):
            (d / f"f{j}.md").write_text(f"# {j}", encoding="utf-8")
    return fs.FolderStore(tmp_path)


def test_a_watcher_scan_makes_no_per_file_stat_call(tmp_path, monkeypatch):
    store = _store(tmp_path)
    w = wmod.Watcher(store, lambda *a: None, lambda *a: None)
    w.scan(0.0)
    calls = []
    real = os.stat
    monkeypatch.setattr(os, "stat", lambda *a, **k: calls.append(a[0]) or real(*a, **k))
    w.scan(1.0)
    assert len(calls) == 0, f"{len(calls)} stat calls for 60 files"


def test_the_scan_still_sees_an_edit_a_new_file_and_a_deletion(tmp_path):
    store = _store(tmp_path, lanes=1, files=2)
    up, gone = [], []
    w = wmod.Watcher(store, lambda lane, f: up.append((lane, f["id"])), lambda lane, fid, name: gone.append(name))
    w.scan(0.0)
    (tmp_path / "lane0" / "new.md").write_text("# new", encoding="utf-8")
    (tmp_path / "lane0" / "f0.md").write_text("# changed and longer", encoding="utf-8")
    with store.known_lock:
        store.known.setdefault("lane0", {})["f1.md"] = "h"
    (tmp_path / "lane0" / "f1.md").unlink()
    w.scan(1.0)
    w.scan(2.0)                                         # past the settle window
    assert ("lane0", "new") in up and ("lane0", "f0") in up
    assert gone == ["f1.md"]


def _use(tid, ts):
    return json.dumps({"timestamp": ts, "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "Read", "input": {"file_path": "/x/a.py"}}]}})


def test_a_pass_reads_each_distinct_log_once(tmp_path, monkeypatch):
    reg = tmp_path / "reg"
    reg.mkdir()
    log = tmp_path / "s.jsonl"
    log.write_text(_use("a", dt.datetime.now(dt.timezone.utc).isoformat()) + "\n", encoding="utf-8")
    for i in range(5):                                   # one lane relaunched into five panes
        (reg / f"p{i}.json").write_text(json.dumps({"lane": "vega", "pane": f"w:p{i}", "harness": "claude-code",
                                                    "log_path": str(log)}), encoding="utf-8")
    monkeypatch.setattr(fleet.config, "fleet_registry_dir", lambda: str(reg))
    reads = []
    real = fleet.READERS["claude-code"]
    monkeypatch.setitem(fleet.READERS, "claude-code", lambda p, s: reads.append(p) or real(p, s))
    board = fleet.build_board(1)
    assert len(board["lanes"]) == 5 and len(reads) == 1
    assert all(r["activity"]["files"] for r in board["lanes"])


def test_a_log_that_has_not_grown_is_not_reopened(tmp_path, monkeypatch):
    log = tmp_path / "s.jsonl"
    log.write_text(_use("a", dt.datetime.now(dt.timezone.utc).isoformat()) + "\n", encoding="utf-8")
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    fleet._LOG_STATE.pop(str(log), None)
    first = fleet._read_claude_log(str(log), since)
    reads_before = first["counts"]["read"]          # the counts dict is cumulative and shared
    opened = []
    real = open
    monkeypatch.setattr(fleet, "open", lambda *a, **k: opened.append(a[0]) or real(*a, **k), raising=False)
    again = fleet._read_claude_log(str(log), since)
    assert opened == [] and again["files"] == first["files"]
    with real(log, "a", encoding="utf-8") as f:                 # it grows: read the new bytes
        f.write(_use("b", dt.datetime.now(dt.timezone.utc).isoformat()) + "\n")
    grown = fleet._read_claude_log(str(log), since)
    assert opened == [str(log)] and grown["counts"]["read"] == reads_before + 1
