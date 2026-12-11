"""A lane still on the skyline's spots is re-packed into reading order once, and never while he sees it.

mizar, 2026-11-14 (F3 on 3891f99): lanes laid out before reading order kept their spots, so an append on
magnus's 106 frames landed at the far edge. 6767ab1 re-packs such a lane once, the way an automatic
re-pack already waits (repackLater, 2026-11-10): not while the lane is on screen, at once when it isn't.
vela, 2026-11-14 12:20: "a page check that the one-time re-pack never fires while the lane is shown".

The real canvas page in real Chromium, fed by the real canvas ops (as test_canvas_skyline.py): frames
pinned out of creation order with `/placed`, then the page opened on them. What is asserted is where the
cards sit, read from the DOM. Needs Chromium (Playwright); skipped without it. HEAVY: a browser run.
"""
import asyncio
import threading

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

IDS = ["ro-a", "ro-b", "ro-c"]                       # creation order
GAP = 48                                             # page.py's gutter
# The skyline's spots, reversed (the newest frame at the left), spaced by the card's MEASURED width: a card
# is its content plus the bar and padding, so pins 448 apart overlapped and the reflow moved them, which
# read as the re-pack firing (mizar's away run, 2026-11-14: a false red).
PINNED: dict[str, tuple[int, int]] = {}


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
    from tests.aio_loop import stop_loop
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


BOXES = """(ids) => ids.map(id => {
  const c = document.querySelector(`[data-frame="${id}"]`);
  return c && [c.offsetLeft, c.offsetTop];
})"""


@pytest.fixture
def board(browser, page_url):
    lane = "_ro_page"
    canvas.set_live(lane)
    for fid in IDS:
        html = '<div style="width:400px;height:300px;background:#cde"></div>'
        code, body = canvas.apply("/frame", {"id": fid, "kind": "html", "content": html, "lane": lane})
        assert code == 200, body
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    ready = ("(ids) => ids.every(id => { const c = document.querySelector(`[data-frame=\"${id}\"]`);"
             " return c && c.offsetWidth > 0; })")
    page.goto(page_url)
    page.wait_for_function(ready, arg=IDS, timeout=20000)
    page.wait_for_timeout(800)                       # its own first pack has been reported
    # Measure a real card, then pin all three out of order, clear of each other, and load the page again.
    cw, ch = page.evaluate("() => { const c = document.querySelector('[data-frame=\"ro-a\"]');"
                           " return [c.offsetWidth, c.offsetHeight]; }")
    page.close()                                     # so its next report can't overwrite the pins below
    PINNED.clear()
    PINNED.update({"ro-a": (2 * (cw + GAP), 0), "ro-b": (cw + GAP, 0), "ro-c": (0, 0)})
    code, body = canvas.apply("/placed", {"lane": lane, "viewport": {}, "frames": {
        fid: {"x": x, "y": y, "w": cw, "h": ch} for fid, (x, y) in PINNED.items()}})
    assert code == 200, body
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.goto(page_url)
    page.wait_for_function(ready, arg=IDS, timeout=20000)
    assert spots(page) == [PINNED[f] for f in IDS], "fixture: the page must open on the pinned spots"
    yield page
    page.close()
    canvas.state().lanes.pop(lane, None)


def spots(page):
    return [tuple(s) for s in page.evaluate(BOXES, IDS)]


def test_an_out_of_order_lane_does_not_move_while_it_is_shown(board):
    board.wait_for_timeout(2500)                      # several layouts and a report have run
    assert spots(board) == [PINNED[f] for f in IDS]


def test_it_is_re_packed_in_creation_order_once_he_cant_see_it(board):
    board.wait_for_timeout(1200)
    assert spots(board) == [PINNED[f] for f in IDS]   # still shown: untouched
    board.evaluate("""() => {
      Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "hidden" });
      document.dispatchEvent(new Event("visibilitychange"));
    }""")
    board.wait_for_timeout(1200)
    got = spots(board)
    ordered = sorted(range(len(IDS)), key=lambda i: (got[i][1], got[i][0]))
    assert ordered == [0, 1, 2], got                  # ro-a, ro-b, ro-c read in creation order
    assert got[0] == (0, 0)
