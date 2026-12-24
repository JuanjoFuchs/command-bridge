"""Two stills of his turn's second reading on the page: the transcript row and his bubble, each with "[or: ...]"
drawn as a marked aside. From the page's own mock mode (?mock=brackets, ?mock=brackets_folded), served from this
checkout's web folder by a static server of its own; never the live server, never a token.

usage: python scripts/bracket_stills.py <out-folder> [--port 8810]
  -> <out-folder>/brackets-transcript.png, <out-folder>/brackets-bubble.png (phone size, dark)

Run with the system python (it has playwright and psutil, like the other page harnesses).

A BUSY PORT FAILS LOUDLY. http.server's ThreadingHTTPServer sets allow_reuse_address, and on Windows SO_REUSEADDR
lets a second socket bind a port another listener already holds, silently; the scratch ports are shared. So the
server binds with reuse off and SO_EXCLUSIVEADDRUSE on, and a held port is an error before any browser starts.

HEADLESS CHROME RUNS BELOW NORMAL. It is his working machine: the browser launches through scripts/browser_low,
the one door every CB script uses, which keeps every browser process (the GPU process included) below normal.
"""
from __future__ import annotations

import argparse
import functools
import http.server
import pathlib
import socket
import sys
import threading

WEB = pathlib.Path(__file__).resolve().parent.parent / "command_bridge" / "web"
SHOTS = (("brackets", "brackets-transcript.png"), ("brackets_folded", "brackets-bubble.png"))


class ExclusiveServer(http.server.ThreadingHTTPServer):
    """A static server that refuses a port someone else holds, instead of sharing it."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self) -> None:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:                           # Windows: no other socket may bind this address
            self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
        super().server_bind()


SERVER_ROUTES = ("/canvas",)
"""What the mock page asks the voice server for beyond its own files: the canvas pane loads /canvas. A static rig has
no server, so these get an empty page: a 404 there drew a white "Error response 404" panel into the still. The page
is transparent in both schemes (a page with no color-scheme paints white inside a dark embedder)."""
EMPTY_CANVAS = (b'<!doctype html><meta name="color-scheme" content="dark light"><title>canvas</title>'
                b"<style>html,body{background:transparent}</style>")
SERVER_FEEDS = ("/events", "/history")
"""Server feeds the page polls and draws nothing from in mock mode: they stay 404 and are not counted as missing."""
MISSING: list[str] = []
"""Every other path the page asked for and the folder lacks: the run fails on any, rather than shoot a broken page."""


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 — the base class's own name
        pass

    def do_GET(self) -> None:  # noqa: N802 — the base class's own name
        path = self.path.split("?", 1)[0]
        if any(path == r or path.startswith(r + "/") for r in SERVER_ROUTES):
            body = EMPTY_CANVAS
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def send_error(self, code, message=None, explain=None) -> None:
        if code == 404 and self.path.split("?", 1)[0] not in SERVER_FEEDS:
            MISSING.append(self.path)
        super().send_error(code, message, explain)


def serve(port: int) -> ExclusiveServer:
    srv = ExclusiveServer(("127.0.0.1", port), functools.partial(QuietHandler, directory=str(WEB)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Two stills of his turn's second reading, from mock mode.")
    ap.add_argument("out", help="the folder the two PNGs go to")
    ap.add_argument("--port", type=int, default=8810, help="the static server's port (refused if held)")
    a = ap.parse_args(argv)
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    from playwright.sync_api import sync_playwright
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import browser_low
    srv = serve(a.port)
    try:
        with sync_playwright() as p:
            b = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            try:
                for name, file in SHOTS:
                    pg = b.new_page(viewport={"width": 390, "height": 844}, color_scheme="dark")
                    pg.goto(f"http://127.0.0.1:{a.port}/index.html?mock={name}")
                    pg.wait_for_selector(".row .text .alt", state="attached", timeout=20000)
                    pg.wait_for_timeout(1200)           # his bubbles fade at 8 s; the shot comes well before
                    asides = pg.eval_on_selector_all(".text .alt", "els => els.map(e => e.textContent)")
                    in_bubble = pg.eval_on_selector_all("#heardbubble .alt", "els => els.length")
                    pg.screenshot(path=str(out / file))
                    print(name, "asides:", asides, "in bubble:", in_bubble, flush=True)
                    pg.close()
            finally:
                b.close()
    finally:
        srv.shutdown()
        srv.server_close()
    if MISSING:
        print("FAILED: the page asked for files the rig does not serve:", sorted(set(MISSING)), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
