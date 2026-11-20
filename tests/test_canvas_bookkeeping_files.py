"""An agent's bookkeeping files in its lane folder never become frames on his page.

JJ, 2026-11-20 12:35:37 (via magnus): "Why is there this long frame?" It was magnus's `_history.md`, the archive of
old resume points herdr-grid keeps in the lane folder, rendered as a card on his canvas. The rule (vela 12:38, C):
of the `_` files, only `_status.*` renders (the lane's resume board, which he sees on a lane he visits) and
`_sequence` stays the lane's arrow order; every other `_` file (`_history`, `_rooms`, `_claims`, `_audit-*` ...) is
bookkeeping and never becomes a card. It is still SERVED: regulus's overlay frames load `_ov-still.jpg` from the
lane folder, so a frame that references a `_` image keeps showing it.

Covers the three ways a file becomes a card (the boot load, the watcher, a `point` at a file the watcher has not
seen yet) and the file route. No browser, no live server.
"""
from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request

import pytest

from command_bridge import cli, config
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas.server import canvas_root
from command_bridge.canvas.watcher import SETTLE, Watcher

LANE = "_books"
SHOWN = ["note.md", "_status.md", "_sequence.txt"]
BOOKKEEPING = ["_history.md", "_claims.md", "_audit-magnus.webp", "_ov-still.jpg"]
JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")


def _fill(d):
    d.mkdir(parents=True, exist_ok=True)
    for name in SHOWN + BOOKKEEPING:
        if name.endswith((".webp", ".jpg")):
            (d / name).write_bytes(JPEG)
        else:
            (d / name).write_text("# " + name + "\n" + "a resume point\n" * 40, encoding="utf-8")


@pytest.mark.parametrize("name", SHOWN)
def test_a_note_status_and_sequence_are_frames(tmp_path, name):
    assert fs.bookkeeping(name) is False
    (tmp_path / name).write_text("x", encoding="utf-8")
    assert fs.is_frame(tmp_path / name)


@pytest.mark.parametrize("name", BOOKKEEPING + ["_status-old.md", "_statusx.md", "_rooms.json"])
def test_every_other_underscore_file_is_bookkeeping(tmp_path, name):
    assert fs.bookkeeping(name) is True
    (tmp_path / name).write_bytes(JPEG)
    assert not fs.is_frame(tmp_path / name)


def test_status_in_any_kind_renders():
    assert not fs.bookkeeping("_status.mmd") and not fs.bookkeeping("_STATUS.md")


def test_loaded_at_boot_only_the_shown_files_are_frames(tmp_path):
    store = fs.FolderStore(tmp_path)
    _fill(store.lane_dir(LANE))
    lanes, _, _ = store.load()
    assert sorted(lanes[LANE]) == ["_sequence", "_status", "note"], sorted(lanes[LANE])


def test_the_watcher_never_ingests_a_bookkeeping_file(tmp_path):
    store = fs.FolderStore(tmp_path)
    store.lane_dir(LANE).mkdir(parents=True)
    got: list = []
    w = Watcher(store, on_upsert=lambda lane, f: got.append(f["id"]), on_delete=lambda *_a: None)
    w.scan(now=0.0)                                   # seeds on an empty folder
    _fill(store.lane_dir(LANE))
    w.scan(now=1.0)
    w.scan(now=1.0 + SETTLE + 1)
    assert sorted(got) == ["_sequence", "_status", "note"], got


def test_the_doctor_reports_no_bookkeeping_file(tmp_path):
    """Neither an orphan frame (which `--fix` would add to the index) nor an unknown file."""
    store = fs.FolderStore(tmp_path)
    d = store.lane_dir(LANE)
    _fill(d)
    (d / "_rooms.json").write_text("{}", encoding="utf-8")
    lane = fs.doctor(tmp_path, LANE)["lanes"].get(LANE, {})
    flagged = [n for k in ("orphan", "unknown") for n in lane.get(k, [])]
    assert not [n for n in flagged if fs.bookkeeping(n)], lane


def test_an_index_that_already_names_a_bookkeeping_file_drops_it(tmp_path):
    """mizar 12:45, on his real data: magnus's index.json already lists `_ov-still.jpg` (indexed while `_` images
    were frames). The store drops the entry, so the doctor does not call it dangling and the next write leaves it out."""
    store = fs.FolderStore(tmp_path)
    d = store.lane_dir(LANE)
    _fill(d)
    (d / fs.INDEX).write_text(json.dumps({"frames": [{"file": "note.md", "id": "note", "x": 10, "y": 20},
                                                     {"file": "_ov-still.jpg", "id": "_ov-still", "x": 0, "y": 0}]}),
                              encoding="utf-8")
    assert [e["file"] for e in store.read_index(LANE) or []] == ["note.md"]
    lane = fs.doctor(tmp_path, LANE)["lanes"].get(LANE, {})
    assert "_ov-still.jpg" not in lane.get("dangling", []), lane
    lanes, _, _ = store.load()
    assert lanes[LANE]["note"]["at"] == [10, 20]        # the real frame keeps its spot


def test_canvas_sequence_reports_a_bookkeeping_id_as_not_on_the_lane(capsys):
    """A sequence step to `_history` would walk to nothing: it is reported missing, as an id not on the lane is."""
    d = canvas_root(config.DEFAULT_SESSION) / "seqbooks"
    d.mkdir(parents=True, exist_ok=True)
    for name in ("talk-plan.md", "_history.md", "_status.md"):
        (d / name).write_text("x", encoding="utf-8")
    cli.main(["canvas", "sequence", "_status", "talk-plan", "_history", "--lane", "seqbooks"])
    out = json.loads(capsys.readouterr().out)
    assert out["missing"] == ["_history"], out


def test_a_point_at_a_bookkeeping_file_does_not_render_it(monkeypatch, tmp_path):
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(tmp_path))
    _fill(canvas.state().store.lane_dir(LANE))
    try:
        assert canvas._frame_file(canvas.state(), LANE, "_history") is None
        assert canvas._frame_file(canvas.state(), LANE, "_status") is not None
    finally:
        canvas.state().lanes.pop(LANE, None)


# ---- still served: a frame that shows a `_` image keeps showing it (vela 12:38, regulus's overlays) ------------------

@pytest.fixture(scope="module")
def base_url():
    from aiohttp import web
    loop = asyncio.new_event_loop()
    started = threading.Event()
    box = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        box["port"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{box['port']}"
    from tests.aio_loop import stop_loop
    stop_loop(loop)


def test_an_underscore_image_is_still_served_to_the_frame_that_shows_it(base_url, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(tmp_path))
    d = canvas.state().store.lane_dir(LANE)
    _fill(d)
    (d / "overlay-1.html").write_text('<img src="_ov-still.jpg">', encoding="utf-8")
    try:
        with urllib.request.urlopen(f"{base_url}/canvas/file/{LANE}/_ov-still.jpg", timeout=10) as r:
            assert r.status == 200 and r.read() == JPEG
        lanes, _, _ = canvas.state().store.load()
        assert "overlay-1" in lanes[LANE] and "_ov-still" not in lanes[LANE], sorted(lanes[LANE])
        with pytest.raises(urllib.error.HTTPError):    # a frame SOURCE is never served, bookkeeping or not
            urllib.request.urlopen(f"{base_url}/canvas/file/{LANE}/_history.md", timeout=10)
    finally:
        canvas.state().lanes.pop(LANE, None)
