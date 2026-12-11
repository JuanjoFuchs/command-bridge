"""Spec 069 from the CLI: `canvas copy` records where a frame came from, and `status --lane <lead>` lists the queue.
No server: `_request` is stubbed, and the canvas lives under tmp_path."""
from __future__ import annotations

import argparse
import os
import time

import pytest

from command_bridge import cli, liaison, owed


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    owed._cache.clear()
    liaison.save("s", {"magnus": ["atlas"]})          # magnus leads, atlas works
    return tmp_path


def _copy(sessions, text="# plan", to="magnus", media=None):
    src = sessions / "s.canvas" / "atlas"
    src.mkdir(parents=True, exist_ok=True)
    (src / "plan.md").write_text(text)
    for name, data in (media or {}).items():
        (src / name).write_bytes(data)
    return cli._canvas_copy(argparse.Namespace(session="s", lane=to, from_lane="atlas", frame="plan", as_id=""))


def test_canvas_copy_records_the_sender(sessions):
    assert _copy(sessions)["copied"] is True
    recs = owed.load("s")
    assert [r["k"] for r in recs] == ["baseline", "copied"], "the baseline is taken before the copy lands"
    assert (recs[1]["lane"], recs[1]["frame"], recs[1]["from"]) == ("magnus", "plan", "atlas")
    assert recs[0]["frames"] == {}


def test_a_copy_to_a_worker_writes_no_baseline(sessions):
    """A worker that leads later must count from a baseline taken then, not one left stale by an old copy."""
    (sessions / "s.canvas" / "bob").mkdir(parents=True)
    assert _copy(sessions, to="bob")["copied"] is True
    assert [r["k"] for r in owed.load("s")] == ["copied"]


def test_a_recopy_with_a_new_picture_under_the_same_markdown_is_changed(sessions):
    lane_dir = sessions / "s.canvas" / "magnus"
    page = "# plan\n![](pic.png)\n"
    _copy(sessions, page, media={"pic.png": b"one"})
    owed.record("s", "shown", lane="magnus", frame="plan", sha=owed.frame_sha(lane_dir, "plan"))
    later = time.time() + 5
    _copy(sessions, page, media={"pic.png": b"one"})
    os.utime(lane_dir / "plan.md", (later, later))
    assert owed.owed("s", "magnus", lane_dir) == [], "same page, same picture"
    _copy(sessions, page, media={"pic.png": b"two"})
    os.utime(lane_dir / "plan.md", (later + 5, later + 5))
    assert [(i["kind"], i["id"]) for i in owed.owed("s", "magnus", lane_dir)] == [("changed", "plan")]


def test_a_new_picture_under_an_untouched_page_is_changed(sessions):
    lane_dir = sessions / "s.canvas" / "magnus"
    _copy(sessions, "# plan\n![](pic.png)\n", media={"pic.png": b"one"})
    owed.record("s", "shown", lane="magnus", frame="plan", sha=owed.frame_sha(lane_dir, "plan"))
    past = time.time() - 60
    os.utime(lane_dir / "plan.md", (past, past))          # the page itself was not touched after the show
    (lane_dir / "pic.png").write_bytes(b"two")
    later = time.time() + 5
    os.utime(lane_dir / "pic.png", (later, later))
    assert [(i["kind"], i["id"]) for i in owed.owed("s", "magnus", lane_dir)] == [("changed", "plan")]


