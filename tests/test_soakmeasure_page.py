"""The frame-time recorder records on a REAL page whose drawing happens inside an iframe (Command Bridge's shape: a shell
that draws nothing around the /ui frame that draws). Its first version passed in node and read 0 frames on the real
page, because it read the top window only; this runs it in a browser so that can't pass again.

A tiny made-up page, served from tmp_path, in headless Chromium at low priority: the top page asks for no frames, its
iframe runs a requestAnimationFrame loop. No server of ours, no data of his.
"""
import functools
import http.server
import pathlib
import sys
import threading

import pytest

from command_bridge import browser_low
from tests.no_chromium import no_chromium

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import soakmeasure as sm  # noqa: E402

TOP = '<!doctype html><title>top</title><iframe src="/inner.html?token=made-up-secret"></iframe>'
INNER = """<!doctype html><title>inner</title><script>
let n = 0; (function tick() { n++; if (n < 400) requestAnimationFrame(tick); })();
</script>"""


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 — the base class's own parameter name
        pass


def test_frames_drawn_inside_an_iframe_are_recorded_and_named_by_path(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    (tmp_path / "top.html").write_text(TOP, encoding="utf-8")
    (tmp_path / "inner.html").write_text(INNER, encoding="utf-8")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(tmp_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pw.sync_playwright() as p:
            try:
                browser = browser_low.launch(p)
            except Exception as exc:  # noqa: BLE001
                no_chromium(exc)
            ctx = browser.new_context()
            ctx.add_init_script(sm.FRAME_TIMES)
            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{srv.server_address[1]}/top.html")
            page.wait_for_timeout(1500)
            r = sm.read_frames(page)
            browser.close()
    finally:
        srv.shutdown()
    assert r["frame"] == "/inner.html" and r["frames"] > 20, r
    assert r["by_frame"]["/top.html"]["frames"] == 0
    assert r["p50_ms"] is not None and 5 < r["p50_ms"] < 100
    assert "made-up-secret" not in str(r)
