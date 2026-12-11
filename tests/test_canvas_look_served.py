"""A look sent after a tab was served, but before its stream connected, still lands.

2026-11-12, the media-look flake (3 reds in ~50 runs of test_canvas_media's look-after-switch test, each the
first run after another agent's): the page ran a replayed look only if it was newer than `looks.from`, and
`from` was the server's clock at the tab's FIRST `sync`. A look published between the page arriving and its
stream connecting was stamped before `from`, dropped as old, and the tab landed on the lane's latest note
instead of the frame the agent was talking about: a new tab, or a phone app relaunched, inside its
load-to-connect second. `from` is now the server's clock when the page was SERVED (`page.render`).

The other half of the rule stays: a look made before the page was served is not news to it, so a new tab
keeps its landing on the latest edit (2026-10-22).

The page runs in real Chromium against the real aiohttp canvas routes on a free port (as
test_canvas_media.py does). Its stream is held back in the page itself (`fetch` wrapped by an init script),
so the order is forced, not hoped for.
"""
from __future__ import annotations

import asyncio
import struct
import threading
import zlib

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

LANE = "_lookserved"
VIEW = {"width": 1280, "height": 800}
HOLD_STREAM_MS = 3000
# The page's /events fetch waits HOLD_STREAM_MS: the tab is served and running, its stream is not connected.
HOLD_STREAM = ("(() => { const f = window.fetch.bind(window);"
               " window.fetch = (u, o) => String(u).includes('/events')"
               f" ? new Promise(r => setTimeout(r, {HOLD_STREAM_MS})).then(() => f(u, o)) : f(u, o); }})();")
# The target card framed by `point --look` (margin 24, a wide short picture so the width-fit): CENTRED in the
# view and as wide as it, near enough. Centred, so the landing on a note beside it never passes for it.
FRAMED = """(id) => {
    if (typeof window.cbLookLeft !== 'function' || window.cbLookLeft() > 0) return false;
    const c = document.querySelector('[data-frame="' + id + '"]');
    if (!c) return false;
    const v = document.getElementById('view').getBoundingClientRect(), r = c.getBoundingClientRect();
    const dx = (r.left + r.width / 2) - (v.left + v.width / 2), dy = (r.top + r.height / 2) - (v.top + v.height / 2);
    return Math.abs(dx) < 12 && Math.abs(dy) < 12
        && r.width >= v.width * 0.9 && r.width <= v.width * 1.02; }"""
BOXES = """() => { const v = document.getElementById('view').getBoundingClientRect();
    const out = { view: [v.left, v.top, v.width, v.height], left: window.cbLookLeft && window.cbLookLeft() };
    for (const c of document.querySelectorAll('[data-frame]')) {
        const r = c.getBoundingClientRect(); out[c.dataset.frame] = [r.left, r.top, r.width, r.height]; }
    return out; }"""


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
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


@pytest.fixture
def board(monkeypatch, tmp_path):
    """A live lane: a wide picture `target` first, then three notes, so the lane's latest edit (where a new tab
    lands) is a note and never the target."""
    from command_bridge.canvas import folder as fs
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(tmp_path / "canvas"))
    d = canvas.state().store.lane_dir(LANE)
    d.mkdir(parents=True, exist_ok=True)
    (d / "target.png").write_bytes(_wide_png(3000, 400))
    code, body = canvas.apply("/frame", {"id": "target", "kind": "image", "lane": LANE, "file": "target.png",
                                         "content": f"/canvas/file/{LANE}/target.png?v=1"})
    assert code == 200, body
    for i in range(3):
        code, body = canvas.apply("/frame", {"id": f"note{i}", "kind": "markdown", "lane": LANE,
                                             "content": f"# note {i}\n\n" + "some words here. " * 20})
        assert code == 200, body
    # The live lane is the shared canvas's, and later files read it: put it back (mizar's triage, vela 10:26, item 8;
    # left as `_lookserved`, test_canvas_look_stamps's shared-canvas check went red behind this file in the suite).
    live_before = canvas.state().live
    canvas.set_live(LANE)
    yield LANE
    canvas.state().last_look.pop(LANE, None)
    canvas.state().lanes.pop(LANE, None)
    canvas.set_live(live_before)


def _wide_png(w: int, h: int) -> bytes:
    raw = b"".join(b"\x00" + bytes([40, 120, 200]) * w for _ in range(h))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _skew(seconds: int) -> str:
    """An init script putting the PAGE's clock `seconds` off the server's (mizar, 2026-11-12): `looks.from` and a
    look's `at` are both on the server's clock, so a stamp taken from the page's own clock fails here. BOTH of the
    page's wall clocks: `Date`, and `performance.timeOrigin` (+ `performance.now()`), which a Date-only shim let
    pass (mizar, 2026-11-12)."""
    return ("(() => { const D = Date, off = %d * 1000, real = D.now.bind(D);"
            " class S extends D { constructor(...a) { if (a.length) super(...a); else super(real() + off); } }"
            " S.now = () => real() + off; window.Date = S;"
            " const t0 = performance.timeOrigin + off;"
            " Object.defineProperty(performance, 'timeOrigin', { get: () => t0, configurable: true }); })();"
            % seconds)


