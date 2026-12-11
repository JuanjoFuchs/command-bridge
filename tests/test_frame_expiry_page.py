"""The page half of frame expiry: what he actually sees, in a real browser.

JJ: *"we should filter out frames that are older than twenty-four hours and not render
them."* The real canvas page over the real SSE route on an ephemeral port (never :8765), with real frame
files in a temp folder. Counts the page's own cards and reads the camera off the stage transform, and
needs no CDN (fixed-size html frames). Needs Chromium (Playwright); skipped without it.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

LANE, OTHER = "_pxa", "_pxb"
DAY = 86400.0


def box(colour: str = "#cde") -> str:
    return f'<div style="width:500px;height:300px;background:{colour}"></div>'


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
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port["n"] = site._server.sockets[0].getsockname()[1]     # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{port['n']}/canvas"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


def forget() -> None:
    st = canvas.state()
    for lane in (LANE, OTHER):
        for d in (st.lanes, st.look_held, st.point, st.shown, st.geometry, st.viewport):
            d.pop(lane, None)


class Board:
    def __init__(self, root: Path, page, url: str) -> None:
        self.root, self.page, self.url = root, page, url

    def put(self, name: str, age_s: float = 0.0, lane: str = LANE) -> None:
        p = self.root / lane / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(box(), encoding="utf-8")
        if age_s:
            then = time.time() - age_s
            os.utime(p, (then, then))

    def boot(self) -> None:
        forget()
        lanes, _, _ = canvas.state().store.load()
        canvas.state().lanes.update(lanes)
        self.page.goto(self.url)
        # Wait for the page's first sync, not a fixed time: since the libraries load from the repo before the
        # stream opens (canvas-empty, 8381d21), the first cards can take longer than 1.5 s on a loaded machine,
        # and these tests then failed three at a time, a different three each run. A drawn card or the settled
        # empty state ("Nothing drawn yet", or "N older frames are hidden") both mean the sync has landed;
        # "Connecting…" and "Loading N frames…" are the same element before it has.
        until(self.page, lambda: bool(self.cards()) or self._settled_empty(), ms=15000)
        # AND FOR THE CAMERA TO STOP (procyon): the first cards slide in, and a click aimed during that slide
        # lands where the link WAS. Traced 2 of 5 runs of the link-to-hidden test: the click hit `main#view`, the page
        # sent no reveal, and the hidden frame never came, on main and branches alike. The page says how long its
        # camera has left to move (`cbLookLeft`), which now counts the CSS slides of `apply(true)` as well as flights.
        until(self.page, lambda: self.page.evaluate("() => window.cbLookLeft() === 0"), ms=5000)

    def steady(self, selector: str, hold_ms: int = 600, ms: int = 8000) -> bool:
        """`selector`'s box unchanged for `hold_ms`, checked every animation frame. The camera stopping is not enough: a
        card is re-packed once its measured size settles (RE-PACK WHEN A FRAME'S MEASURED SIZE SETTLES, page.py, behind
        a debounce timer), so it can move after the camera is still; with `cbLookLeft` 0 the link test still clicked
        the canvas 5 of 10. A hold, not a frame count: a few still frames can sit inside the debounce."""
        return bool(self.page.evaluate("""([sel, hold, ms]) => new Promise(done => {
          const end = performance.now() + ms; let last = null, since = performance.now();
          const tick = () => {
            const e = document.querySelector(sel), r = e && e.getBoundingClientRect();
            const now = r ? [r.left, r.top, r.width, r.height].map(Math.round).join(",") : null;
            if (!now || now !== last) { last = now; since = performance.now(); }
            else if (performance.now() - since >= hold) return done(true);
            if (performance.now() > end) return done(false);
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        })""", [selector, hold_ms, ms]))

    def _settled_empty(self) -> bool:
        shown, text = self.empty()
        return bool(shown) and not text.startswith(("Connecting", "Loading"))

    def cards(self, lane: str = LANE) -> list[str]:
        return self.page.evaluate(
            "(lane) => [...document.querySelectorAll(`.canvas[data-lane=\"${lane}\"] .card`)]"
            ".map(c => c.dataset.frame).sort()", lane)

    def empty(self) -> tuple[bool, str]:
        return tuple(self.page.evaluate(
            "() => { const e = document.getElementById('empty');"
            " return [getComputedStyle(e).display !== 'none', e.textContent]; }"))

    def in_view(self, fid: str) -> bool:
        return self.page.evaluate(
            """(id) => { const c = document.querySelector(`.card[data-frame="${id}"]`);
                const v = document.getElementById('view').getBoundingClientRect();
                if (!c) return false;
                const r = c.getBoundingClientRect();
                const x = (r.left + r.right) / 2, y = (r.top + r.bottom) / 2;
                return r.width > 0 && x > v.left && x < v.right && y > v.top && y < v.bottom; }""", fid)


@pytest.fixture
def board(page_url, tmp_path, monkeypatch) -> Iterator[Board]:
    root = tmp_path / "expiry.canvas"
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(root))
    forget()
    canvas.set_live(LANE)
    with pw.sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        yield Board(root, page, page_url)
        browser.close()
    canvas.set_live("main")
    forget()


def until(page, test: Callable[[], bool], ms: int = 8000) -> bool:
    deadline = time.monotonic() + ms / 1000
    while time.monotonic() < deadline:
        if test():
            return True
        page.wait_for_timeout(100)
    return test()


def test_the_page_holds_only_the_fresh_frames(board):
    board.put("old.html", age_s=2 * DAY)
    board.put("new.html")
    board.put("_status.html", age_s=9 * DAY)
    board.boot()
    assert board.cards() == ["_status", "new"]


def test_a_frame_crossing_the_line_leaves_an_open_page_without_a_reload(board):
    board.put("a.html")
    board.put("b.html")
    board.boot()
    board.page.evaluate("() => { window.__same = true; }")
    assert board.cards() == ["a", "b"]
    canvas.state().lanes[LANE]["a"]["mtime"] = time.time() + 2 * DAY
    canvas.sweep_expired(canvas.state(), now=time.time() + DAY + 60)
    assert until(board.page, lambda: board.cards() == ["a"])
    assert board.page.evaluate("() => window.__same") is True, "the page must not have reloaded"


def test_point_look_brings_it_back_and_the_camera_lands_on_it(board):
    board.put("old.html", age_s=2 * DAY)
    board.put("new.html")
    board.boot()
    assert board.cards() == ["new"]
    code, body = canvas.apply("/point", {"selector": "old", "look": True, "lane": LANE})
    assert code == 200, body
    assert until(board.page, lambda: board.cards() == ["new", "old"])
    assert until(board.page, lambda: board.in_view("old"))


def test_the_landing_is_on_the_latest_frame_that_renders(board):
    """The opening landing goes to the latest edit, and a hidden frame is never it. The older-looking
    `_status` is skipped by the rule it already had."""
    board.put("old.html", age_s=2 * DAY)
    board.put("recent.html", age_s=3600)
    board.boot()
    assert until(board.page, lambda: board.in_view("recent"))
    assert board.cards() == ["recent"]


def test_a_lane_of_only_old_frames_says_so(board):
    board.put("a.html", age_s=2 * DAY)
    board.put("b.html", age_s=3 * DAY)
    board.boot()
    assert board.cards() == []
    shown, text = board.empty()
    assert shown is True
    assert "2 older frames are hidden" in text


def test_a_lane_that_never_drew_still_says_nothing_drawn(board):
    board.put("a.html", lane=OTHER)
    board.boot()
    shown, text = board.empty()
    assert shown is True
    assert text == "Nothing drawn yet."


def test_the_last_frame_crossing_the_line_leaves_the_empty_state_with_the_count(board):
    board.put("a.html")
    board.boot()
    assert board.cards() == ["a"]
    canvas.sweep_expired(canvas.state(), now=time.time() + DAY + 60)
    assert until(board.page, lambda: board.cards() == [])
    shown, text = board.empty()
    assert shown is True
    assert "1 older frame is hidden" in text


def scale(page) -> float:
    return page.evaluate("() => new DOMMatrix(getComputedStyle(document.getElementById('stage')).transform).a")


def test_cb_look_left_counts_a_camera_slide_not_only_a_flight(board):
    """`cbLookLeft` is the page's "has the camera arrived?" (clipShow waits on it before a clip plays). Only flights
    set it, so every `apply(true)` (a .35 s CSS slide: the opening fit, a zoom by scale) read 0 while the board slid
    (procyon, 95cd266). A zoom by scale is a slide and nothing else. Mutation: drop the `flightEnds` line in
    `apply` and the most it reads stays 0."""
    board.put("a.html")
    board.boot()
    assert board.steady(".card[data-frame='a']")
    board.page.evaluate("""() => { window.__maxLeft = 0; const end = performance.now() + 1500;
      const tick = () => { window.__maxLeft = Math.max(window.__maxLeft, window.cbLookLeft());
                           if (performance.now() < end) requestAnimationFrame(tick); };
      requestAnimationFrame(tick); }""")
    canvas.publish("zoom", {"scale": 2, "lane": LANE})
    board.page.wait_for_timeout(800)
    assert board.page.evaluate("() => window.__maxLeft") > 0, "the slide read as a camera at rest"


def test_a_link_to_a_hidden_frame_brings_it_back(board, monkeypatch):
    """A summary drawn today linking to its detail from two days ago: the frame exists, so "no frame"
    would be false, and JJ has already asked for a click to fly there.

    The reveal's answer can beat the frame's event on the stream, so that race is forced here. The link's
    own id names the target (`to-old`), which the page's fuzzy selector matches: the camera must wait for
    the card and not zoom about 8x onto the link (3 of 20 clicks, the verifier of b1b8862)."""
    real = canvas._publish_frame
    monkeypatch.setattr(canvas, "_publish_frame", lambda st, lane, frame: threading.Timer(
        0.8, real, (st, lane, frame)).start() or 0)
    board.put("old.html", age_s=2 * DAY)
    p = board.root / LANE / "summary.html"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('<div style="width:500px;height:300px"><a id="to-old" href="old.html">detail</a></div>',
                 encoding="utf-8")
    board.boot()
    assert board.cards() == ["summary"]
    assert board.steady("#to-old"), "the link never held still"
    board.page.click("#to-old")
    board.page.wait_for_timeout(400)       # the answer is back and the frame's event is not
    assert scale(board.page) < 3, "the camera went to the link, not the frame"
    assert until(board.page, lambda: board.cards() == ["old", "summary"])
    assert until(board.page, lambda: board.in_view("old"))
    board.page.wait_for_timeout(1000)      # past a flight
    assert board.in_view("old") and scale(board.page) < 3


def test_a_clips_look_ahead_of_its_frame_waits_for_the_card(board, monkeypatch):
    """A clip's header comes over the voice socket and the frame's event over the stream, so the page's
    `cb-look` can arrive first. An element whose id names the frame must not take the camera."""
    real = canvas._publish_frame
    monkeypatch.setattr(canvas, "_publish_frame", lambda st, lane, frame: threading.Timer(
        0.8, real, (st, lane, frame)).start() or 0)
    board.put("old.html", age_s=2 * DAY)
    p = board.root / LANE / "summary.html"
    p.write_text('<div style="width:500px;height:300px"><span id="to-old">x</span></div>', encoding="utf-8")
    board.boot()
    canvas.keep_fresh(LANE, "old", canvas.state())
    board.page.evaluate("(lane) => window.postMessage({type: 'cb-look', lane, id: 'old'}, location.origin)", LANE)
    board.page.wait_for_timeout(400)
    assert scale(board.page) < 3, "the camera went to the element, not the frame"
    assert until(board.page, lambda: board.cards() == ["old", "summary"])
    assert until(board.page, lambda: board.in_view("old"))
    board.page.wait_for_timeout(1000)
    assert board.in_view("old") and scale(board.page) < 3


def test_the_canvas_says_how_long_its_look_has_left(board, monkeypatch):
    """Waiting on the card, then in flight, then landed, on a real page and a real look at a hidden frame.
    """
    real = canvas._publish_frame
    monkeypatch.setattr(canvas, "_publish_frame", lambda st, lane, frame: threading.Timer(
        0.8, real, (st, lane, frame)).start() or 0)
    board.put("old.html", age_s=2 * DAY)
    board.put("far.html")
    board.put("far2.html")
    board.put("far3.html")
    board.boot()
    left = "() => window.cbLookLeft()"
    assert board.page.evaluate(left) == 0, "nothing is on its way"
    canvas.apply("/point", {"selector": "far3", "look": True, "lane": LANE})
    board.page.wait_for_timeout(1000)
    assert board.page.evaluate(left) == 0, "that look has landed"

    canvas.apply("/look", {"id": "old", "lane": LANE})
    board.page.wait_for_timeout(300)        # the look is here and its card is not
    waiting = board.page.evaluate(left)
    assert waiting > 600, f"a flight has not started and is still owed: {waiting}"
    assert until(board.page, lambda: board.in_view("old"))
    assert until(board.page, lambda: board.page.evaluate(left) == 0, ms=2500)


def test_a_flight_says_what_it_has_left_until_his_hand_ends_it(board):
    ids = [f"f{i}" for i in range(16)]      # far enough apart that the far corner is a flight, not a hop
    for fid in ids:
        board.put(f"{fid}.html")
    board.boot()
    left = "() => window.cbLookLeft()"
    canvas.apply("/look", {"id": ids[0], "lane": LANE})
    assert until(board.page, lambda: board.in_view(ids[0]))
    assert until(board.page, lambda: board.page.evaluate(left) == 0, ms=2500)

    canvas.apply("/look", {"id": ids[-1], "lane": LANE})
    assert until(board.page, lambda: board.page.evaluate(left) > 350, ms=1000), "it is on its way, past a hop's 350"
    assert board.page.evaluate(left) <= 600
    board.page.mouse.move(600, 400)
    board.page.mouse.wheel(0, 120)
    assert until(board.page, lambda: board.page.evaluate(left) == 0, ms=200), "nothing is landing any more"


def test_the_count_follows_every_change(board):
    """JJ's page held "4 older frames are hidden" with 2 on the server (the verifier of b1b8862)."""
    board.put("a.html", age_s=2 * DAY)
    board.put("b.html", age_s=2 * DAY)
    board.put("c.html", age_s=2 * DAY)
    board.boot()
    assert "3 older frames" in board.empty()[1]

    canvas.apply("/remove", {"id": "a", "lane": LANE, "file_gone": True})     # a hidden file deleted
    assert until(board.page, lambda: "2 older frames" in board.empty()[1])

    canvas.apply("/point", {"selector": "b", "lane": LANE})                   # a bring-back, then its delete
    assert until(board.page, lambda: board.cards() == ["b"])
    canvas.apply("/remove", {"id": "b", "lane": LANE, "file_gone": True})
    assert until(board.page, lambda: board.cards() == [])
    assert until(board.page, lambda: board.empty() == (True, "1 older frame is hidden."))


def test_old_files_arriving_mid_session_are_counted(board):
    board.boot()
    assert board.empty() == (True, "Nothing drawn yet.")
    then = time.time() - 2 * DAY
    for fid in ("a", "b"):
        canvas.apply("/frame", {"id": fid, "kind": "html", "content": box(), "file": fid + ".html",
                                "mtime": then, "lane": LANE})
    assert until(board.page, lambda: board.empty() == (True, "2 older frames are hidden."))
    assert board.cards() == []


def test_a_page_connecting_is_swept_first(board):
    """The frame crossed the line since the last sweep: this page must never get a card for it."""
    board.put("a.html")
    board.put("b.html")
    forget()
    canvas.state().lanes.update(canvas.state().store.load()[0])
    canvas.state().lanes[LANE]["a"]["mtime"] = time.time() - 2 * DAY
    board.page.goto(board.url)
    board.page.wait_for_timeout(1500)
    assert board.cards() == ["b"]
