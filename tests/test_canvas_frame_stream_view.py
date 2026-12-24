"""The canvas frame's stream carries its page's view, so the page's one answer to a camera move clears it.

Every UI page opens two canvas streams: the shell's, which carries the page's view, and its canvas frame's, which did
not; the page answers with its view, so the frame's stream was never cleared and every live page read as silent. A
real browser on an isolated canvas: a page of the canvas's own origin defines the shell's `cbViewStream`, embeds the
canvas as the shell does, and the server is asked which views its open streams carry.
"""
from __future__ import annotations

import time

import pytest

from command_bridge import browser_low
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium
from tests.test_canvas_media import base_url  # noqa: F401  (fixture)


def _views() -> list:
    with canvas._lock:
        return [getattr(q, "view", None) for q in canvas._live_subscribers(canvas.state())]


def test_the_canvas_frame_stream_names_its_page(base_url):  # noqa: F811
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        pg = b.new_page()
        pg.goto(base_url + "/canvas")                       # the canvas's origin, as the shell page shares it
        pg.wait_for_timeout(500)
        pg.evaluate("""() => {
          window.cbViewStream = () => 'view=pv-test-1&load=ld-1';
          const f = document.createElement('iframe');
          f.src = '/canvas?embed=1';
          document.body.appendChild(f);
        }""")
        end = time.time() + 15
        while time.time() < end and "pv-test-1" not in _views():
            time.sleep(0.2)
        seen = _views()
        b.close()
    assert "pv-test-1" in seen, f"the embedded canvas opened its stream without its page's view: {seen}"
