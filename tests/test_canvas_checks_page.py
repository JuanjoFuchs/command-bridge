"""The two canvas checks measured by a real page: too_tall and low_contrast as his browser sees them.

A BROWSER TEST (headless Chromium on an in-process server on an ephemeral port, never his live server): it waits
for the lead's slot like any other.

1. The very frame he called too tall, markdown with twelve pictures under headings
   (`tests/fixtures/product-gallery.md`, verbatim but for the pictures: same-size stand-ins, 1080, 900
   and 1000 px squares). It must refuse, though markdown is otherwise advice only: it is a gallery.
2. Text against what is behind it (he was shown black text over black), in both themes: a frame that sets its
   text colour and no background, SVG text over a filled shape, a mermaid diagram (labels in a foreignObject),
   and a color-mix() background, which Chrome reports as `color(srgb ...)`.
"""
from __future__ import annotations

import asyncio
import pathlib
import struct
import threading
import time
import zlib

import pytest

from command_bridge import browser_low, cli
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

LANE = "_canvaschecks"
VIEW = {"width": 1280, "height": 800}
FIXTURE = pathlib.Path(__file__).with_name("fixtures") / "product-gallery.md"
SIZES = {1: 1080, 2: 1080, 3: 900, 4: 900, **dict.fromkeys(range(5, 13), 1000)}

FRAMES = {
    # Sets its text colour and no background: reads on the light card, black on black on the dark one.
    "inked": ("html", '<div style="color:#111;font-size:18px"><p>Controller map</p><p>Left stick moves</p></div>'),
    # Dark text on a light rect, on a card of either theme: fine in both, judged against the rect.
    "boxed": ("svg", '<svg xmlns="http://www.w3.org/2000/svg" width="420" height="160">'
                     '<rect x="0" y="0" width="420" height="160" fill="#eef1f5"/>'
                     '<text x="20" y="80" font-size="20" fill="#2d3142">Node label on its box</text></svg>'),
    "diagram": ("mermaid", "flowchart LR\n  A[Read the frame] --> B[Measure its text]"),
    # A colour-mix background: Chrome computes it as color(srgb ...), which the page must still read.
    "mixed": ("html", '<div style="background:color-mix(in srgb, #ffffff 90%, #000000);color:#222;'
                      'font-size:18px;padding:12px">Mixed background</div>'),
}


def _png(w: int, h: int, rgb=(120, 90, 60)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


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
def board(monkeypatch, tmp_path):
    from command_bridge.canvas import folder as fs
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(tmp_path / "canvas"))
    d = canvas.state().store.lane_dir(LANE)
    d.mkdir(parents=True, exist_ok=True)
    for i, side in SIZES.items():
        (d / f"_gallery-{i:02d}.png").write_bytes(_png(side, side))
    code, body = canvas.apply("/frame", {"id": "gallery", "kind": "markdown", "lane": LANE,
                                         "content": FIXTURE.read_text(encoding="utf-8")})
    assert code == 200, body
    for fid, (kind, content) in FRAMES.items():
        code, body = canvas.apply("/frame", {"id": fid, "kind": kind, "lane": LANE, "content": content})
        assert code == 200, body
    live_before = canvas.state().live
    canvas.set_live(LANE)
    yield LANE
    canvas.state().lanes.pop(LANE, None)
    canvas.state().geometry.pop(LANE, None)
    canvas.set_live(live_before)


def _measured(scheme: str, base_url: str) -> dict:
    """Open the canvas in `scheme`, wait until the page has reported every frame with its pictures loaded and its
    text measured, and return the frames as `/canvas/status` projects them."""
    pw = pytest.importorskip("playwright.sync_api")
    canvas.state().geometry.pop(LANE, None)
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
            raise
        pg = b.new_page(viewport=VIEW, color_scheme=scheme)
        pg.goto(base_url + "/canvas")
        pg.wait_for_function("() => document.querySelectorAll('[data-frame]').length >= 5", timeout=20000)
        pg.wait_for_function("() => [...document.querySelectorAll('img')].every((i) => i.complete && i.naturalWidth)",
                             timeout=20000)
        geo = _settled(pg)
        b.close()
    return {fid: canvas._frame_view(LANE, fid) for fid in geo}


def _final(geo: dict) -> bool:
    """The page's reading of every frame, made after its pictures were in: every frame there, the gallery's picture
    share and each frame's contrast measured, and NO frame with pictures still loading. The DOM saying every picture
    is complete is not enough: the report the last load sets off reaches the server a moment later, and a reading
    taken before it is the earlier one, which the gate rightly answers with a wait."""
    return (all(f in geo for f in ["gallery", *FRAMES]) and bool(geo["gallery"].get("image_share"))
            and all("contrast" in geo[f] for f in FRAMES)
            and not any(g.get("pictures_loading") for g in geo.values()))


def _settled(pg) -> dict:
    """Poll the server's reading until it is final (`_final`), letting the page's requests through between looks."""
    deadline, geo = time.monotonic() + 20, {}
    while time.monotonic() < deadline:
        geo = dict(canvas.state().geometry.get(LANE) or {})
        if _final(geo):
            break
        pg.wait_for_timeout(250)
    return geo


