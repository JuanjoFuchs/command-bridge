"""The holds block leaves the real page on its beat (tests/test_page_holds.py has the pieces; this is the page).

Serves command_bridge/web statically and opens `?mock=fleet` (made-up lanes, no server, no model) in a headless
browser at low priority. The page's reports are off under webdriver, so the init script sets the test-only flag;
the /page/view POSTs are caught by the route and never leave the browser. The clock is Playwright's, so the 30 s
beat comes in a moment.
"""
import functools
import http.server
import json
import pathlib
import threading

import pytest

from command_bridge import browser_low
from command_bridge.server import FLEET_MOVING, PAGE_HOLDS_KEYS
from tests.no_chromium import no_chromium

WEB = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 — the base class's own parameter name
        pass


def test_the_beat_carries_the_holds_block_from_the_real_page():
    pw = pytest.importorskip("playwright.sync_api")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(WEB)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    posts: list[dict] = []
    try:
        with pw.sync_playwright() as p:
            try:
                browser = browser_low.launch(p)
            except Exception as exc:  # noqa: BLE001
                no_chromium(exc)
            pg = browser.new_page(viewport={"width": 1400, "height": 900})
            pg.add_init_script("window.__cbViewReportsTest = true;")

            def caught(route):
                try:
                    posts.append(json.loads(route.request.post_data or "{}"))
                except ValueError:
                    pass
                route.fulfill(status=200, content_type="application/json", body='{"ok": true}')
            pg.route("**/page/view**", caught)
            pg.clock.install()
            pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html?mock=fleet")
            pg.clock.run_for(2000)
            pg.wait_for_function("() => document.querySelectorAll('#orbs .laneorb').length > 0", timeout=30000)
            pg.clock.run_for(31000)
            pg.wait_for_timeout(300)
            by = pg.evaluate("() => window.__voiceTunnel && window.__voiceTunnel.fleetMovingBy || null")
            loops = pg.evaluate("() => window.__voiceTunnel && window.__voiceTunnel.rafBy || null")
            browser.close()
    finally:
        srv.shutdown()
    beats = [b for b in posts if b.get("beat")]
    assert beats, f"no beat among {len(posts)} reports"
    h = beats[-1]["holds"]
    assert sorted(h) == sorted([*PAGE_HOLDS_KEYS, "fleet_moving"])
    assert isinstance(h["canvases_page"], int) and isinstance(h["raf_page"], (int, float))
    assert h["canvases_colony"] is None and h["raf_colony"] is None, "the colony was never opened: not known"
    assert h["tni_canvases"] is None and h["tni_labels"] is None
    assert h["fleet_moving"] is None or h["fleet_moving"] in FLEET_MOVING
    assert loops, "the frame counts by loop reach diag"
    print("holds", json.dumps(h), "full-rate frames by reason", json.dumps(by), "frames by loop", json.dumps(loops))
