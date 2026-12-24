"""A frame that grows elsewhere never slides the frame he is looking at off his screen (BROWSER RUN: ask for a slot).

JJ: "I saw that you were showing me this frame, but you didn't speak. Why?" magnus had copied in a
bigger live chart; the packer re-flowed the lane and the frame on his screen moved 1493 px in canvas space, under a
camera that stayed put because his last look was minutes old (holdLook follows a look only for 30 s). layout() moves
the camera with the frame he is looking at (followShift); tests/test_repack_keeps_his_frame.py checks that arithmetic.
This checks the wiring on the real page:
  - his view on a frame, his own small pan (which ends the look hold, as his hand does), another frame grows past it:
    his frame stays where it was on his screen while its place on the canvas changed (red on main at 0474ff5: the
    grown frame covered the view when layout() read it, so nothing was followed);
  - the same grow in the middle of his drag: the drag's next move must not undo the follow (mizar on 7515fe9);
  - the same grow within half a second of a pan that brought him to another frame: the follow takes the frame he
    let go on, not the one before the pan (mizar on 7515fe9).
Real Chromium against the real canvas page and SSE route, in-process on an ephemeral port; never his server.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

LANE = "_repack"
SMALL = '<div style="width:420px;height:260px;background:#234">first, small</div>'
BIG = '<div style="width:2600px;height:1900px;background:#234">first, grown</div>'
HIS = '<div style="width:520px;height:320px;background:#432">the frame he is looking at</div>'
OTHER = '<div style="width:480px;height:300px;background:#243">another frame</div>'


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


class Board:
    def __init__(self, page):
        self.page = page

    def rect(self, fid: str) -> dict:
        return self.page.evaluate(f"""() => {{ const e = document.querySelector('[data-frame="{fid}"]');
            const r = e.getBoundingClientRect();
            return {{ sx: r.left, sy: r.top, cx: e.offsetLeft, cy: e.offsetTop, w: r.width, h: r.height }}; }}""")

    def look(self, fid: str):
        canvas.apply("/point", {"selector": fid, "lane": LANE, "look": True})
        self.page.wait_for_timeout(2000)

    def pan(self, dx: float, dy: float, start=(640, 760)):
        m = self.page.mouse
        m.move(*start)
        m.down()
        m.move(start[0] + dx, start[1] + dy, steps=6)
        m.up()

    def fingers(self, kind: str, a: tuple[float, float], b: tuple[float, float] | None = None):
        """Two fingers on the glass (CDP touch events, which the page sees as pointer events, as on his phone):
        kind touchStart / touchMove with both points, touchEnd with none."""
        cdp = getattr(self, "_cdp", None) or self.page.context.new_cdp_session(self.page)
        self._cdp = cdp
        pts = ([] if kind == "touchEnd" or b is None
               else [{"x": a[0], "y": a[1], "id": 0}, {"x": b[0], "y": b[1], "id": 1}])
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": pts})
        self.page.wait_for_timeout(60)

    def grow_first(self):
        size = "() => { const e = document.querySelector('[data-frame=\"first\"]'); " \
               "return e.offsetWidth + 'x' + e.offsetHeight; }"
        was = self.page.evaluate(size)
        canvas.apply("/frame", {"id": "first", "kind": "html", "content": BIG, "lane": LANE})
        self.page.wait_for_function(f"() => ({size})() !== {was!r}", timeout=10000)


@pytest.fixture
def board(base_url, request):
    """A lane holding `request.param` frames in creation order (first is the one that grows), his page on it."""
    pw = pytest.importorskip("playwright.sync_api")
    frames = getattr(request, "param", ("first", "his"))
    content = {"first": SMALL, "his": HIS, "other": OTHER}
    canvas.set_live(LANE)
    for fid in frames:
        canvas.apply("/frame", {"id": fid, "kind": "html", "content": content[fid], "lane": LANE})
    try:
        with pw.sync_playwright() as p:
            try:
                browser = browser_low.launch(p)
            except Exception as exc:  # noqa: BLE001
                no_chromium(exc)
            # has_touch: the pinch tests use two real fingers (CDP touch events), the way his phone does.
            page = browser.new_context(viewport={"width": 1280, "height": 800}, has_touch=True).new_page()
            page.goto(base_url + "/canvas")
            sel = " && ".join(f"document.querySelector('[data-frame=\"{f}\"]')" for f in frames)
            page.wait_for_function(f"() => {sel}", timeout=20000)
            page.wait_for_timeout(1000)
            yield Board(page)
            browser.close()
    finally:
        canvas.state().lanes.pop(LANE, None)
        canvas.state().point.pop(LANE, None)


def _held(before: dict, after: dict, tol: float = 4) -> None:
    moved = abs(after["cx"] - before["cx"]) + abs(after["cy"] - before["cy"])
    assert moved > 100, f"the grow did not move his frame on the canvas, so this cannot tell: {before} -> {after}"
    slid = abs(after["sx"] - before["sx"]) + abs(after["sy"] - before["sy"])
    assert slid <= tol, f"his frame slid {slid:.0f} px on his screen: {before} -> {after}"


def test_a_frame_growing_elsewhere_leaves_his_frame_where_it_was_on_screen(board):
    board.look("his")
    board.pan(12, -8)                       # his own hand: ends the look hold
    board.page.wait_for_timeout(800)
    before = board.rect("his")
    assert 0 <= before["sx"] < 1280 and 0 <= before["sy"] < 800, f"his frame is not on screen: {before}"
    said = []                               # what the page tells the log about the re-pack, and the route's answer
    board.page.on("response", lambda r: said.append((r.status, r.request.post_data_json))
                  if "/canvas/repack" in r.url else None)
    board.grow_first()
    board.page.wait_for_timeout(1500)
    _held(before, board.rect("his"))
    moved = [body for status, body in said if status == 200 and body["moved"]]
    assert moved, f"frames moved and the page never said so: {said}"
    assert all(b["lane"] == LANE and b["why"] in ("frame", "drawn", "resize") and b["anchor"] == b["seen_frame"] == "his"
               and b["cam_moved"] and not b["hidden"] for b in moved), moved


def test_a_grow_in_the_middle_of_his_drag_is_not_undone_by_its_next_move(board):
    board.look("his")
    m = board.page.mouse
    m.move(640, 760)
    m.down()
    m.move(650, 754, steps=4)               # the drag is under way
    board.page.wait_for_timeout(300)
    before = board.rect("his")
    board.grow_first()                      # re-pack mid-drag: the camera follows his frame
    board.page.wait_for_timeout(800)
    m.move(655, 751, steps=2)               # his hand moves on by (5, -3)
    m.up()
    board.page.wait_for_timeout(500)
    after = board.rect("his")
    # Where the hand's own (5, -3) would put it, give or take: the follow must have survived the drag's next move.
    expect = {**after, "sx": before["sx"] + 5, "sy": before["sy"] - 3}
    _held({**before, "sx": expect["sx"], "sy": expect["sy"]}, after, tol=6)


@pytest.mark.parametrize("board", [("other", "first", "his")], indirect=True)
def test_a_grow_right_after_his_pan_follows_the_frame_he_let_go_on(board):
    board.look("other")
    board.page.wait_for_timeout(500)
    his = board.rect("his")
    # His pan brings his frame to the middle of the screen; the grow lands well inside the settle delay. The drag
    # starts at the screen's centre, which is always on the page, whatever is off screen.
    cx, cy = his["sx"] + his["w"] / 2, his["sy"] + his["h"] / 2
    board.pan(640 - cx, 400 - cy, start=(640, 400))
    before = board.rect("his")
    assert before["sx"] < 640 < before["sx"] + before["w"] and before["sy"] < 400 < before["sy"] + before["h"], \
        f"the pan did not bring his frame to the middle of the screen, so this cannot tell: {his} -> {before}"
    other_before = board.rect("other")
    board.grow_first()
    board.page.wait_for_timeout(1500)
    after = board.rect("his")
    assert abs(board.rect("other")["cx"] - other_before["cx"]) + abs(board.rect("other")["cy"] - other_before["cy"]) \
        < 50, "the grow moved `other` too, so following it would also hold his frame and this cannot tell"
    _held(before, after)


def test_a_grow_in_the_middle_of_his_pinch_is_not_undone_by_its_next_move(board):
    # His phone: two fingers about the screen's middle, spreading a little (a slow zoom), and a frame grows mid-pinch.
    board.look("his")
    board.fingers("touchStart", (590, 400), (690, 400))
    board.fingers("touchMove", (585, 400), (695, 400))          # the pinch is under way
    board.page.wait_for_timeout(300)
    before = board.rect("his")
    board.grow_first()                                            # re-pack mid-pinch: the camera follows his frame
    board.page.wait_for_timeout(800)
    board.fingers("touchMove", (580, 400), (700, 400))          # his fingers spread on: 110 -> 120 px apart
    board.fingers("touchEnd", (0, 0))
    board.page.wait_for_timeout(500)
    after = board.rect("his")
    # That last move zooms about the midpoint (640, 400) by 120/110; his frame should be where that zoom puts it.
    r = 120 / 110
    expect = {"sx": 640 + (before["sx"] - 640) * r, "sy": 400 + (before["sy"] - 400) * r}
    _held({**before, **expect}, after, tol=8)


@pytest.mark.parametrize("board", [("other", "first", "his")], indirect=True)
def test_a_grow_right_after_his_pinch_follows_the_frame_he_let_go_on(board):
    # Two fingers moving together pan, as on his phone: they bring his frame to the middle, then lift.
    board.look("other")
    board.page.wait_for_timeout(500)
    his = board.rect("his")
    dx, dy = 640 - (his["sx"] + his["w"] / 2), 400 - (his["sy"] + his["h"] / 2)
    a, b = (600.0, 400.0), (680.0, 400.0)
    board.fingers("touchStart", a, b)
    for i in range(1, 7):
        f = i / 6
        board.fingers("touchMove", (a[0] + dx * f, a[1] + dy * f), (b[0] + dx * f, b[1] + dy * f))
    board.fingers("touchEnd", (0, 0))
    before = board.rect("his")
    assert before["sx"] < 640 < before["sx"] + before["w"] and before["sy"] < 400 < before["sy"] + before["h"], \
        f"the pinch did not bring his frame to the middle of the screen, so this cannot tell: {his} -> {before}"
    other_before = board.rect("other")
    board.grow_first()
    board.page.wait_for_timeout(1500)
    o = board.rect("other")
    assert abs(o["cx"] - other_before["cx"]) + abs(o["cy"] - other_before["cy"]) < 50, \
        "the grow moved `other` too, so following it would also hold his frame and this cannot tell"
    _held(before, board.rect("his"))
