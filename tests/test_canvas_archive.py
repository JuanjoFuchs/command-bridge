"""The canvas archive: frames past the age rule move out of the lane folders, kept, and come back when shown.

JJ, 2026-10-09: *"I think we need to include some sort of routine that cleans the canvas and archives stuff."*
2026-11-06 10:41: *"We should have frames expiring automatically."* The render filter (6a8d8e9) hides a frame
after a day; `canvas archive` moves such frames into `<session>.canvas-archive/<lane>/<date>/`, never
deleting, and a `say --show` or `point` at an archived frame brings it back (vela, 2026-11-12, option A).

Everything runs on a temp store (never the live sessions folder). The round trip through a running canvas
uses the real watcher driven by hand and the real canvas handlers, as tests/test_frame_expiry.py does.
"""
from __future__ import annotations

import json
import os
import time
import types
from pathlib import Path

import pytest

from command_bridge import cli
from command_bridge.canvas import folder as fs

HOUR = 3600.0
DAY = 24 * HOUR


@pytest.fixture(autouse=True)
def _day(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H", "24")


@pytest.fixture()
def root(tmp_path) -> Path:
    r = tmp_path / "main.canvas"
    (r / "magnus").mkdir(parents=True)
    return r


def put(root: Path, name: str, age_s: float = 0.0, text: str | None = None, lane: str = "magnus") -> Path:
    p = root / lane / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text if text is not None else "# %s" % name, encoding="utf-8")
    if age_s:
        then = time.time() - age_s
        os.utime(p, (then, then))
    return p


def names(d: Path) -> set[str]:
    return {p.name for p in d.iterdir()} if d.is_dir() else set()


def archived(root: Path, lane: str = "magnus") -> set[str]:
    a = fs.archive_root(root) / lane
    return {p.name for p in a.rglob("*") if p.is_file() and p.name != fs.ARCHIVE_LOG} if a.is_dir() else set()


# ---- what moves, and what never does --------------------------------------------------------------

def test_only_frames_past_the_age_rule_move_and_none_is_deleted(root):
    old = put(root, "old.md", age_s=DAY + 60)
    old_bytes = old.read_bytes()
    put(root, "new.md", age_s=60)
    out = fs.archive(root)
    assert out["moved"] == 1 and names(root / "magnus") == {"new.md"}
    day = time.strftime("%Y-%m-%d")
    dest = fs.archive_root(root) / "magnus" / day / "old.md"
    assert dest.read_bytes() == old_bytes, "moved whole, not rewritten"
    assert out["lanes"]["magnus"]["moved"] == [{"file": "old.md", "archived_to": str(dest)}]


def test_an_underscore_frame_never_moves(root):
    put(root, "_status.md", age_s=30 * DAY)
    assert fs.archive(root)["moved"] == 0 and names(root / "magnus") == {"_status.md"}


def test_a_frame_shown_inside_the_window_stays(root):
    put(root, "plan.mmd", age_s=3 * DAY)
    (root / "magnus" / fs.INDEX).write_text(json.dumps(
        {"version": 1, "frames": [{"id": "plan", "file": "plan.mmd", "shown": time.time() - HOUR}]}), encoding="utf-8")
    assert fs.archive(root)["moved"] == 0 and "plan.mmd" in names(root / "magnus")


def test_the_index_and_unknown_files_are_left_alone(root):
    put(root, "old.md", age_s=2 * DAY)
    (root / "magnus" / fs.INDEX).write_text('{"version": 1, "frames": []}', encoding="utf-8")
    put(root, "notes.xyz", age_s=5 * DAY)
    fs.archive(root)
    assert names(root / "magnus") == {fs.INDEX, "notes.xyz"}


def test_an_old_picture_a_fresh_frame_shows_stays(root):
    put(root, "chart.png", age_s=3 * DAY, text="png")
    put(root, "story.md", age_s=60, text="# Story\n![chart](chart.png)\n")
    out = fs.archive(root)
    assert out["moved"] == 0 and out["lanes"]["magnus"]["kept_by_reference"] == ["chart.png"]
    assert "chart.png" in names(root / "magnus")