def test_embedded_images_follow_the_pages_own_rule(sessions):
    """The page draws an image inside its document only while the document is not hidden for age and the image was
    not shown alone recently; otherwise the image is a card of its own, and owed as one."""
    lane_dir = sessions / "s.canvas" / "magnus"
    lane_dir.mkdir(parents=True)
    (lane_dir / "doc.md").write_text("![](pic.png)")
    (lane_dir / "pic.png").write_bytes(b"x")
    assert sorted(owed.scan(lane_dir)) == ["doc"], "inside a fresh document"
    old = time.time() - 3 * 86400
    os.utime(lane_dir / "doc.md", (old, old))             # the document is hidden for age
    assert sorted(owed.scan(lane_dir)) == ["doc", "pic"]
    os.utime(lane_dir / "doc.md", None)
    (lane_dir / "index.json").write_text('{"version": 1, "frames": [{"id": "pic", "file": "pic.png", "shown": %f}]}'
                                         % time.time())   # shown alone just now
    assert sorted(owed.scan(lane_dir)) == ["doc", "pic"]


def test_a_baseline_frame_touched_on_disk_with_the_same_bytes_is_not_changed(sessions):
    lane_dir = sessions / "s.canvas" / "magnus"
    lane_dir.mkdir(parents=True)
    (lane_dir / "old.md").write_text("x")
    assert owed.owed("s", "magnus", lane_dir) == []
    later = time.time() + 5
    os.utime(lane_dir / "old.md", (later, later))
    assert owed.owed("s", "magnus", lane_dir) == []


def test_a_frame_copied_before_the_lanes_first_count_is_owed_not_folded_into_the_baseline(sessions):
    lane_dir = sessions / "s.canvas" / "magnus"
    lane_dir.mkdir(parents=True)
    (lane_dir / "old.md").write_text("x")
    assert _copy(sessions)["copied"] is True
    assert [(i["kind"], i["id"]) for i in owed.owed("s", "magnus", lane_dir)] == [("frame", "plan")]


def test_a_recopy_of_the_same_frame_after_he_saw_it_is_not_changed_but_an_edit_is(sessions):
    lane_dir = sessions / "s.canvas" / "magnus"
    _copy(sessions)
    owed.record("s", "shown", lane="magnus", frame="plan", sha=owed.frame_sha(lane_dir, "plan"))
    later = time.time() + 5
    os.utime(lane_dir / "plan.md", (later, later))   # the mtime a re-copy gives
    _copy(sessions)
    os.utime(lane_dir / "plan.md", (later, later))
    assert owed.owed("s", "magnus", lane_dir) == []
    _copy(sessions, "# plan, edited")
    os.utime(lane_dir / "plan.md", (later + 5, later + 5))
    assert [(i["kind"], i["id"]) for i in owed.owed("s", "magnus", lane_dir)] == [("changed", "plan")]


def test_a_brief_recorded_before_the_first_count_still_counts(sessions):
    owed.record_brief("s", "magnus", "atlas")
    (sessions / "s.canvas" / "magnus").mkdir(parents=True)
    assert [i["id"] for i in owed.owed("s", "magnus", sessions / "s.canvas" / "magnus")] == ["b1"]


def _status(monkeypatch, lane, liaisons):
    def fake(_session, path, *_a, **_k):
        return {"running": True, "liaisons": liaisons} if path == "/status" else {}
    monkeypatch.setattr(cli, "_request", fake)
    monkeypatch.setattr(cli, "read_runtime", lambda _s: None)
    return cli.cmd_status(argparse.Namespace(session="s", lane=lane, debug=False, phone=False, canvas=False))


def test_status_on_a_lead_lists_what_it_owes(sessions, monkeypatch):
    owed.record("s", "baseline", lane="magnus", frames={})
    owed.record("s", "question", turn=7, lane="magnus")
    out = _status(monkeypatch, "magnus", {"magnus": ["atlas"]})
    assert [(i["kind"], i["id"], i["state"]) for i in out["owed"]] == [("question", "t7", "open")]
    assert "age" in out["owed"][0]


def test_status_on_a_worker_or_a_clean_lead_carries_no_owed(sessions, monkeypatch):
    owed.record("s", "question", turn=7, lane="atlas")
    assert "owed" not in _status(monkeypatch, "atlas", {"magnus": ["atlas"]})
    assert "owed" not in _status(monkeypatch, "magnus", {"magnus": ["atlas"]})