def _browser(p):
    try:
        return browser_low.launch(p)
    except Exception as exc:  # noqa: BLE001
        no_chromium(exc)


@pytest.mark.parametrize("skew", [0, 30])   # a page clock AHEAD would drop a look sent just after serving
def test_a_look_sent_before_a_new_tab_connects_still_frames_its_card(base_url, board, skew):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        b = _browser(p)
        pg = b.new_page(viewport=VIEW)
        pg.add_init_script(_skew(skew))
        pg.add_init_script(HOLD_STREAM)
        pg.goto(base_url + "/canvas")          # served now; its stream connects HOLD_STREAM_MS from now
        code, body = canvas.apply("/point", {"selector": "target", "look": True, "lane": board})
        assert code == 200, body
        assert not pg.evaluate("() => !!document.querySelector('[data-frame]')"), \
            "the stream connected before the look was sent: the order this test is about did not happen"
        pg.wait_for_function("() => !!document.querySelector('[data-frame=\"note2\"]')",
                             timeout=HOLD_STREAM_MS + 10000)
        try:   # the state asserted below, waited for rather than slept on
            pg.wait_for_function(FRAMED, arg="target", timeout=10000)
        except Exception:  # noqa: BLE001 — the assertion reports what it saw
            pass
        pg.wait_for_timeout(300)             # and it stays there
        framed, got = pg.evaluate(FRAMED, "target"), pg.evaluate(BOXES)
        b.close()
    assert framed, got


@pytest.mark.parametrize("skew", [0, -30])  # a page clock BEHIND would take a look older than the page as news
def test_a_look_made_before_the_tab_was_served_is_not_news_to_it(base_url, board, skew):
    pw = pytest.importorskip("playwright.sync_api")
    code, body = canvas.apply("/point", {"selector": "target", "look": True, "lane": board})
    assert code == 200, body
    assert canvas.state().last_look.get(board), "no last look kept: the replay this test refuses is not there"
    with pw.sync_playwright() as p:
        b = _browser(p)
        pg = b.new_page(viewport=VIEW)
        pg.add_init_script(_skew(skew))
        pg.goto(base_url + "/canvas")          # served AFTER the look
        pg.wait_for_function("() => !!document.querySelector('[data-frame=\"note2\"]')", timeout=10000)
        # The landing on the latest edit happens (its card on screen) …
        pg.wait_for_function("""() => { const c = document.querySelector('[data-frame="note2"]');
            const v = document.getElementById('view').getBoundingClientRect(), r = c.getBoundingClientRect();
            return r.width > 0 && r.left < v.right && r.right > v.left && r.top < v.bottom && r.bottom > v.top; }""",
                             timeout=10000)
        pg.wait_for_timeout(1500)            # … and a replayed look, were it run, has had its time to move it
        framed, got = pg.evaluate(FRAMED, "target"), pg.evaluate(BOXES)
        b.close()
    assert not framed, got


def test_a_look_made_while_the_tab_was_away_lands_when_it_comes_back(base_url, board):
    """The ruling the served stamp must not break (JJ, his phone asleep: "You didn't focus the
    frame"): a look sent while his page was gone replays when it comes back, because the tab's `looks.from`,
    kept in sessionStorage, is from its FIRST load. The UI frame re-points the canvas on wake, which is a new
    load of the page in the same tab, so a stamp re-seeded on every load would call that look old (mizar)."""
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        b = _browser(p)
        pg = b.new_page(viewport=VIEW)
        pg.goto(base_url + "/canvas")
        pg.wait_for_function("() => !!document.querySelector('[data-frame=\"note2\"]')", timeout=10000)
        pg.wait_for_timeout(500)
        assert not pg.evaluate(FRAMED, "target"), "the first load already framed the target: nothing to prove"
        pg.goto("about:blank")              # away: no page, no stream, same tab (same sessionStorage)
        code, body = canvas.apply("/point", {"selector": "target", "look": True, "lane": board})
        assert code == 200, body
        pg.wait_for_timeout(1100)           # the page that comes back is served a clear second after the look
        pg.goto(base_url + "/canvas")       # back: a new load of the page, as the UI frame's re-point on wake
        pg.wait_for_function("() => !!document.querySelector('[data-frame=\"note2\"]')", timeout=10000)
        try:
            pg.wait_for_function(FRAMED, arg="target", timeout=10000)
        except Exception:  # noqa: BLE001 — the assertion reports what it saw
            pass
        pg.wait_for_timeout(300)
        framed, got = pg.evaluate(FRAMED, "target"), pg.evaluate(BOXES)
        b.close()
    assert framed, got


def test_the_canvas_page_is_never_cached(base_url, board):
    """It carries the server's clock at serving (SERVED_AT): a cached copy would carry an old one (mizar)."""
    import urllib.request
    with urllib.request.urlopen(base_url + "/canvas", timeout=10) as r:
        assert r.headers.get("Cache-Control") == "no-store", dict(r.headers)
        assert b"__SERVED_AT__" not in r.read()