def test_a_video_goes_with_the_old_frame_that_plays_it_and_stays_for_a_fresh_one(root):
    put(root, "reel.html", age_s=3 * DAY, text='<video src="reel.mp4"></video><video src="both.mp4"></video>')
    put(root, "reel.mp4", age_s=3 * DAY, text="mp4")
    put(root, "both.mp4", age_s=3 * DAY, text="mp4")
    put(root, "live.html", age_s=60, text='<video src="both.mp4"></video>')
    out = fs.archive(root)
    assert names(root / "magnus") == {"live.html", "both.mp4"}
    assert archived(root) == {"reel.html", "reel.mp4"}
    assert out["lanes"]["magnus"]["moved"][0]["with"] == ["reel.mp4"]


def test_a_name_already_in_the_archive_gets_a_suffix_never_an_overwrite(root):
    put(root, "plan.md", age_s=2 * DAY, text="first")
    fs.archive(root)
    put(root, "plan.md", age_s=2 * DAY, text="second")
    fs.archive(root)
    day = fs.archive_root(root) / "magnus" / time.strftime("%Y-%m-%d")
    assert (day / "plan.md").read_text(encoding="utf-8") == "first"
    assert (day / "plan-1.md").read_text(encoding="utf-8") == "second"


def test_a_dry_run_moves_nothing_and_says_what_would(root):
    put(root, "old.md", age_s=2 * DAY)
    out = fs.archive(root, dry_run=True)
    assert out["dry_run"] is True and out["moved"] == 1 and names(root / "magnus") == {"old.md"}
    assert not fs.archive_root(root).exists()


def test_a_second_run_finds_nothing(root):
    put(root, "old.md", age_s=2 * DAY)
    assert fs.archive(root)["moved"] == 1
    assert fs.archive(root)["moved"] == 0


def test_older_than_can_raise_the_line_but_never_lower_it(root):
    put(root, "two_days.md", age_s=2 * DAY)
    put(root, "two_hours.md", age_s=2 * HOUR)
    assert fs.archive(root, max_age_s=HOUR)["moved"] == 1, "below the render filter: still a day"
    assert names(root / "magnus") == {"two_hours.md"}
    put(root, "three_days.md", age_s=3 * DAY)
    put(root, "thirty_h.md", age_s=30 * HOUR)
    assert fs.archive(root, max_age_s=2 * DAY)["moved"] == 1
    assert names(root / "magnus") == {"two_hours.md", "thirty_h.md"}


def test_one_lane_only_when_named(root):
    put(root, "old.md", age_s=2 * DAY)
    put(root, "old.md", age_s=2 * DAY, lane="atlas")
    fs.archive(root, lane="atlas")
    assert names(root / "magnus") == {"old.md"} and names(root / "atlas") == set()


# ---- restore ---------------------------------------------------------------------------------------

def test_restore_brings_the_frame_and_its_video_back_fresh(root):
    put(root, "reel.html", age_s=3 * DAY, text='<video src="reel.mp4"></video>')
    put(root, "reel.mp4", age_s=3 * DAY, text="mp4")
    fs.archive(root)
    out = fs.restore(root, "magnus", "reel")
    assert out["restored"] is True and out["with"] == ["reel.mp4"]
    assert names(root / "magnus") == {"reel.html", "reel.mp4"}
    assert time.time() - (root / "magnus" / "reel.html").stat().st_mtime < 60, "fresh, so it renders again"
    assert archived(root) == set()
    log = (fs.archive_root(root) / "magnus" / fs.ARCHIVE_LOG).read_text(encoding="utf-8").splitlines()
    assert json.loads(log[-1])["restored"] == "reel.html"


def test_restore_takes_the_newest_archived_copy(root):
    put(root, "plan.md", age_s=2 * DAY, text="first")
    fs.archive(root)
    put(root, "plan.md", age_s=2 * DAY, text="second")
    fs.archive(root)
    fs.restore(root, "magnus", "plan")
    assert (root / "magnus" / "plan.md").read_text(encoding="utf-8") == "second"


