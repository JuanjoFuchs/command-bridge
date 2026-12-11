"""Editing a frame never moves the camera; only an explicit `point <id> --look` does.

JJ: "for command bridge, I think we need to remove the feature or turn off the feature
that makes the camera move whenever there are edits on a frame. I think the way to move the camera is
through pointing [with point --look]."

Spec 022 had made every frame create/edit fly the camera to it (live lane) or hold that move and replay
it on switch-back (off lane). Spec 037 already turned that off in liaison mode; this turns it off
everywhere. The same rule covers the other things that used to re-frame his view behind his back: a
`relayout` (it fitted the whole board) and a pushed `reload` (the reloaded page forgot the camera and
landed on the latest edit).

The seam is the real canvas page in a real browser, fed by the real watcher (frame FILES written into a
lane folder, ingested by `Watcher.scan`) over the real SSE route on an isolated port. What is asserted is
the stage's on-screen transform — what he sees — before and after. A control test proves the same
measurement does see an explicit `point --look`.

Frames are fixed-size HTML boxes, so nothing loads from a CDN. Needs Chromium (Playwright); skipped
without it.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
from pathlib import Path

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas.watcher import SETTLE, Watcher
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

LANE, OTHER = "_still", "_still_other"
# Far enough apart once packed that a move to one is never already the view of the other.
FRAMES = {"a": (600, 400), "b": (900, 500), "c": (500, 700)}


def box(w: int, h: int, colour: str = "#cde") -> str:
    return f'<div style="width:{w}px;height:{h}px;background:{colour}"></div>'


@pytest.fixture(scope="module")
def page_url():
    from aiohttp import web
    loop = asyncio.new_event_loop()
    started = threading.Event()
    port = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)   # never :8765 — his live server
        await site.start()
        port["n"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{port['n']}/canvas"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


class Board:
    """A lane folder on disk, the watcher that ingests it, and his page."""

    def __init__(self, root: Path, page):
        self.root, self.page, self.t = root, page, 1.0
        self.watcher = Watcher(canvas.state().store, canvas._on_file_upsert, canvas._on_file_delete,
                               canvas._on_lane_shrunk)
        self.watcher.scan(0.0)   # seed: an empty folder

    def write(self, lane: str, fid: str, html: str) -> None:
        """Save a frame file the way an agent's Write does, and let the watcher ingest it."""
        p = self.root / lane / f"{fid}.html"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(html, encoding="utf-8")
        self.watcher.scan(self.t)
        self.t += SETTLE + 0.01
        self.watcher.scan(self.t)
        self.t += 1.0
        self.page.wait_for_timeout(1600)   # past every settle timer and a 600ms flight

    def transform(self) -> str:
        return self.page.evaluate("() => getComputedStyle(document.getElementById('stage')).transform")

    def look(self, fid: str) -> None:
        code, body = canvas.apply("/point", {"selector": fid, "look": True, "lane": canvas.live_lane()})
        assert code == 200, body
        self.page.wait_for_timeout(1600)

    def pan(self, dx: int) -> None:
        """His own drag on empty canvas — the view he chose, which nothing else may undo.

        The press lands on bare canvas, found on the page rather than assumed: the old fixed corner
        (left+20, bottom-20) was on the toolbar, which keeps its own taps, so the drag never panned and
        a look's hold (028739b) was never ended by his hand. A drag that does not move the camera fails
        here, so a dead pan can never pass for one."""
        spot = self.page.evaluate("""() => {
          const v = document.getElementById('view').getBoundingClientRect();
          for (const fy of [0.95, 0.05, 0.5]) for (const fx of [0.5, 0.95, 0.05, 0.25, 0.75]) {
            const x = v.left + v.width * fx, y = v.top + v.height * fy;
            const el = document.elementFromPoint(x, y);
            if (el && (el.id === 'view' || el.id === 'stage')) return [x, y];
          }
          return null;
        }""")
        assert spot, "no bare canvas to drag on"
        x, y = spot
        before = self.transform()
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        for i in range(1, 11):
            self.page.mouse.move(x + dx * i / 10, y)
        self.page.mouse.up()
        self.page.wait_for_timeout(600)
        assert self.transform() != before, f"the drag at {spot} did not move the camera"


def forget_lanes() -> None:
    st = canvas.state()
    for lane in (LANE, OTHER):
        for d in (st.lanes, st.look_held, st.point, st.geometry, st.viewport):
            d.pop(lane, None)


@contextlib.contextmanager
def open_board(page_url, tmp_path, monkeypatch):
    """The board, plain, so test_point_waits_for_new_frame builds the same fixture in its own scope."""
    root = tmp_path / "still.canvas"
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(root))
    forget_lanes()
    canvas.set_live(LANE)
    with pw.sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        b = Board(root, page)
        for fid, (w, h) in FRAMES.items():
            b.write(LANE, fid, box(w, h))
        page.goto(page_url)
        page.wait_for_function(
            "(ids) => ids.every(id => { const c = document.querySelector(`[data-frame=\"${id}\"]`);"
            " return c && c.offsetWidth > 0; })", arg=list(FRAMES), timeout=20000)
        page.wait_for_timeout(3000)   # past the page's boot landing window
        b.look("a")
        b.pan(150)
        try:
            yield b
        finally:
            browser.close()
            canvas.set_live("main")
            forget_lanes()


@pytest.fixture
def board(page_url, tmp_path, monkeypatch):
    with open_board(page_url, tmp_path, monkeypatch) as b:
        yield b


def test_point_look_still_moves_the_camera(board):
    """The control: the measurement below can see a camera move, so a still transform means still."""
    before = board.transform()
    board.look("c")
    assert board.transform() != before


def test_editing_another_frame_on_the_live_lane_leaves_the_camera_where_he_put_it(board):
    before = board.transform()
    board.write(LANE, "b", box(900, 520, "#fdc"))
    assert board.transform() == before


def test_a_new_frame_on_the_live_lane_leaves_the_camera_where_he_put_it(board):
    before = board.transform()
    board.write(LANE, "d", box(400, 300))
    assert board.transform() == before


def test_editing_the_only_frame_on_a_lane_leaves_the_camera_where_he_put_it(board):
    canvas.set_live(OTHER)
    board.write(OTHER, "solo", box(700, 450))
    board.look("solo")
    board.pan(150)
    before = board.transform()
    board.write(OTHER, "solo", box(700, 460, "#fdc"))
    assert board.transform() == before


def test_an_off_lane_edit_is_not_replayed_when_he_switches_back(board):
    parked = board.transform()
    canvas.set_live(OTHER)
    board.page.wait_for_timeout(600)
    board.write(LANE, "b", box(900, 520, "#fdc"))
    canvas.set_live(LANE)
    board.page.wait_for_timeout(1600)
    assert board.transform() == parked


def test_relayout_leaves_the_camera_where_he_put_it(board):
    before = board.transform()
    code, body = canvas.apply("/relayout", {"lane": LANE})
    assert code == 200, body
    board.page.wait_for_timeout(1600)
    assert board.transform() == before


def test_a_pushed_reload_keeps_the_camera_where_he_put_it(board):
    before = board.transform()
    with board.page.expect_navigation():
        canvas.publish("reload", {"target": "canvas"})
    board.page.wait_for_function(
        "(ids) => ids.every(id => { const c = document.querySelector(`[data-frame=\"${id}\"]`);"
        " return c && c.offsetWidth > 0; })", arg=list(FRAMES), timeout=20000)
    board.page.wait_for_timeout(3000)   # past the boot landing window
    assert board.transform() == before
