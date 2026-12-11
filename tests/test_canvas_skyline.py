"""New frames pack into the shape of the screen (skyline), not into a tall column.

JJ: "I have also noticed that the canvas, the way we are stacking the frames, it
follows like a vertical pattern. And I would like you to use the techniques we have used for the repo
canvas, either the sunflower seed pattern or the skyscraper stacking pattern. Or a skyline, you said,
right?"

The cause: the packer wrapped rows at a fixed 2400px, and a prose frame on a computer is as wide as the
canvas (~1360px), so a lane of documents became one frame per row, a column. On a phone the same fixed
width did the opposite: six phone-width frames sat in one long row on a portrait screen.

The seam is the real canvas page in a real browser, fed by the real canvas ops (`apply("/frame")`,
`apply("/relayout")`) over the real SSE route. What is asserted is where the cards ended up, read from
the DOM, against the viewport the test chose — never from the page's packing code. Frames are fixed-size
HTML boxes, so the sizes are known without a CDN.

Needs Chromium (Playwright); skipped without it.
"""
import asyncio
import threading

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

GAP = 48   # the gutter the page keeps between cards (page.py GAP); only used to check for overlaps

# Six mixed frames in arrival order: four as wide as a computer's prose frame, two diagrams.
DESKTOP = [("doc-a", 1360, 500), ("chart", 500, 500), ("doc-b", 1360, 700),
           ("table", 700, 400), ("doc-c", 1360, 400), ("doc-d", 1360, 600)]
# The same mix as a phone renders it: prose frames are phone-width there.
PHONE = [("p-a", 320, 500), ("p-b", 280, 300), ("p-c", 340, 700),
         ("p-d", 300, 420), ("p-e", 260, 260), ("p-f", 330, 560)]


@pytest.fixture(scope="module")
def page_url():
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
    yield f"http://127.0.0.1:{box['port']}/canvas"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        yield b
        b.close()


def frame(lane: str, fid: str, w: int, h: int) -> None:
    html = f'<div style="width:{w}px;height:{h}px;background:#cde"></div>'
    code, body = canvas.apply("/frame", {"id": fid, "kind": "html", "content": html, "lane": lane})
    assert code == 200, body


BOXES = """(ids) => ids.map(id => {
  const c = document.querySelector(`[data-frame="${id}"]`);
  return c && { id, x: c.offsetLeft, y: c.offsetTop, w: c.offsetWidth, h: c.offsetHeight };
})"""


class Board:
    def __init__(self, browser, url: str, lane: str, viewport: tuple[int, int]):
        self.lane = lane
        canvas.set_live(lane)
        self.page = browser.new_page(viewport={"width": viewport[0], "height": viewport[1]})
        self.url = url

    def open(self, ids: list[str]) -> None:
        self.page.goto(self.url)
        self.settle(ids)

    def settle(self, ids: list[str]) -> None:
        self.page.wait_for_function(
            "(ids) => ids.every(id => { const c = document.querySelector(`[data-frame=\"${id}\"]`);"
            " return c && c.offsetWidth > 0; })", arg=ids, timeout=20000)
        self.page.wait_for_timeout(1200)   # let the sticky packer pin every card

    def boxes(self, ids: list[str]) -> dict[str, dict]:
        got = self.page.evaluate(BOXES, ids)
        assert all(got), f"a card is missing: {got}"
        return {b["id"]: b for b in got}

    def close(self) -> None:
        self.page.close()
        canvas.state().lanes.pop(self.lane, None)


def extent(boxes: dict[str, dict]) -> tuple[int, int]:
    bs = list(boxes.values())
    return (max(b["x"] + b["w"] for b in bs) - min(b["x"] for b in bs),
            max(b["y"] + b["h"] for b in bs) - min(b["y"] for b in bs))


def overlaps(boxes: dict[str, dict]) -> list[tuple[str, str]]:
    bs = list(boxes.values())
    return [(a["id"], b["id"]) for i, a in enumerate(bs) for b in bs[i + 1:]
            if a["x"] < b["x"] + b["w"] + GAP and b["x"] < a["x"] + a["w"] + GAP
            and a["y"] < b["y"] + b["h"] + GAP and b["y"] < a["y"] + a["h"] + GAP]


@pytest.fixture
def desktop(browser, page_url):
    b = Board(browser, page_url, "_sky_desk", (1440, 900))
    yield b
    b.close()


@pytest.fixture
def phone(browser, page_url):
    b = Board(browser, page_url, "_sky_phone", (390, 844))
    yield b
    b.close()


def test_six_mixed_frames_on_a_computer_pack_wider_than_tall(desktop):
    for fid, w, h in DESKTOP:
        frame(desktop.lane, fid, w, h)
    ids = [f for f, _, _ in DESKTOP]
    desktop.open(ids)
    boxes = desktop.boxes(ids)
    w, h = extent(boxes)
    assert not overlaps(boxes), overlaps(boxes)
    assert w >= h, f"a {w}x{h} board on a 1440x900 screen is a column: {boxes}"


def test_the_same_mix_on_a_phone_packs_taller_than_wide(phone):
    for fid, w, h in PHONE:
        frame(phone.lane, fid, w, h)
    ids = [f for f, _, _ in PHONE]
    phone.open(ids)
    boxes = phone.boxes(ids)
    w, h = extent(boxes)
    assert not overlaps(boxes), overlaps(boxes)
    assert h >= w, f"a {w}x{h} board on a 390x844 screen is a strip: {boxes}"


def test_frames_added_one_at_a_time_keep_their_spots_and_still_pack_wide(desktop):
    """Sticky (spec 022 FR6): each new frame lands in free space and no earlier frame moves — and the
    board that grows that way, one live frame at a time, is still screen-shaped."""
    desktop.open([])
    seen: dict[str, dict] = {}
    for fid, w, h in DESKTOP:
        frame(desktop.lane, fid, w, h)
        desktop.settle(list(seen) + [fid])
        boxes = desktop.boxes(list(seen) + [fid])
        moved = {k: (seen[k], boxes[k]) for k in seen if (seen[k]["x"], seen[k]["y"]) != (boxes[k]["x"], boxes[k]["y"])}
        assert not moved, f"adding {fid} moved {moved}"
        seen = boxes
    assert not overlaps(seen), overlaps(seen)
    w, h = extent(seen)
    assert w >= h, f"grown live, the board is {w}x{h}: {seen}"


def test_relayout_repacks_into_the_screen_shape(desktop):
    for fid, w, h in DESKTOP:
        frame(desktop.lane, fid, w, h)
    ids = [f for f, _, _ in DESKTOP]
    desktop.open(ids)
    code, body = canvas.apply("/relayout", {"lane": desktop.lane})
    assert code == 200, body
    desktop.page.wait_for_timeout(1200)
    boxes = desktop.boxes(ids)
    w, h = extent(boxes)
    assert not overlaps(boxes), overlaps(boxes)
    assert w >= h, f"relayout left a {w}x{h} column: {boxes}"
