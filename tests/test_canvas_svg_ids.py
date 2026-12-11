"""Two frames may reuse an SVG id, and each still paints with its own.

Found 2026-10-15 drawing the strip mocks: every frame renders into ONE page, so a `<pattern id="...">` (or
any `url(#id)` target) reused in two frames resolves to whichever frame defined it first. `strip-d8`
first drew with `strip-d7`'s stripes. The fix scopes the ids a frame REFERENCES (url(#..), href="#..")
to that frame; an id nothing references (one `point` aims at) is left exactly as the author wrote it.

The seam is the real canvas page in a real browser, fed by the real canvas ops over the real SSE route,
the way test_canvas_skyline.py does it. What is asserted is what the browser resolves each reference
to: the first element in the document with that id, which is the rule that broke.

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


def svg(colour: str, pointable: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100">'
            f'<defs><linearGradient id="g"><stop offset="0" stop-color="{colour}"/>'
            f'<stop offset="1" stop-color="{colour}"/></linearGradient>'
            f'<pattern id="stripes" width="8" height="8" patternUnits="userSpaceOnUse">'
            f'<rect width="4" height="8" fill="{colour}"/></pattern></defs>'
            f'<rect class="paint" width="100" height="100" fill="url(#g)"/>'
            f'<rect class="paint2" x="100" width="100" height="100" style="fill: url(\'#stripes\')"/>'
            f'<circle id="{pointable}" cx="50" cy="50" r="10" fill="#fff"/></svg>')


RESOLVE = """(id) => {
  const card = document.querySelector(`[data-frame="${id}"]`);
  const out = {};
  for (const [cls, attr] of [["paint", "fill"], ["paint2", "style"]]) {
    const el = card.querySelector("." + cls);
    const m = (el.getAttribute(attr) || "").match(/url\\(\\s*['"]?#([^'")\\s]+)/);
    const target = m && document.getElementById(m[1]);      // what the browser paints with
    out[cls] = target && {
      inCard: card.contains(target),
      colour: (target.querySelector("stop, rect") || {}).getAttribute
        ? target.querySelector("stop, rect").getAttribute(target.tagName === "pattern" ? "fill" : "stop-color")
        : null };
  }
  const pts = card.querySelectorAll("circle[id]");
  out.pointable = [...pts].map(c => c.id);
  return out;
}"""


def put(kind: str, fid: str, content: str) -> None:
    code, body = canvas.apply("/frame", {"id": fid, "kind": kind, "content": content, "lane": LANE})
    assert code == 200, body


LANE = "_svgids"


@pytest.fixture
def page(browser, page_url):
    canvas.set_live(LANE)
    pg = browser.new_page(viewport={"width": 1280, "height": 900})
    yield pg
    pg.close()
    canvas.state().lanes.pop(LANE, None)


def test_two_svg_frames_reusing_ids_each_paint_with_their_own(page, page_url):
    put("svg", "red", svg("#ff0000", "dot-red"))
    put("svg", "blue", svg("#0000ff", "dot-blue"))
    page.goto(page_url)
    page.wait_for_function("() => document.querySelectorAll('[data-frame] .paint').length >= 2",
                           timeout=20000)
    red, blue = page.evaluate(RESOLVE, "red"), page.evaluate(RESOLVE, "blue")
    assert red["paint"] == {"inCard": True, "colour": "#ff0000"}, red
    assert blue["paint"] == {"inCard": True, "colour": "#0000ff"}, blue
    assert red["paint2"] == {"inCard": True, "colour": "#ff0000"}, red       # url('#x') inside style
    assert blue["paint2"] == {"inCard": True, "colour": "#0000ff"}, blue
    # an id nothing references is the author's, for `point`: untouched
    assert red["pointable"] == ["dot-red"] and blue["pointable"] == ["dot-blue"]


def test_an_html_frame_with_inline_svg_is_scoped_too(page, page_url):
    put("html", "h-red", "<p>red</p>" + svg("#ff0000", "hdot-red"))
    put("html", "h-blue", "<p>blue</p>" + svg("#0000ff", "hdot-blue"))
    page.goto(page_url)
    page.wait_for_function("() => document.querySelectorAll('[data-frame^=\"h-\"] .paint').length >= 2",
                           timeout=20000)
    blue = page.evaluate(RESOLVE, "h-blue")
    assert blue["paint"] == {"inCard": True, "colour": "#0000ff"}, blue
    assert blue["pointable"] == ["hdot-blue"]
