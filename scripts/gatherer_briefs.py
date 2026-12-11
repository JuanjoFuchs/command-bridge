"""A brief between two agents, drawn in both repo-canvas tabs at the same moment: `sunflower` from the server's own
`brief` push, `sunflower ²` from the gatherer's `message` event.

JJ: "I see the Sunflower two working fine. I haven't seen the communications between agents though."

**What it proves.** On the real page (shell, UI frame, voice socket), with magnus leading dexter: one moment, two
sources. The server is briefed (`POST /brief`, from magnus to dexter) and, at once, a stand-in gatherer streams the
same note as a `message` event on its `/events`. Then:
- the `sunflower` tab's live line is magnus -> dexter, from the push;
- the `sunflower ²` tab's live line is magnus -> dexter, from the gatherer, through `/fleet/gatherer`'s follower;
- both canvases light the tree line between the two (pixels in the tree's stripe change);
- each tab draws only its own source: a brief with no message lights only `sunflower`, a message with no brief only
  `sunflower ²`;
- both lines are gone once WV_BRIEF_S has passed.
`briefs-both.png` (side by side, while both lines are live) is written to `--shots`.

**Real:** a `serve` on port 8799 (scratch COMMAND_BRIDGE_DIR and registry, token `probe`), the page in headless
Chromium. **Stand-in:** the gatherer, on an ephemeral port: `/entities` with the two sessions, `/events` streaming
what the harness sends. Never the live server on 8765, never the live gatherer on 8792.

    python scripts/gatherer_briefs.py [--python <venv python>] [--shots DIR]
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import browser_low

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT, TOKEN = 8799, "probe"
BASE = f"http://127.0.0.1:{PORT}"
MAGNUS, DEXTER = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
WV_BRIEF_S = 4

fails: list[str] = []


def check(ok, label: str, detail="") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail != "" else ""), flush=True)
    if not ok:
        fails.append(label)


class Gatherer:
    """The stand-in: `/entities` for the two sessions, and `/events` streaming whatever `send` is handed."""

    def __init__(self) -> None:
        self.q: queue.Queue[dict] = queue.Queue()
        self.seq = 100
        now = time.time()
        self.doc = {"schema": 1, "t": now, "seq": self.seq, "oldest": 1, "window_s": 86400, "agents": [
            self._entity(MAGNUS, "magnus", "D:\\w\\repo\\lead.md", now),
            self._entity(DEXTER, "dexter", "D:\\w\\repo\\worker.py", now)]}
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self):
                if self.path.startswith("/entities"):
                    body = json.dumps({**outer.doc, "t": time.time(), "seq": outer.seq}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/events"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    try:
                        while True:
                            try:
                                ev = outer.q.get(timeout=0.5)
                            except queue.Empty:
                                self.wfile.write(b": keep-alive\n\n")
                                self.wfile.flush()
                                continue
                            self.wfile.write(f"id: {ev['seq']}\ndata: {json.dumps(ev)}\n\n".encode())
                            self.wfile.flush()
                    except OSError:
                        return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):  # noqa: A002
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @staticmethod
    def _entity(sid, name, path, now):
        return {"id": sid, "harness": "claude-code", "name": name, "parent": None, "type": None, "desc": None,
                "started": now - 600, "ended": None, "state": "working", "since": now - 5, "open": False,
                "last": None, "commands": {}, "commits": 0, "last_commit": None,
                "files": {path: {"read": 2, "edit": 1, "write": 0, "t": now - 30, "chars": 400, "last_op": "edit"}}}

    def send(self, frm: str, to: str) -> None:
        self.seq += 1
        self.q.put({"seq": self.seq, "t": time.time(), "harness": "claude-code", "schema": 1, "agent": frm,
                    "name": None, "parent": None, "kind": "message", "from": frm, "to": [to], "channel": "note",
                    "chars": 40})


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(f"{BASE}{path}?token={TOKEN}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=10).read() or b"{}")


def open_tab(browser, mode):
    ctx = browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme="dark")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
    page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
    ui = next(f for f in page.frames if "/ui" in f.url)
    ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=60000)
    ui.click(f"#repolayout button[data-mode={mode}]")
    return ctx, page, ui, errors


LIVE = "() => window.__voiceTunnel.liveBriefs()"
TREE_PX = """() => { const c = document.getElementById('fleetcanvas'), w = Math.min(260, c.width);
  const d = c.getContext('2d').getImageData(0, 0, w, c.height).data; let s = 0;
  for (let i = 0; i < d.length; i += 4) s += d[i] * 3 + d[i + 1] * 5 + d[i + 2] * 7; return s; }"""


def until(fn, timeout_s: float) -> float | None:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if fn():
            return time.time() - t0
        time.sleep(0.1)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--shots", default="")
    args = ap.parse_args()
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            print(f"port {PORT} is taken: this harness needs it free")
            return 2
    g = Gatherer()
    sdir = tempfile.mkdtemp(prefix="command-bridge-briefs-")
    reg = os.path.join(sdir, "registry")
    os.makedirs(reg)
    for i, (lane, sid) in enumerate((("magnus", MAGNUS), ("dexter", DEXTER))):
        with open(os.path.join(reg, f"p{i}.json"), "w", encoding="utf-8") as fh:
            json.dump({"lane": lane, "pane": f"w1:p{i}", "harness": "claude-code", "session_id": sid,
                       "registered_at": "2026-11-04T09:00:00"}, fh)
    env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, COMMAND_BRIDGE_TTS="none",
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"),
               COMMAND_BRIDGE_FLEET_REGISTRY=reg, COMMAND_BRIDGE_GATHERER_URL=g.url)
    print(f"isolated server on :{PORT}, session dir {sdir}, stand-in gatherer {g.url}", flush=True)
    log = open(os.path.join(sdir, "serve.log"), "wb")
    server = subprocess.Popen([args.python, "-m", "command_bridge", "serve", "--port", str(PORT), "--token", TOKEN],
                              cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    print(f"server pid {server.pid}", flush=True)
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(f"{BASE}/health", timeout=2)
                break
            except Exception:  # noqa: BLE001 — not up yet
                time.sleep(0.5)
        for name in ("magnus", "dexter"):
            post("/lane", {"action": "add", "name": name})
        post("/liaison", {"on": True, "liaisons": {"magnus": ["dexter"]}})

        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            ctx_s, page_s, ui_s, err_s = open_tab(browser, "sunflower")
            ctx_g, page_g, ui_g, err_g = open_tab(browser, "gatherer")
            ui_g.wait_for_function("() => (window.__voiceTunnel.fleetActivity().gatherer || {}).seq > 0", timeout=20000)
            page_g.wait_for_timeout(2500)                  # a second poll: the page holds the stream's cursor
            px0 = (ui_s.evaluate(TREE_PX), ui_g.evaluate(TREE_PX))

            # --- one moment, two sources
            t0 = time.time()
            post("/brief", {"lane": "dexter", "from": "magnus", "text": "[from magnus] the harness's brief"})
            g.send(MAGNUS, DEXTER)
            want = [{"from": "magnus", "to": "dexter"}]
            ts = until(lambda: ui_s.evaluate(LIVE) == want, 3.5)
            tg = until(lambda: ui_g.evaluate(LIVE) == want, 3.5 - (time.time() - t0))
            check(ts is not None, "sunflower: the brief's line, from the server's push", f"{ts:.2f}s" if ts else "")
            check(tg is not None, "sunflower ²: the same line, from the gatherer's message",
                  f"{time.time() - t0:.2f}s after the brief" if tg is not None else "")
            both = ui_s.evaluate(LIVE) == want and ui_g.evaluate(LIVE) == want
            check(both, "both lines live at the same moment")
            page_s.wait_for_timeout(300)
            px1 = (ui_s.evaluate(TREE_PX), ui_g.evaluate(TREE_PX))
            check(px1[0] != px0[0] and px1[1] != px0[1], "both canvases light the tree line",
                  f"tree stripe sums {px0} -> {px1}")
            if args.shots and both:
                os.makedirs(args.shots, exist_ok=True)
                a, b = os.path.join(args.shots, "briefs-sunflower.png"), os.path.join(args.shots, "briefs-gatherer.png")
                page_s.screenshot(path=a)
                page_g.screenshot(path=b)
                try:
                    from PIL import Image
                    ia, ib = Image.open(a), Image.open(b)
                    out = Image.new("RGB", (ia.width + ib.width + 8, max(ia.height, ib.height)), (40, 40, 40))
                    out.paste(ia, (0, 0))
                    out.paste(ib, (ia.width + 8, 0))
                    out.save(os.path.join(args.shots, "briefs-both.png"))
                except ImportError:
                    pass
                print(f"      shots in {args.shots}", flush=True)
            gone = until(lambda: ui_s.evaluate(LIVE) == [] and ui_g.evaluate(LIVE) == [], WV_BRIEF_S + 3)
            check(gone is not None, "both lines are gone after their lifetime (WV_BRIEF_S)")

            # --- each tab draws only its own source
            post("/brief", {"lane": "dexter", "from": "magnus", "text": "[from magnus] a brief only"})
            check(until(lambda: ui_s.evaluate(LIVE) == want, 3) is not None, "a brief alone: sunflower draws it")
            check(ui_g.evaluate(LIVE) == [], "a brief alone: sunflower ² does not (it draws the gatherer's only)")
            until(lambda: ui_s.evaluate(LIVE) == [], WV_BRIEF_S + 2)
            g.send(MAGNUS, DEXTER)
            check(until(lambda: ui_g.evaluate(LIVE) == want, 3.5) is not None, "a message alone: sunflower ² draws it")
            check(ui_s.evaluate(LIVE) == [], "a message alone: sunflower does not")
            check(page_s.evaluate("() => window.cbShell.state.connected") and
                  page_g.evaluate("() => window.cbShell.state.connected"), "the voice socket stayed up in both")
            check(not err_s and not err_g, "no page errors", str((err_s + err_g)[:3]))
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        g.srv.shutdown()
    print("ALL PASS" if not fails else f"{len(fails)} FAILURES")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