def test_restore_does_nothing_when_the_frame_is_there_or_never_went(root):
    put(root, "plan.md", age_s=60)
    assert fs.restore(root, "magnus", "plan") == {"restored": False, "reason": "present", "id": "plan",
                                                  "lane": "magnus"}
    assert fs.restore(root, "magnus", "ghost")["reason"] == "not_archived"


# ---- mizar's four, 2026-11-12, and overlapping runs -------------------------------------------------

def show(root: Path, name: str, at: float, lane: str = "magnus") -> None:
    idx = root / lane / fs.INDEX
    raw = json.loads(idx.read_text(encoding="utf-8")) if idx.exists() else {"frames": []}
    raw["frames"] = [e for e in raw["frames"] if e.get("file") != name] + [{"file": name, "shown": at}]
    idx.write_text(json.dumps(raw), encoding="utf-8")


def test_a_frame_shown_during_the_run_stays(root, monkeypatch):
    """He looks at f2 while f1 is being moved: the move re-reads the index, so f2 stays."""
    put(root, "f1.md", age_s=3 * DAY)
    put(root, "f2.md", age_s=3 * DAY)
    real, first = fs.os.replace, {"done": False}

    def replace_and_show(a, b):
        if not first["done"]:
            first["done"] = True
            show(root, "f2.md", time.time())
        return real(a, b)
    monkeypatch.setattr(fs.os, "replace", replace_and_show)
    out = fs.archive(root)
    assert [m["file"] for m in out["lanes"]["magnus"]["moved"]] == ["f1.md"]
    assert "f2.md" in names(root / "magnus")


@pytest.mark.parametrize("first", ["a", "b"])
def test_a_video_two_old_frames_share_comes_back_with_either(root, first):
    put(root, "clip.mp4", age_s=3 * DAY, text="VIDEO")
    put(root, "a.html", age_s=3 * DAY, text='<video src="clip.mp4"></video>')
    put(root, "b.html", age_s=3 * DAY, text='<video src="clip.mp4"></video>')
    fs.archive(root)
    assert names(root / "magnus") == set() and "clip.mp4" in archived(root)
    out = fs.restore(root, "magnus", first)
    assert out["restored"] is True and out.get("with") == ["clip.mp4"], out
    assert (root / "magnus" / "clip.mp4").read_text(encoding="utf-8") == "VIDEO"
    other = "b" if first == "a" else "a"
    out = fs.restore(root, "magnus", other)
    assert out["restored"] is True and "missing" not in out, "the shared video is already back in the folder"


def test_a_shared_video_stays_when_the_other_frame_using_it_is_shown_mid_run(root, monkeypatch):
    """Two old frames share clip.mp4; he looks at b while a moves. b stays, so clip.mp4 must stay with it:
    a shared sidecar goes only once every frame naming it has gone."""
    put(root, "clip.mp4", age_s=3 * DAY, text="VIDEO")
    put(root, "a.html", age_s=3 * DAY, text='<video src="clip.mp4"></video>')
    put(root, "b.html", age_s=3 * DAY, text='<video src="clip.mp4"></video>')
    real, first = fs.os.replace, {"done": False}

    def replace_and_show(a, b):
        if not first["done"]:
            first["done"] = True
            show(root, "b.html", time.time())
        return real(a, b)
    monkeypatch.setattr(fs.os, "replace", replace_and_show)
    fs.archive(root)
    assert names(root / "magnus") == {"b.html", "clip.mp4", fs.INDEX}


def test_a_frame_whose_own_move_fails_stays_with_no_record_and_the_run_goes_on(root, monkeypatch):
    put(root, "a.md", age_s=3 * DAY)
    put(root, "b.md", age_s=3 * DAY)
    real, calls = fs.os.replace, {"n": 0}

    def fail_first(a, b):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("locked (planted)")
        return real(a, b)
    monkeypatch.setattr(fs.os, "replace", fail_first)
    out = fs.archive(root)
    assert out["lanes"]["magnus"]["skipped"] == ["a.md"] and [m["file"] for m in out["lanes"]["magnus"]["moved"]] == ["b.md"]
    assert names(root / "magnus") == {"a.md"}
    assert fs.archived_copy(root, "magnus", "a") is None, "no record points at a file that never moved"