def _gate(frames: dict, fid: str):
    st = {"clients": 1, "shown": {LANE: {"id": fid, "age_s": 1}}, "lanes": {LANE: list(frames.values())}}
    return cli._frame_gate(st, LANE, about=fid)


def test_a_product_gallery_is_too_tall_and_refused(base_url, board):
    frames = _measured("light", base_url)
    g = frames["gallery"]
    assert g["tall_x"] > 2.0, g
    assert g["image_share"] > 0.5, g
    got = _gate(frames, "gallery")
    assert got and got["reason"] == "too_tall", (g, got)


def test_the_gallery_shown_before_its_pictures_land_waits_then_refuses(base_url, board):
    """The fresh case: the first report comes before the pictures, when the frame is a few headings. Picture
    requests are held until that report is in, so the order is forced, not raced."""
    pw = pytest.importorskip("playwright.sync_api")
    canvas.state().geometry.pop(LANE, None)
    held = []
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
            raise
        pg = b.new_page(viewport=VIEW)
        pg.route("**/_gallery-*", lambda route: held.append(route))
        pg.goto(base_url + "/canvas")
        deadline, first = time.monotonic() + 20, None
        while time.monotonic() < deadline and first is None:
            pg.wait_for_timeout(250)
            g = (canvas.state().geometry.get(LANE) or {}).get("gallery")
            if g and g.get("pictures_loading"):
                first = dict(g)
        assert first, "the page never reported the gallery with pictures on their way"
        frames = {fid: canvas._frame_view(LANE, fid) for fid in canvas.state().geometry.get(LANE) or {}}
        assert _gate(frames, "gallery") == {"wait": True}
        for route in held:
            route.continue_()
        pg.route("**/_gallery-*", lambda route: route.continue_())
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            pg.wait_for_timeout(250)
            g = (canvas.state().geometry.get(LANE) or {}).get("gallery") or {}
            if not g.get("pictures_loading") and g.get("image_share"):
                break
        frames = {fid: canvas._frame_view(LANE, fid) for fid in canvas.state().geometry.get(LANE) or {}}
        b.close()
    got = _gate(frames, "gallery")
    assert got and got["reason"] == "too_tall", (frames["gallery"], got)


def test_the_reading_judged_is_the_one_made_after_the_pictures(base_url, board):
    """The race the first test lost under load, forced: the pictures are held until the page has reported them
    loading, and every report without pictures loading is held a while longer, as a busy machine delays it. The
    reading judged must still be the final one, and the gallery refused, never waited on."""
    import json
    pw = pytest.importorskip("playwright.sync_api")
    canvas.state().geometry.pop(LANE, None)
    held = []

    def late_final(route):
        try:
            frames = (json.loads(route.request.post_data or "{}").get("frames") or {})
        except ValueError:
            frames = {}
        g = frames.get("gallery") if isinstance(frames, dict) else None
        if g and not g.get("pictures_loading") and g.get("image_share"):
            time.sleep(1.5)                      # the final report, late
        route.continue_()

    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
            raise
        pg = b.new_page(viewport=VIEW)
        pg.route("**/_gallery-*", lambda route: held.append(route))
        pg.route("**/placed*", late_final)
        pg.goto(base_url + "/canvas")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            pg.wait_for_timeout(250)
            g = (canvas.state().geometry.get(LANE) or {}).get("gallery")
            if g and g.get("pictures_loading"):
                break
        assert (canvas.state().geometry.get(LANE) or {}).get("gallery", {}).get("pictures_loading"), \
            "the page never reported the gallery with pictures on their way"
        # Most of the pictures in, the last three still held: the page reports a frame that is already mostly
        # pictures with some still loading, the reading a slow machine is left holding.
        last = ("_gallery-10", "_gallery-11", "_gallery-12")
        for route in [r for r in held if not any(n in r.request.url for n in last)]:
            held.remove(route)
            route.continue_()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            pg.wait_for_timeout(250)
            g = (canvas.state().geometry.get(LANE) or {}).get("gallery") or {}
            if g.get("pictures_loading") and (g.get("image_share") or 0) > 0.5:
                break
        g = (canvas.state().geometry.get(LANE) or {}).get("gallery") or {}
        assert g.get("pictures_loading") and (g.get("image_share") or 0) > 0.5, g
        pg.unroute("**/_gallery-*")
        for route in held:
            route.continue_()
        pg.wait_for_function("() => [...document.querySelectorAll('img')].every((i) => i.complete && i.naturalWidth)",
                             timeout=20000)
        geo = _settled(pg)
        b.close()
    frames = {fid: canvas._frame_view(LANE, fid) for fid in geo}
    got = _gate(frames, "gallery")
    assert got and got.get("reason") == "too_tall", (frames.get("gallery"), got)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_text_contrast_as_his_page_shows_it(base_url, board, scheme):
    frames = _measured(scheme, base_url)
    inked = frames["inked"]["contrast"]
    if scheme == "dark":
        assert inked["ratio"] < 4.5, inked
        got = _gate(frames, "inked")
        assert got and got["reason"] == "low_contrast", got
    else:
        assert inked["ratio"] >= 4.5, inked
    for fid in ("boxed", "diagram", "mixed"):
        con = frames[fid]["contrast"]
        assert con["ratio"] is not None and con["ratio"] >= 4.5, (fid, con)
