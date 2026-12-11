"""A point lights an element INSIDE an animation, on the real canvas page (BROWSER RUN: ask for a slot).

The page half of tests/test_anim_highlight.py: in a real Chromium against the real canvas page and SSE route
(in-process, ephemeral port), a point at a name the file declared in `window.highlights` reaches the frame's
`window.highlight`, the card gets no ring (the frame paints its own emphasis), the next point clears it, the DOM
still wins for an unscoped name, an undeclared name falls back to today's ring, and the page reports the names to
the server on render. What the frame lit is read off the frame's OWN document, never from the page's code.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

LANE = "_hlpage"
ANIM = """<!doctype html>
<html><body><div id="lit">none</div><div id="t">t 0.00</div>
<script>
  window.duration = 6;
  window.highlights = ["mic", "server"];
  let on = null;
  window.highlight = (n) => { on = n; };
  window.seek = (t) => {
    document.getElementById("t").textContent = "t " + t.toFixed(2);
    document.getElementById("lit").textContent = on || "none";
  };
</script></body></html>
"""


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


@pytest.fixture
def board(base_url):
    pw = pytest.importorskip("playwright.sync_api")
    canvas.set_live(LANE)
    canvas.apply("/frame", {"id": "stack", "kind": "anim", "content": ANIM, "lane": LANE, "file": "stack.anim.html"})
    with pw.sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(base_url + "/canvas")
        page.wait_for_function("() => document.querySelector('[data-frame=\"stack\"] iframe.anim')", timeout=20000)
        page.wait_for_timeout(1200)

        def anim():
            return next(f for f in page.frames if f.parent_frame == page.main_frame and f.url.startswith("about:srcdoc"))

        def lit() -> str:
            page.wait_for_timeout(250)
            return anim().evaluate("() => document.getElementById('lit').textContent")

        def ringed() -> bool:
            return page.evaluate("() => !!document.querySelector('[data-frame=\"stack\"][data-cb-pointed]')")

        def point(sel: str):
            code, out = canvas.apply("/point", {"selector": sel, "lane": LANE})
            assert code == 200, out
            return out

        yield type("Board", (), {"page": page, "lit": staticmethod(lit), "ringed": staticmethod(ringed),
                                 "point": staticmethod(point)})
        browser.close()
    canvas.state().lanes.pop(LANE, None)
    canvas.state().point.pop(LANE, None)


def test_the_page_reports_the_names_on_render(board):
    f = canvas.state().lanes[LANE]["stack"]
    assert f.get("highlights") == ["mic", "server"], f


def test_a_scoped_point_lights_it_inside_and_rings_nothing(board):
    out = board.point("stack:server")
    assert out["inside"]["highlight"] == "server"
    assert board.lit() == "server"
    assert not board.ringed()


def test_an_unscoped_name_nothing_else_answers_lights_it(board):
    board.point("#mic")
    assert board.lit() == "mic"


def test_the_next_point_and_a_clear_take_it_off(board):
    board.point("stack:mic")
    assert board.lit() == "mic"
    board.point("stack:server")
    assert board.lit() == "server"
    board.point("")
    assert board.lit() == "none"


def test_the_dom_wins_for_an_unscoped_name(board):
    canvas.apply("/frame", {"id": "notes", "kind": "html", "lane": LANE, "content": '<p id="server">server</p>'})
    board.page.wait_for_function("() => document.querySelector('[data-frame=\"notes\"] #server, [data-frame=\"notes\"] p')",
                                 timeout=10000)
    board.point("#server")
    assert board.lit() == "none"
    assert board.page.evaluate("() => !!document.querySelector('[data-frame=\"notes\"] [data-cb-pointed]')")


def test_a_redraw_that_fails_keeps_none_of_the_old_names(board):
    # paint() drops the animation handle on every redraw: a file rewritten without seek must not go on reporting
    # (or answering points with) the names the previous version declared.
    canvas.apply("/frame", {"id": "stack", "kind": "anim", "lane": LANE, "file": "stack.anim.html",
                            "content": "<!doctype html><html><body><script>window.duration = 3;</script></body></html>"})
    board.page.wait_for_function("() => /seek/.test((document.querySelector('[data-frame=\"stack\"] .body') || {}).textContent || '')",
                                 timeout=10000)
    board.page.wait_for_timeout(500)
    f = canvas.state().lanes[LANE]["stack"]
    assert f.get("render") == "error" and not f.get("highlights"), f


def test_point_look_at_a_name_inside_frames_the_animation(board):
    # The camera's lookups (lookTarget, findEl) fall back to the animation's card for a name it lights inside, so
    # `point #mic --look` brings him to it instead of waiting for a DOM element that never comes.
    canvas.apply("/frame", {"id": "far", "kind": "html", "lane": LANE,
                            "content": '<div style="width:2400px;height:1600px">far away</div>'})
    board.page.wait_for_function("() => document.querySelector('[data-frame=\"far\"]')", timeout=10000)
    board.page.wait_for_timeout(800)
    canvas.apply("/point", {"selector": "far", "lane": LANE, "look": True})
    board.page.wait_for_timeout(1500)

    def stack_centre_in_view() -> bool:
        return board.page.evaluate("""() => {
            const r = document.querySelector('[data-frame="stack"]').getBoundingClientRect();
            const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
            return cx > innerWidth * 0.25 && cx < innerWidth * 0.75 && cy > innerHeight * 0.2 && cy < innerHeight * 0.8;
        }""")
    assert not stack_centre_in_view(), "the camera did not leave the animation; the test cannot tell a look"
    canvas.apply("/point", {"selector": "#mic", "lane": LANE, "look": True})
    board.page.wait_for_timeout(2000)
    assert stack_centre_in_view()
    assert board.lit() == "mic"


def test_zoom_at_a_name_inside_frames_the_animation(board):
    # findEl, the camera's lookup for `zoom` and an armed cue's look, falls back to the animation's card too.
    canvas.apply("/frame", {"id": "far", "kind": "html", "lane": LANE,
                            "content": '<div style="width:2400px;height:1600px">far away</div>'})
    board.page.wait_for_function("() => document.querySelector('[data-frame=\"far\"]')", timeout=10000)
    board.page.wait_for_timeout(800)
    canvas.apply("/point", {"selector": "far", "lane": LANE, "look": True})
    board.page.wait_for_timeout(1500)

    def stack_centre_in_view() -> bool:
        return board.page.evaluate("""() => {
            const r = document.querySelector('[data-frame="stack"]').getBoundingClientRect();
            const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
            return cx > innerWidth * 0.25 && cx < innerWidth * 0.75 && cy > innerHeight * 0.2 && cy < innerHeight * 0.8;
        }""")
    assert not stack_centre_in_view(), "the camera did not leave the animation; the test cannot tell a zoom"
    code, out = canvas.apply("/zoom", {"selector": "#mic", "lane": LANE})
    assert code == 200, out
    board.page.wait_for_timeout(2000)
    assert stack_centre_in_view()


def test_an_undeclared_name_lights_nothing_inside_and_says_why(board):
    out = board.point("stack:kokoro")
    assert out["inside"]["reason"] == "not_declared"
    assert board.lit() == "none"
