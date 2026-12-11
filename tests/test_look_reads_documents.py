"""`point --look` on a document lands at READING zoom, not at a whole-card overview too small to read.

JJ, looking at a ~80-line markdown handoff after `point --look`: "It's too small to
read and it's not making use of the full width available in the canvas. Why? I don't want you to trim
text. I want you to make full use of the available width." Then: "mainly with the line breaks."

`look` CONTAINED any frame whose whole-frame scale was at least READABLE (0.30), and only width-fitted
below that. A medium-long document contains at ~0.35-0.4 on a computer, so the camera zoomed out until
the whole card fitted vertically — a narrow column of 5px text with wide empty margins — and the
legibility gate, measured at the same scale, refused the agent's `say`. The contain/width-fit choice now
also asks whether contain would leave the frame's smallest text under the gate's floor; if so, it
width-fits and parks at the top (reading position), as for a long document. A tall board whose text is
still legible at contain keeps containing (the 2026-09-11 fix).

The seam is the real canvas page in a real browser, fed by the real watcher over the real SSE route on
an isolated port (never :8765), with the camera moved by the real `/point --look`. What is asserted is
what he sees — the card's on-screen box against the canvas's own box — and what the `say` gate decides
from the `/canvas/status` the page reported. Expected values come from the viewport geometry and the
gate's published floor, never from the page's fit code. Needs Chromium (Playwright) and the markdown
renderer the page loads from its CDN; skipped without either.
"""
from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from pathlib import Path

import pytest

from command_bridge import browser_low, cli, config
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas.watcher import SETTLE, Watcher
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

LANE = "_reads"
GUTTER = 80          # the margin `look` leaves around a focused frame
# A computer's canvas area: 1440x900 window, measured 1114 wide (850c4ad).
VIEW = {"width": 1114, "height": 800}


def handoff_doc() -> str:
    """~80 lines of a markdown handoff — headings, prose, bullets, a small table. Not trimmed."""
    lines = ["# Handoff: the monitor on the second machine", "",
             "Draft for approval. The reader runs it end to end and changes nothing else.", ""]
    for s in range(1, 6):
        lines += [f"## {s}. Step {s} of the handoff", "",
                  f"Step {s} explains what happens on the machine, why it happens in this order, and what "
                  "the reader should see on screen before moving on to the next step of the document.", ""]
        lines += [f"- Point {s}.{i}: a bullet that says one concrete thing about what to check here."
                  for i in range(1, 7)]
        lines += [""]
    lines += ["## Reference", "", "| Item | Where | Owner |", "|---|---|---|"]
    lines += [f"| Thing {i} | the folder for thing {i} | the reader |" for i in range(1, 7)]
    return "\n".join(lines) + "\n"


def tall_board() -> str:
    """A status board taller than wide whose text is LARGE: contained, it still reads well over 10px."""
    rows = "".join(f'<div style="line-height:60px">Row {i}: green</div>' for i in range(18))
    return f'<div style="width:520px;font-size:30px">{rows}</div>'


@pytest.fixture(scope="module")
def server_url():
    from aiohttp import web
    loop = asyncio.new_event_loop()
    started = threading.Event()
    port = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)   # never :8765 — his live server
        await site.start()
        port["n"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{port['n']}"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


class Board:
    def __init__(self, root: Path, page, base: str):
        self.root, self.page, self.base, self.t = root, page, base, 1.0
        self.watcher = Watcher(canvas.state().store, canvas._on_file_upsert, canvas._on_file_delete,
                               canvas._on_lane_shrunk)
        self.watcher.scan(0.0)

    def write(self, fid: str, text: str, ext: str) -> None:
        p = self.root / LANE / f"{fid}.{ext}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        self.watcher.scan(self.t)
        self.t += SETTLE + 0.01
        self.watcher.scan(self.t)
        self.t += 1.0

    def look(self, fid: str) -> None:
        code, body = canvas.apply("/point", {"selector": fid, "look": True, "lane": LANE})
        assert code == 200, body
        self.page.wait_for_timeout(2000)   # past the flight and the report beat

    def on_screen(self, fid: str) -> dict:
        """The card's box as he sees it, and the canvas's box — both read off the screen."""
        return self.page.evaluate(
            """(id) => { const c = document.querySelector(`[data-frame="${id}"]`);
                 const b = c.getBoundingClientRect(), v = document.getElementById('view').getBoundingClientRect();
                 return { left: b.left - v.left, top: b.top - v.top, width: b.width, height: b.height,
                          bottom: b.bottom - v.top, view_w: v.width, view_h: v.height }; }""", fid)

    def status(self) -> dict:
        with urllib.request.urlopen(f"{self.base}/canvas/status", timeout=10) as r:
            return json.loads(r.read())


@pytest.fixture
def board(server_url, tmp_path, monkeypatch):
    root = tmp_path / "reads.canvas"
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(root))
    st = canvas.state()
    for d in (st.lanes, st.look_held, st.point, st.geometry, st.viewport):
        d.pop(LANE, None)
    canvas.set_live(LANE)
    with pw.sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport=VIEW)
        b = Board(root, page, server_url)
        b.write("handoff", handoff_doc(), "md")
        b.write("board", tall_board(), "html")
        page.goto(f"{server_url}/canvas")
        if not page.evaluate("() => typeof marked !== 'undefined'"):
            browser.close()
            pytest.skip("markdown renderer (CDN) unavailable")
        page.wait_for_function(
            "() => ['handoff', 'board'].every(id => { const c = document.querySelector(`[data-frame=\"${id}\"]`);"
            " return c && c.offsetWidth > 0; })", timeout=20000)
        page.wait_for_timeout(3000)   # past the page's boot landing window
        yield b
        browser.close()
    canvas.set_live("main")
    for d in (st.lanes, st.look_held, st.point, st.geometry, st.viewport):
        d.pop(LANE, None)


def test_look_at_a_medium_document_uses_the_full_canvas_width(board):
    board.look("handoff")
    s = board.on_screen("handoff")
    room = s["view_w"] - GUTTER
    assert s["width"] >= room - 2, f"card spans {s['width']:.0f}px of the {room:.0f}px a look can fill"
    assert s["height"] > s["view_h"], "a document this long is read by panning, not shown whole"
    # Parked at the top (reading position): the card's top edge is on screen, within half a gutter.
    assert 0 <= s["top"] <= GUTTER / 2, f"parked at the top, top at {s['top']:.0f}px"


def test_say_after_look_at_a_medium_document_is_not_refused_as_too_small(board):
    board.look("handoff")
    status = board.status()
    frame = next(f for f in status["lanes"][LANE] if f["id"] == "handoff")
    assert frame["min_font_px"] >= config.CANVAS_READABLE_PX, frame
    assert cli._frame_gate(status, LANE) is None


def test_look_still_contains_a_tall_board_whose_text_is_legible_whole(board):
    """The 2026-09-11 fix: a board taller than wide shows WHOLE when its text reads at that zoom."""
    board.look("board")
    s = board.on_screen("board")
    assert s["top"] >= 0 and s["bottom"] <= s["view_h"] + 1, f"whole board on screen: {s}"
    assert s["width"] < s["view_w"] - GUTTER - 2, "contained, so height (not width) binds"
    status = board.status()
    frame = next(f for f in status["lanes"][LANE] if f["id"] == "board")
    assert frame["readable"] is True, {k: frame.get(k) for k in ("min_font_px", "fit_scale", "w", "h")}