def test_a_failed_sidecar_move_leaves_the_frame_findable_and_restorable(root, monkeypatch):
    put(root, "pic.webm", age_s=3 * DAY, text="V")
    put(root, "c.html", age_s=3 * DAY, text='<video src="pic.webm"></video>')
    real, calls = fs.os.replace, {"n": 0}

    def replace_then_fail(a, b):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full (planted)")
        return real(a, b)
    monkeypatch.setattr(fs.os, "replace", replace_then_fail)
    fs.archive(root)
    monkeypatch.setattr(fs.os, "replace", real)
    assert fs.archived_copy(root, "magnus", "c") is not None, "a moved frame always has its record"
    assert "pic.webm" in names(root / "magnus"), "the video that failed to move is still in the lane"
    out = fs.restore(root, "magnus", "c")
    assert out["restored"] is True and names(root / "magnus") == {"c.html", "pic.webm"}


def test_restore_refuses_when_a_different_file_now_has_the_videos_name(root):
    put(root, "v.mp4", age_s=3 * DAY, text="OLD-VIDEO")
    put(root, "e.html", age_s=3 * DAY, text='<video src="v.mp4"></video>')
    fs.archive(root)
    put(root, "v.mp4", text="NEW-VIDEO")
    out = fs.restore(root, "magnus", "e")
    assert out["restored"] is False and out["reason"] == "name_taken", out
    assert names(root / "magnus") == {"v.mp4"} and (root / "magnus" / "v.mp4").read_text(encoding="utf-8") == "NEW-VIDEO"
    assert {"e.html", "v.mp4"} <= archived(root), "nothing moved"


def test_restore_counts_an_identical_file_under_the_videos_name_as_present(root):
    put(root, "v.mp4", age_s=3 * DAY, text="SAME")
    put(root, "e.html", age_s=3 * DAY, text='<video src="v.mp4"></video>')
    fs.archive(root)
    put(root, "v.mp4", text="SAME")
    out = fs.restore(root, "magnus", "e")
    assert out["restored"] is True and "with" not in out


def test_a_second_run_while_one_holds_the_lock_moves_nothing_and_says_so(root):
    put(root, "old.md", age_s=2 * DAY)
    arch = fs.archive_root(root)
    arch.mkdir(parents=True)
    (arch / fs.ARCHIVE_LOCK).write_text("123", encoding="utf-8")
    out = fs.archive(root)
    assert out["ok"] is True and out.get("running") is True and out["moved"] == 0
    assert names(root / "magnus") == {"old.md"}


def test_a_dead_runs_lock_is_taken_over(root):
    put(root, "old.md", age_s=2 * DAY)
    arch = fs.archive_root(root)
    arch.mkdir(parents=True)
    lock = arch / fs.ARCHIVE_LOCK
    lock.write_text("123", encoding="utf-8")
    then = time.time() - fs.ARCHIVE_LOCK_STALE_S - 60
    os.utime(lock, (then, then))
    assert fs.archive(root)["moved"] == 1 and not lock.exists()


def test_four_runs_at_once_raise_nothing_and_log_each_frame_once(root):
    import threading
    for i in range(30):
        put(root, f"g{i}.md", age_s=3 * DAY)
        put(root, f"m{i}.mp4", age_s=3 * DAY, text="M")
        put(root, f"h{i}.html", age_s=3 * DAY, text=f'<video src="m{i}.mp4"></video>')
    errors: list[str] = []

    def go():
        try:
            fs.archive(root)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))
    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    fs.archive(root)                                      # whatever a refused run left, the next one takes
    assert errors == []
    assert names(root / "magnus") == set()
    log = [json.loads(line) for line in
           (fs.archive_root(root) / "magnus" / fs.ARCHIVE_LOG).read_text(encoding="utf-8").splitlines()]
    ids = [r["id"] for r in log if "id" in r and "archived_to" in r]
    assert len(ids) == len(set(ids)) == 60
    assert all(fs.archived_copy(root, "magnus", i) for i in ids)


