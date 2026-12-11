"""A link in one frame that names ANOTHER frame flies the camera there instead of navigating.

JJ: "How can I click a link that refers to another frame? And have the camera take me
to that other frame. ... right now, when I click that full table link in that frame, I just got a 404."
The live case: `apps-summary.md` held `[Full table](applications.md)`, `applications.md` sat beside it in
the same lane folder, and the click opened a new tab on `/applications.md` — a 404.

Both inputs are driven because they failed differently: a TAP reached the link and opened the 404 tab
(JJ's case), while a MOUSE click never reached it at all — the pan handler's pointer capture, taken on
pointerdown, retargeted every click to #view, so on a computer a frame's links were simply dead.

The seam is the real canvas page in a real browser, fed by the real canvas ops (`apply("/frame")`,
`apply("/look")`) over the real SSE route, clicked with a real mouse. What is asserted is what he sees:
whether a tab opened, and where the target card sits in the viewport afterwards — measured from the
card's on-screen box, never from the page's camera code.

Needs Chromium (Playwright) and the network (the page loads marked and mermaid from a CDN); skipped
without them.
"""
import asyncio
import threading

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

LANE = "_links"
SUMMARY = "# Apps summary\n\nThree applications are shortlisted.\n\n[Full table](applications.md)\n"
TABLE = ("| App | Owner | State |\n|---|---|---|\n| Alpha | Ana | live |\n"
         "| Beta | Ben | pilot |\n| Gamma | Gil | idea |\n")
# One html frame carrying every href form, plus the two that must NOT fly.
LINKS = """<div style="padding:16px;font:16px sans-serif">
<p><a id="l-file" href="applications.md">file name</a></p>
<p><a id="l-dot" href="./applications.md">dot-slash file name</a></p>
<p><a id="l-stem" href="applications">bare stem</a></p>
<p><a id="l-hash" href="#applications">hash id</a></p>
<p><a id="l-missing" href="ghost-frame.md">missing link</a></p>
<p><a id="l-web" href="https://example.com/">the web</a></p>
</div>"""
# Enough filler frames that the target is packed well away from the source, so "the camera moved to
# it" cannot be satisfied by the target already being where the camera was.
FILLER = "\n\n".join(f"Filler paragraph {i}. " + "words " * 40 for i in range(6))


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


# Where a frame's card sits relative to the canvas viewport: its centre's offset from the viewport
# centre, in screen px, and whether the whole card is on screen.
WHERE = """(id) => {
  const c = document.querySelector(`[data-frame="${id}"]`);
  const v = document.getElementById('view').getBoundingClientRect();
  const b = c.getBoundingClientRect();
  return { dx: (b.left + b.width / 2) - (v.left + v.width / 2),
           dy: (b.top + b.height / 2) - (v.top + v.height / 2),
           whole: b.left >= v.left && b.right <= v.right && b.top >= v.top && b.bottom <= v.bottom,
           transform: getComputedStyle(document.getElementById('stage')).transform };
}"""


@pytest.fixture
def board(page_url):
    canvas.set_live(LANE)
    for fid, kind, content in [("apps-summary", "markdown", SUMMARY), ("links", "html", LINKS),
                               ("filler-a", "markdown", FILLER), ("filler-b", "markdown", FILLER),
                               ("applications", "markdown", TABLE)]:
        canvas.apply("/frame", {"id": fid, "kind": kind, "content": content, "lane": LANE})
    with pw.sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        # has_touch: a TAP is how JJ hit the 404 (a touch click reaches the link); a mouse click is
        # the computer's path, which pointer capture used to swallow before the link ever saw it.
        ctx = browser.new_context(viewport={"width": 1200, "height": 800}, has_touch=True)
        page = ctx.new_page()
        popups: list = []   # listening AFTER new_page, which itself fires a "page" event
        ctx.on("page", lambda pg: popups.append(pg))
        page.goto(page_url)
        try:
            page.wait_for_function("() => document.querySelector('[data-frame=\"apps-summary\"] .md a')",
                                   timeout=20000)
        except pw.TimeoutError:   # (the page never rendered in time; any other error fails the test: no_chromium.py)
            browser.close()
            pytest.skip("markdown did not render (no network for marked's CDN?)")
        page.wait_for_timeout(1500)   # let the board pack and settle

        def look(fid: str) -> None:
            code, body = canvas.apply("/look", {"id": fid, "lane": LANE})
            assert code == 200, body
            page.wait_for_timeout(1200)

        def where(fid: str) -> dict:
            return page.evaluate(WHERE, fid)

        def click(selector: str, how: str = "touch") -> None:
            if how == "touch":
                page.tap(selector)
            else:
                page.click(selector)
            # A flight is 600ms; leave room for it to land. wait_for_timeout, NOT time.sleep: the sync
            # API only delivers events (the popup a 404 tab raises) while a Playwright call is running.
            page.wait_for_timeout(1400)

        yield type("Board", (), {"page": page, "popups": popups, "look": staticmethod(look),
                                 "where": staticmethod(where), "click": staticmethod(click)})
        browser.close()
    canvas.state().lanes.pop(LANE, None)


