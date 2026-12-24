"""The UI page passes on the canvas's word about its media AND the browser's name for why, in its view report.

The canvas tells its page `cb-sound` with the error a refused player gave; the page keeps it and sends it on every
`/page/view` report, so `canvas_view.sound_error` says why. Serves command_bridge/web statically and opens
`?mock=fleet` (made-up lanes, no server, no model) in a headless browser; the /page/view POSTs are caught by the route
and never leave the browser. The word is posted from inside the page's canvas frame, so it comes from the canvas
window as the real one does.
"""
import functools
import http.server
import json
import pathlib
import threading

import pytest

from command_bridge import browser_low
from tests.no_chromium import no_chromium

WEB = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 — the base class's own parameter name
        pass


def _say(pg, word):
    pg.evaluate("""(w) => {
      const sc = document.getElementById('sharecanvas');
      sc.contentWindow.eval('parent.postMessage(' + JSON.stringify(Object.assign({type: 'cb-sound'}, w)) + ', "*")');
    }""", word)
    pg.wait_for_timeout(400)


def test_the_page_sends_on_why_its_canvas_sound_was_refused_and_drops_it_once_fine():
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
            pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html?mock=fleet")
            pg.wait_for_function("() => document.getElementById('sharecanvas')", timeout=30000)
            pg.wait_for_timeout(1000)
            _say(pg, {"sound": "refused", "error": "AbortError"})
            refused = [b for b in posts if b.get("sound") == "refused"]
            _say(pg, {"sound": None})
            after = posts[-1] if posts else {}
            browser.close()
    finally:
        srv.shutdown()
    assert refused and refused[-1].get("sound_error") == "AbortError", f"no report carried why: {posts[-3:]}"
    assert after.get("sound") is None and after.get("sound_error") is None, after