# ---- the CLI: describe, and no task installed (serve runs it at every start: test_canvas_archive_at_start) --

def test_the_cli_archives_and_never_installs_a_task(root, monkeypatch, capsys):
    import command_bridge.canvas.server as canvas_server
    monkeypatch.setattr(canvas_server, "canvas_root", lambda session: root)
    import subprocess
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: ran.append(a))
    put(root, "old.md", age_s=2 * DAY)
    code = cli.main(["canvas", "archive"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["moved"] == 1 and "schedule" not in out
    assert ran == [], "an agent never installs the scheduled task: it is his call"


def test_describe_documents_archive_and_restore():
    d = cli.DESCRIBE["commands"]["canvas"]
    assert "archive" in d["args"]["action"] and "restore" in d["args"]["action"]
    assert {"--older-than", "--dry-run"} <= set(d["args"])
    assert "COMES BACK" in d["notes"] and "AT EVERY START" in d["notes"] and "canvas_archived" in d["notes"]


def test_a_point_at_an_archived_frame_brings_it_back_and_a_css_selector_moves_nothing(root, monkeypatch):
    import command_bridge.canvas.server as canvas_server
    monkeypatch.setattr(canvas_server, "canvas_root", lambda session: root)
    monkeypatch.setattr(cli, "_request", lambda session, path, payload=None: {"ok": True})
    put(root, "plan.md", age_s=2 * DAY)
    fs.archive(root)
    out = cli.cmd_point(types.SimpleNamespace(session="main", selector="#plan .node", look=True, lane="magnus"))
    assert "restored_from" not in out and names(root / "magnus") == set()
    out = cli.cmd_point(types.SimpleNamespace(session="main", selector="plan", look=True, lane="magnus"))
    assert out["restored_from"].endswith("plan.md") and names(root / "magnus") == {"plan.md"}


# ---- a show brings it back, through a running canvas -----------------------------------------------

def test_an_archived_frame_named_by_say_show_comes_back_and_renders(tmp_path, monkeypatch):
    """vela, 2026-11-12: with the canvas running, `say --show <id>` on an archived frame restores it, the
    watcher takes it in, and it is sent to his page again (not hidden)."""
    from command_bridge.canvas import server as canvas
    from tests import test_frame_expiry as fx

    board_root = tmp_path / "expiry.canvas"
    store = fs.FolderStore(board_root)
    monkeypatch.setattr(canvas, "_store", store)
    monkeypatch.setattr(canvas, "_live", fx.LANE)
    st = canvas.state()
    for n in ("lanes", "geometry"):
        monkeypatch.setattr(st, n, {})
    fx._forget()
    import queue
    q: queue.Queue = queue.Queue()
    st.subscribers.append(q)
    try:
        board = fx.Board(board_root, store, q)
        board.put("plan.md", age_s=DAY + 60)
        board.put("keep.md", age_s=60)
        board.scan()
        assert "plan" not in board.sent()
        assert fs.archive(board_root, lane=fx.LANE)["moved"] == 1
        board.scan()                                     # the watcher sees the file go
        assert sorted(board.sent()) == ["keep"]

        monkeypatch.setattr(canvas, "canvas_root", lambda session: board_root)

        def request(session, path, payload=None):       # the running canvas, through its real handlers
            if path.startswith("/canvas/status"):
                board.scan()
                return fx.status(fx.LANE)
            if path == "/canvas/look":
                return canvas.apply("/look", payload or {})[1]   # (status, body): the route sends the body
            raise AssertionError(path)
        monkeypatch.setattr(cli, "_request", request)

        out = cli._show_frame(types.SimpleNamespace(show="plan", lane=fx.LANE, session="main"))
        assert out.get("ok") is True and out["restored_from"].endswith("plan.md"), out
        board.scan()
        assert "plan" in board.sent(), "restored and rendered, not hidden"
    finally:
        st.subscribers.remove(q)
        fx._forget()
