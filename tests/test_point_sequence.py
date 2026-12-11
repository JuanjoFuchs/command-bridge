"""`point` reaches the parts of a mermaid sequenceDiagram: participants by ALIAS, and arrows (messages)
by their LABEL text or its slug (JJ, before the AI Tinkerers demo: pointing must reach
"ARROWS in a mermaid sequenceDiagram (and participants)").

The seam is the real canvas page in a real browser, fed by the real canvas ops (`apply("/frame")`,
`apply("/point")`) over the real SSE route — what is asserted is which SVG elements carry the pointer
(`data-cb-pointed`).

Also pins the live defect it was found next to: a one-letter alias like `A` was handed to
`querySelector` first, where it is a TAG selector — it matched any `<a>` link in any markdown frame on
the canvas, so `point A` lit a link somewhere else and nothing in the diagram.

Needs Chromium (Playwright) and the network (mermaid loads from its CDN); skipped without them.
"""
import asyncio
import threading
import time

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

SEQ = """sequenceDiagram
    participant JJ as You (mic)
    participant S as Server (no LLM)
    participant A as Agent (Claude Code)
    A->>S: watch --since 14680
    JJ->>S: speech
    S-->>A: push: the turn + next command
    A->>S: say "On it."
"""
LANE = "_seq"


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
        box["runner"] = runner
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{box['port']}/canvas"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


@pytest.fixture
def lit(page_url):
    canvas.set_live(LANE)
    canvas.apply("/frame", {"id": "loop", "kind": "mermaid", "content": SEQ, "lane": LANE})
    # A markdown frame with a LINK, the decoy `point A` used to hit.
    canvas.apply("/frame", {"id": "notes", "kind": "markdown", "lane": LANE,
                            "content": "# notes\n\nsee [the docs](https://example.com)"})
    with pw.sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1200, "height": 900})
        page.goto(page_url)
        try:
            page.wait_for_function("() => document.querySelector('[data-frame=\"loop\"] svg .messageText')",
                                   timeout=20000)
        except pw.TimeoutError:   # (the page never rendered in time; any other error fails the test: no_chromium.py)
            browser.close()
            pytest.skip("mermaid did not render (no network for its CDN?)")
        time.sleep(2.0)   # let the board settle: a re-layout clears a halo by design (`layout()`)

        def point(selector: str) -> list[str]:
            """What `point <selector>` resolves to, as the page reports it to `inspect` (one element is
            outlined, several get one halo — so the DOM's `data-cb-pointed` alone does not say which)."""
            code, body = canvas.apply("/point", {"selector": selector, "lane": LANE})
            assert code == 200, body
            time.sleep(0.4)
            lit_now = page.evaluate("() => document.querySelectorAll('[data-cb-pointed], #stage > .halo').length")
            code, ans = canvas.apply("/inspect", {"selector": selector, "lane": LANE})
            assert code == 200, ans
            got = [f"{e['tag']}|{e['cls'] or ''}|{e['text'] or ''}" for e in ans["elements"]]
            assert not got or lit_now, f"{selector!r} resolved but nothing lit"
            return got

        point.page = page   # type: ignore[attr-defined]
        yield point
        browser.close()
    canvas.state().lanes.pop(LANE, None)


def test_a_one_letter_alias_lights_the_participant_not_a_link(lit):
    got = lit("A")
    assert got and all("Agent (Claude Code)" in g for g in got), got


def test_an_arrow_is_reached_by_its_label(lit):
    got = lit("push: the turn + next command")
    assert any("messageText" in g and "push: the turn" in g for g in got), got
    assert any("messageLine" in g for g in got), "the arrow itself lights, not only its words"


def test_an_arrow_is_reached_by_part_of_its_label_or_a_slug(lit):
    assert any("push: the turn" in g for g in lit("push: the turn")), "a prefix of the label"
    assert any("push: the turn" in g for g in lit("push-the-turn")), "the label's slug"


def test_an_arrow_label_scoped_to_its_frame(lit):
    got = lit("loop:speech")
    assert any("messageText" in g and g.endswith("speech") for g in got), got