def _away(w: dict) -> bool:
    return abs(w["dx"]) > 150 or abs(w["dy"]) > 150 or not w["whole"]


def _centred(w: dict) -> bool:
    return abs(w["dx"]) <= 4 and abs(w["dy"]) <= 4 and w["whole"]


def _tabs(board) -> list[str]:
    return [p.url for p in board.popups]


@pytest.mark.parametrize("how", ["touch", "mouse"])
def test_jjs_case_a_markdown_link_to_a_sibling_file_flies_to_that_frame(board, how):
    board.look("apps-summary")
    assert _away(board.where("applications")), "precondition: the table is not already in view"
    url = board.page.url
    board.click('[data-frame="apps-summary"] .md a', how)
    assert _tabs(board) == [], f"the link opened a tab: {_tabs(board)}"
    assert board.page.url == url
    w = board.where("applications")
    assert _centred(w), f"camera did not land on the table: {w}"


@pytest.mark.parametrize("anchor", ["l-file", "l-dot", "l-stem", "l-hash"])
def test_every_frame_href_form_flies_to_the_frame(board, anchor):
    board.look("links")
    assert _away(board.where("applications")), "precondition: the table is not already in view"
    board.click(f"#{anchor}")
    assert _tabs(board) == [], f"{anchor} opened a tab: {_tabs(board)}"
    w = board.where("applications")
    assert _centred(w), f"{anchor}: camera did not land on the table: {w}"


@pytest.mark.parametrize("how", ["touch", "mouse"])
def test_a_link_to_a_frame_that_does_not_exist_stays_put_and_says_so(board, how):
    board.look("links")
    before = board.where("links")["transform"]
    board.click("#l-missing", how)
    assert _tabs(board) == [], f"a missing frame opened a tab (the 404): {_tabs(board)}"
    assert board.where("links")["transform"] == before, "the camera moved for a missing frame"
    assert "ghost-frame" in board.page.evaluate("() => document.body.innerText"), \
        "nothing told him the frame is not there"


def test_a_drag_that_starts_on_a_link_pans_and_does_not_follow_it(board):
    # The pointer capture now starts on the first MOVE (so a still click reaches the link); a pan must
    # still be a pan, and must never be read as a click on the link it began over.
    board.look("apps-summary")
    page = board.page
    box = page.locator('[data-frame="apps-summary"] .md a').bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    before = board.where("apps-summary")
    page.mouse.move(x, y)
    page.mouse.down()
    for i in range(1, 11):
        page.mouse.move(x - 20 * i, y)
    page.mouse.up()
    page.wait_for_timeout(1400)
    after = board.where("apps-summary")
    assert _tabs(board) == []
    assert abs((after["dx"] - before["dx"]) + 200) <= 2, f"the drag did not pan 200px left: {before} -> {after}"
    assert _away(board.where("applications")), "a drag that began on the link flew to its frame"


def test_a_web_link_still_opens_outside_the_canvas(board):
    target = board.page.evaluate("() => document.getElementById('l-web').target")
    assert target == "_blank"
