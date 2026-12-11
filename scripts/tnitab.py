"""The colony tab, in a real browser on an ISOLATED server: Tokens Not Included in a frame through `/tni/`.

**What it proves.** On the real page (shell, UI frame, voice socket): picking `colony` shows TNI's floors with no page
error; the sunflower and the tree still render; the frame is made once and KEPT (JJ: "Why does the
colony take so long to render? Initially, when I switched tabs."): leaving hides it and stops its drawing, coming back
takes under a second, and switching back and forth leaves exactly one frame and neither heap climbing; with TNI gone
the tab says so, the server stays quick and the voice socket stays up; when TNI returns the tab recovers by itself; on
a phone-sized page the frame fits.

**Real:** a `serve` on `--port` (8799) with a scratch COMMAND_BRIDGE_DIR and token `probe`, and TNI's real page.
**Stood in:** a relay where TNI stands, the only thing here that can make TNI "go away", and by default a SCRATCH TNI:
it serves a TNI checkout's built `web/` (`--tni-web`) itself, `/world` from a generated world fixture (`--tni-fixture`)
and a constant `/build`, so no TNI server and no gatherer run and none of his agents can reach a test shot (vela,
on glass-shots/ showing his real repos: "Rigs read generated data only"). It swallows `POST /frames` either way.
The LIVE TNI only by name, `--live-tni http://127.0.0.1:8790`, read-only through the relay; nothing else reaches it.

Needs a python with playwright; `--python` is the one that runs the server (a worktree has no venv). Never the live
server. Not safe to run beside another harness on 8799. Run `npm run build` in the TNI checkout first.

    python scripts/tnitab.py --tni-web <tni checkout>/web [--tni-fixture eleven-in-one-repo] [--python <venv python>]
                             [--shots DIR] [--port N] [--relay-port N] [--glass-only [--glass-cases desktop,phone]]
    python scripts/tnitab.py --live-tni http://127.0.0.1:8790 ...      # his real agents: shots stay local, never posted
"""
from __future__ import annotations

import argparse
import http.server
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import browser_low
import rig_bind

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT, TOKEN = 8799, "probe"
BASE = f"http://127.0.0.1:{PORT}"
CYCLES = 6
SCRATCH_BUILD = b"scratch"     # the scratch TNI's /build: constant, so its page never reloads itself


def tni_source(tni_web: str | None, fixture: str, live: str | None) -> dict:
    """Where the colony comes from: {"live": url} only when asked by name (`--live-tni`), else the scratch TNI over a
    built `web/` and one generated world, {"web", "world"}. Raises SystemExit with what to pass when it can't be either."""
    if live:
        return {"live": live.rstrip("/")}
    if not tni_web:
        raise SystemExit("no TNI to show: pass --tni-web <a TNI checkout>/web (built: npm run build) for the scratch TNI, "
                         "or --live-tni http://127.0.0.1:8790 to read his live one by name")
    if not os.path.isfile(os.path.join(tni_web, "app.js")):
        raise SystemExit(f"{tni_web} has no app.js: run `npm run build` in that TNI checkout first")
    path = os.path.join(tni_web, "fixtures", "world", f"{fixture}.json")
    with open(path, encoding="utf-8") as f:
        docs = json.load(f)
    doc = docs[0] if isinstance(docs, list) else docs
    return {"web": os.path.abspath(tni_web), "world": doc}
ENTRY_MS = 1000        # coming back to a kept frame: the click to TNI's first frame, measured inside the page

# Counts this frame's animation frames: hidden by display:none the count must stand still, shown it must move.
# `__cbFirst` is when the first one after a reset ran (epoch ms, comparable across the two documents).
RAF_COUNTER = """() => { if (!window.__cbRafs) { window.__cbRafs = 1;
  const t = () => { window.__cbRafs++; if (!window.__cbFirst) window.__cbFirst = performance.timeOrigin + performance.now();
    requestAnimationFrame(t); }; requestAnimationFrame(t); } return window.__cbRafs; }"""


def entry_ms(ui, f) -> int:
    """Click `colony` from inside the page and time it to TNI's first animation frame, both read in the page:
    the driver's own round trips (2 s of them, measured) are not his wait."""
    try:
        f.evaluate(RAF_COUNTER)
        f.evaluate("() => { window.__cbFirst = 0; }")
        ui.evaluate("""() => { window.__cbClickAt = performance.timeOrigin + performance.now();
          document.querySelector('#repolayout button[data-mode=colony]').click(); }""")
        f.wait_for_function("() => window.__cbFirst > 0 && window.__tni.snapshot().order.length > 0", timeout=30000)
        return round(f.evaluate("() => window.__cbFirst") - ui.evaluate("() => window.__cbClickAt"))
    except Exception:  # noqa: BLE001 — the frame loaded again under the measurement (its counter went with it)
        return 30000

fails: list[str] = []


def check(ok, label: str, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail != "" else ""), flush=True)
    if not ok:
        fails.append(label)


def polls(relay: Relay, secs: float) -> dict[str, int]:
    """What TNI's page asked of TNI over the next `secs`: its world (a /world poll, or a /world/stream opened, now that
    TNI pushes the world) and its /build check."""
    t0 = time.monotonic()
    time.sleep(secs)
    seen = [p for p, t in relay.gets if t >= t0]
    return {"/world": seen.count("/world") + seen.count("/world/stream"), "/build": seen.count("/build")}


def asked_since(relay: Relay, t0: float) -> dict[str, int]:
    """What TNI's page asked of TNI since `t0` (the moment the tab was shown). Pushed, a shown page opens its
    /world/stream ONCE and then holds it, so a window opened after it is drawing sees nothing new; count from the
    showing instead. (The "stops asking" checks keep their window: hidden, a new read in it is the fault.)"""
    seen = [p for p, t in relay.gets if t >= t0]
    return {"/world": seen.count("/world") + seen.count("/world/stream"), "/build": seen.count("/build")}


KEEPALIVE_S = 15.0     # TNI's own keepalive on /world/stream (src/server/push.ts KEEPALIVE_MS)


def world_event(now: float, doc: dict) -> bytes:
    """One /world/stream event as TNI's server writes it (src/server/push.ts worldEvent): the time where the world was made
    and the world, as one data line."""
    return f'data: {{"now":{json.dumps(now)},"world":{json.dumps(doc)}}}\n\n'.encode()


class Relay:
    """Stands where TNI stands; `stop()` is TNI going down, `start()` is it coming back, on the same port."""

    def __init__(self, source: dict, port: int = 0) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
            self.port = s.getsockname()[1]
        self.source = source      # tni_source(): {"live": url} or the scratch TNI's {"web", "world"}
        self.frames_posted: list[int] = []
        self.gets: list[tuple[str, float]] = []   # every GET TNI's page made: what a resting page must stop asking
        self.httpd = None
        self.busy_until = 0.0     # until then `/build` answers 500: a TNI that is up but struggling
        self.stopping = threading.Event()   # set by stop(): every open /world/stream ends

    def start(self) -> None:
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                relay.frames_posted.append(len(self.rfile.read(int(self.headers.get("Content-Length") or 0))))
                self.send_response(204)
                self.end_headers()

            def do_GET(self):
                relay.gets.append((self.path.split("?")[0], time.monotonic()))
                if self.path.split("?")[0] == "/world/stream":
                    relay.stream(self)
                    return
                if self.path.startswith("/build") and time.monotonic() < relay.busy_until:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                extra: dict[str, str] = {}
                if "live" in relay.source:
                    try:
                        with urllib.request.urlopen(relay.source["live"] + self.path, timeout=10) as r:
                            status, kind, cache, body = r.status, r.headers.get("Content-Type"), r.headers.get("Cache-Control"), r.read()
                            if r.headers.get("X-TNI-Now"):
                                extra["X-TNI-Now"] = r.headers["X-TNI-Now"]
                    except urllib.error.HTTPError as e:
                        status, kind, cache, body = e.code, "text/plain", None, b""
                else:
                    status, kind, cache, body, extra = relay.scratch(self.path)
                self.send_response(status)
                self.send_header("Content-Type", kind or "application/octet-stream")
                if cache:
                    self.send_header("Cache-Control", cache)
                for k, v in extra.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.stopping.clear()
        # a fixed --port: bound alone, so a port another rig holds is an error, never shared (rig_bind)
        self.httpd = rig_bind.ExclusiveServer(("127.0.0.1", self.port), Handler)
        self.httpd.daemon_threads = True   # an open stream's thread is never joined by server_close; `stopping` ends it
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stream(self, h: http.server.BaseHTTPRequestHandler) -> None:
        """GET /world/stream, as TNI's page now reads its world (pushed, not polled): the scratch TNI sends its generated
        world at once and then a keepalive every KEEPALIVE_S; the live TNI's stream passes through as it comes. It ends
        when the page closes it or the relay stops."""
        try:
            if "live" in self.source:
                req = urllib.request.Request(self.source["live"] + h.path, headers={"Accept": "text/event-stream"})
                with urllib.request.urlopen(req, timeout=KEEPALIVE_S * 2) as r:
                    h.send_response(r.status)
                    h.send_header("Content-Type", "text/event-stream")
                    h.send_header("Cache-Control", "no-store")
                    h.end_headers()
                    while not self.stopping.is_set():
                        piece = r.read1(65536)
                        if not piece:
                            break
                        h.wfile.write(piece)
                        h.wfile.flush()
                return
            doc = self.source["world"]
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Cache-Control", "no-store")
            h.end_headers()
            h.wfile.write(world_event(doc.get("t", 0), doc))
            h.wfile.flush()
            last = time.monotonic()
            while not self.stopping.wait(0.5):
                if time.monotonic() - last >= KEEPALIVE_S:
                    h.wfile.write(b": keepalive\n\n")
                    h.wfile.flush()
                    last = time.monotonic()
        except (OSError, urllib.error.URLError):
            pass   # the page closed it, or the live TNI went away: the page opens it again

    def scratch(self, path: str) -> tuple[int, str, str | None, bytes, dict[str, str]]:
        """The scratch TNI's answer to one GET: the generated world for /world (its own time as X-TNI-Now, as TNI
        sends), a constant /build, and the built page's files from `web/`; nothing outside `web/`."""
        p = path.split("?")[0]
        if p == "/world":
            doc = self.source["world"]
            return 200, "application/json", "no-store", json.dumps(doc).encode(), {"X-TNI-Now": str(doc.get("t", 0))}
        if p == "/build":
            return 200, "text/plain", "no-store", SCRATCH_BUILD, {}
        web = self.source["web"]
        f = os.path.abspath(os.path.join(web, urllib.request.url2pathname(p.lstrip("/")) or "index.html"))
        if os.path.isdir(f):
            f = os.path.join(f, "index.html")
        if not f.startswith(web + os.sep) or not os.path.isfile(f):
            return 404, "text/plain", None, b"", {}
        with open(f, "rb") as fh:
            return 200, mimetypes.guess_type(f)[0] or "application/octet-stream", None, fh.read(), {}

    def build_now(self) -> bytes:
        """What the source's /build says right now, asked of it directly (never through the relay, which can be busy)."""
        if "live" in self.source:
            return urllib.request.urlopen(self.source["live"] + "/build", timeout=5).read()
        return SCRATCH_BUILD

    def stop(self) -> None:
        self.stopping.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def tni_frame(page):
    return next((f for f in page.frames if "/tni/" in f.url), None)


def wait_for_floors(page, timeout_s=60):
    """TNI's own page reports what it drew; a frame that merely loaded proves nothing. Its cafeteria and bunks are
    always there, so only a floor beyond them came from `/state`: returns how many repo and command floors it drew."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        f = tni_frame(page)
        try:
            n = f and f.evaluate("""() => { const s = window.__tni && window.__tni.snapshot();
              return s ? s.order.filter((o) => o !== 'cafe' && o !== 'sleep').length : 0; }""")
            if n:
                return n
        except Exception:  # noqa: BLE001 — the frame reloaded under the call
            pass
        page.wait_for_timeout(250)
    return 0


def painted(ui) -> int:
    """How many pixels the fleet canvas actually drew."""
    return ui.evaluate("""() => { const c = document.getElementById('fleetcanvas');
      const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
      let n = 0; for (let i = 3; i < d.length; i += 4) if (d[i]) n++; return n; }""")


FOLD = """(want) => { const c = document.getElementById('collapse');
  const open = c && c.getAttribute('aria-expanded') !== 'false'; if (c && open !== want) c.click(); }"""

# what TNI says it was told and fitted, its avatar bar's box, and every drawn worker and name in screen px
UNDER_GLASS = """() => { const d = window.__tni.insetsDebug(), s = window.__tni.snapshot();
  const b = document.getElementById('roster'), r = b ? b.getBoundingClientRect() : null;
  return { insets: d.insets, clear: d.clear, W: d.W, H: d.H, narrow: d.clear.w / d.clear.h < 1.2,
           bar: r && r.height ? { top: r.top, bottom: r.bottom, left: r.left, right: r.right } : null,
           ys: s.workers.map((w) => w.y).concat(s.labels.map((l) => l.y + l.h / 2)) }; }"""


# every CB control on screen, outside the transcript, that lies over TNI's avatar bar (`bar`, the colony frame's own px,
# moved by the frame's offset) or over the bottom glass: the colony is the view, so nothing of CB's floats on its controls
# (vela, after the sunflower ²/tree/colony tabs were seen sitting on the bar)
CB_OVER_COLONY = """(bar) => {
  const W = innerWidth, H = innerHeight, g = window.__voiceTunnel.glassNow(), log = document.getElementById('log');
  const f = document.querySelector('#colony iframe').getBoundingClientRect();
  const zones = [];
  if (bar) zones.push(['the avatar bar', { left: f.left + bar.left, right: f.left + bar.right, top: f.top + bar.top, bottom: f.top + bar.bottom }]);
  if (g.bottom > 0) zones.push(['the bottom glass', { left: 0, right: W, top: H - g.bottom, bottom: H }]);
  const hits = [];
  for (const el of document.querySelectorAll('button, select, input, a[href], [role=button], [role=group], [role=switch]')) {
    if (log && log.contains(el)) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || getComputedStyle(el).visibility === 'hidden') continue;
    for (const [name, z] of zones)
      if (r.left < z.right && r.right > z.left && r.top < z.bottom && r.bottom > z.top)
        hits.push(`${el.id || el.getAttribute('aria-label') || el.textContent.trim().slice(0, 24)} over ${name}`);
  }
  return hits;
}"""


# the top bar's pieces, each as drawn: none may overlap another (the wordmark, centred on its own width, spilled over the
# power button and the tabs at 390 px once the tabs moved into the bar)
BAR_PIECES = """() => {
  const pick = (el) => { if (!el) return null; const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return r.width && r.height && cs.display !== 'none' && cs.visibility !== 'hidden' ? r : null; };
  const pieces = [['power', '#power'], ['session', '#sesspick'], ['wordmark', '#wordmark'], ['tabs', '#repolayout'],
                  ['controls', '#headctl #controls']]
    .map(([n, s]) => [n, pick(document.querySelector(s))]).filter(([, r]) => r);
  const hits = [];
  for (let i = 0; i < pieces.length; i++) for (let j = i + 1; j < pieces.length; j++) {
    const [a, p] = pieces[i], [b, q] = pieces[j];
    if (p.left < q.right - 0.5 && p.right > q.left + 0.5 && p.top < q.bottom - 0.5 && p.bottom > q.top + 0.5) hits.push(`${a} over ${b}`);
  }
  return { shown: pieces.map(([n]) => n), hits };
}"""


def under_glass(browser, w: int, h: int, name: str, shots: str, errors: list[str], phone: bool) -> None:
    """THE COLONY UNDER GLASS (JJ): the frame fills the page; Command Bridge's top bar, card strip and
    transcript float over it as glass, posted to TNI (`colonyInsets`), which fits its floors in what's left and stands
    its avatar bar just above the bottom glass. Transcript open and folded: TNI holds the very insets CB measures, the
    bar stays inside the clear width above the bottom glass, and on a narrow screen (the whole building fitted to the
    height) no floor's worker or name reaches down under the bar (vela: "the floors clearing the avatar bar")."""
    opts: dict = {"viewport": {"width": w, "height": h}, "color_scheme": "dark"}
    if phone:
        opts.update(has_touch=True, is_mobile=True)
    ctx = browser.new_context(**opts)
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
    page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
    ui = next(f for f in page.frames if "/ui" in f.url)
    ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=30000)
    ui.click("#repolayout button[data-mode=colony]")
    check(wait_for_floors(page) >= 1, f"{name}: TNI drew its floors")
    # (a scratch session has said nothing, and an empty transcript isn't shown at all, open or not: one line, so "open"
    # puts real glass over the colony; caught, the first run's open and folded read the same zero insets)
    ui.evaluate("() => window.__voiceTunnel.addRow('magnus', 'The colony fills the page; the bars are glass over it.', "
                "'claude', 9001, 'magnus')")
    for state, want_open in (("open", True), ("folded", False)):
        ui.evaluate(FOLD, want_open)
        page.wait_for_timeout(1200)    # the fold, the ResizeObserver's post, TNI's refit and a frame drawn
        g = ui.evaluate("() => window.__voiceTunnel.glassNow()")
        covers = g["bottom"] if phone else g["right"]
        check((covers > 0) == want_open, f"{name} {state}: the transcript is {state} over the colony", g)
        tf = tni_frame(page)
        assert tf, "the colony tab drew floors, so its frame is there"
        t = tf.evaluate(UNDER_GLASS)
        if shots:
            page.screenshot(path=os.path.join(shots, f"cb-tni-glass-{name}-{state}.png"))
        check(t["insets"] == g, f"{name} {state}: TNI holds the glass CB measures", {"cb": g, "tni": t["insets"]})
        bar = t["bar"]
        inside = bool(bar) and bar["bottom"] <= h - g["bottom"] + 1 and bar["left"] >= g["left"] - 1 and bar["right"] <= w - g["right"] + 1
        check(inside, f"{name} {state}: the avatar bar stands above the bottom glass, clear of the side glass", {"bar": bar, "glass": g})
        over = ui.evaluate(CB_OVER_COLONY, bar)
        check(not over, f"{name} {state}: no CB control lies over the avatar bar or the bottom glass", over)
        tabs = ui.evaluate("() => { const t = document.getElementById('repolayout').getBoundingClientRect(),"
                           " h = document.getElementById('head').getBoundingClientRect();"
                           " return { tabs: [Math.round(t.left), Math.round(t.top), Math.round(t.right), Math.round(t.bottom)],"
                           " head: [Math.round(h.left), Math.round(h.top), Math.round(h.right), Math.round(h.bottom)] }; }")
        t_, h_ = tabs["tabs"], tabs["head"]
        check(t_[2] > t_[0] and t_[0] >= h_[0] and t_[2] <= h_[2] and t_[1] >= h_[1] and t_[3] <= h_[3],
              f"{name} {state}: the sunflower ²/tree/colony tabs sit in the top bar", tabs)
        pieces = ui.evaluate(BAR_PIECES)
        check(not pieces["hits"] and "tabs" in pieces["shown"], f"{name} {state}: nothing in the top bar overlaps", pieces)
        if t["narrow"] and bar:
            low = max(t["ys"]) if t["ys"] else 0
            check(low <= bar["top"], f"{name} {state}: no floor reaches under the avatar bar",
                  {"lowest": round(low), "bar_top": round(bar["top"])})
    ctx.close()


GLASS_CASES = {"desktop": ((1849, 1103), False), "phone": ((411, 860), True), "phone390": ((390, 844), True)}

# THE APP'S PAGE (the owner: "I have always only used TNI from within Command Bridge", on his phone, in the Android app):
# the app loads the page with `native` (spec 032: its service owns the audio, `html.native` makes the room it has), its
# version and the path it took (spec 033 FR8, spec 034 FR7), and the primitives protocol it speaks (`prims`, its
# Primitives.PROTOCOL), in an Android WebView, whose user agent says `; wv)`. The app's own loadUrl line is the source:
# tests/test_tnitab_phone.py reads its parameter names from it, so a change in the app turns that test red here.
APP_PATH = "home"
ANDROID_WEBVIEW_UA = ("Mozilla/5.0 (Linux; Android 16; Pixel 8; wv) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Version/4.0 Chrome/138.0.0.0 Mobile Safari/537.36")
_APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "android", "app")
_APP_SRC = os.path.join(_APP, "src", "main", "java", "dev", "commandbridge", "companion")


def app_version() -> str:
    """The version the app reports (its build.gradle.kts `versionName`), as its page shows beside the title."""
    with open(os.path.join(_APP, "build.gradle.kts"), encoding="utf-8") as f:
        m = re.search(r'versionName = "([\d.]+)"', f.read())
    if not m:
        raise SystemExit("android/app/build.gradle.kts has no versionName: update tnitab's app case")
    return m.group(1)


APP_VERSION = app_version()


def prims_protocol() -> int:
    """The primitives protocol the app sends (Primitives.kt `const val PROTOCOL`)."""
    with open(os.path.join(_APP_SRC, "Primitives.kt"), encoding="utf-8") as f:
        m = re.search(r"const val PROTOCOL = (\d+)", f.read())
    if not m:
        raise SystemExit("Primitives.kt has no PROTOCOL: the app's page query changed; update tnitab's app case")
    return int(m.group(1))


def app_query(version: str = APP_VERSION, path: str = APP_PATH) -> str:
    """The query the Android app opens the page with, the token first as every page here takes it."""
    return f"?token={TOKEN}&native=1&app={version}&path={path}&prims={prims_protocol()}"


# (name, the page's query, the user agent or None for the browser's own, whether the page must read as the app's)
PHONE_CASES = [("phone", f"?token={TOKEN}", None, False), ("app", app_query(), ANDROID_WEBVIEW_UA, True)]


def phone(browser, case: tuple, shots: str, errors: list[str]) -> None:
    """The colony on a phone in portrait: TNI draws its floors in the frame, the frame fits, and coming back to it is quick
    and keeps it. The app's case also holds the page to the app's layout (`html.native`) and shoots a still to look at."""
    name, query, agent, native = case
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark", has_touch=True, is_mobile=True,
                              **({"user_agent": agent} if agent else {}))
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(f"{name}: {e}"))
    page.goto(f"{BASE}/{query}", wait_until="load")
    page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
    ui = next(f for f in page.frames if "/ui" in f.url)
    ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=30000)
    check(ui.evaluate("() => document.documentElement.classList.contains('native')") == native,
          f"{name}: the page reads as {'the app' if native else 'a browser'}'s")
    ui.tap("#repolayout button[data-mode=colony]")
    check(wait_for_floors(page) >= 1, f"{name}: TNI drew its floors")
    box = ui.evaluate("() => { const r = document.querySelector('#colony iframe').getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; }")
    check(box[0] >= 0 and box[0] + box[2] <= 390 and box[1] + box[3] <= 844 and box[3] > 200, f"{name}: the frame fits", box)
    pf = tni_frame(page)
    enter = []
    for _ in range(3):
        ui.tap("#repolayout button[data-mode=tree]")
        page.wait_for_timeout(500)
        enter.append(entry_ms(ui, pf))
    check(max(enter) < ENTRY_MS and tni_frame(page) is pf,
          f"{name}: coming back, click to TNI's first frame, under {ENTRY_MS} ms, same frame", f"{enter} ms")
    if shots:
        page.screenshot(path=os.path.join(shots, f"cb-tni-{name}.png"))
    ctx.close()


def glass_cases(browser, shots: str, errors: list[str], only: list[str] | None = None) -> None:
    """The colony under glass at his desktop, his phone, and the 390 the floors must clear the avatar bar at."""
    for name, ((w, h), phone) in GLASS_CASES.items():
        if not only or name in only:
            under_glass(browser, w, h, name, shots, errors, phone)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--shots", default="", help="write cb-tni-tab.png, cb-tni-down.png, cb-tni-phone.png and cb-tni-app.png here")
    ap.add_argument("--port", type=int, default=PORT, help="the isolated server's port (never the live 8765)")
    ap.add_argument("--relay-port", type=int, default=0, help="the relay's port (default: any free one)")
    ap.add_argument("--glass-only", action="store_true", help="only the colony under glass (desktop, phone, 390)")
    ap.add_argument("--glass-cases", default="", help=f"with --glass-only, a comma list of {','.join(GLASS_CASES)}")
    ap.add_argument("--tni-web", default=None, help="the scratch TNI: a TNI checkout's built web/ (the default source)")
    ap.add_argument("--tni-fixture", default="eleven-in-one-repo", help="the scratch TNI's generated world (web/fixtures/world)")
    ap.add_argument("--live-tni", default=None, help="his LIVE TNI by name, e.g. http://127.0.0.1:8790 (real agents in shots)")
    args = ap.parse_args()
    global BASE
    if args.port == 8765:
        print("refusing the live server's port 8765")
        return 2
    BASE = f"http://127.0.0.1:{args.port}"
    source = tni_source(args.tni_web, args.tni_fixture, args.live_tni)
    if "live" in source:
        print(f"LIVE TNI {source['live']}, by --live-tni: his real agents are in these shots; keep them local", flush=True)
        try:
            urllib.request.urlopen(source["live"] + "/build", timeout=3)
        except Exception as e:  # noqa: BLE001
            print(f"TNI isn't on {source['live']}: {e}")
            return 2
    else:
        print(f"scratch TNI: {source['web']}, world fixture {args.tni_fixture}", flush=True)

    relay = Relay(source, args.relay_port)
    relay.start()
    sdir = tempfile.mkdtemp(prefix="command-bridge-tnitab-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, COMMAND_BRIDGE_TTS="none",
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"),
               COMMAND_BRIDGE_TNI_URL=f"http://127.0.0.1:{relay.port}")
    print(f"isolated server on :{args.port}, session dir {sdir}, relay :{relay.port}", flush=True)
    log = open(os.path.join(sdir, "serve.log"), "wb")
    server = subprocess.Popen([args.python, "-m", "command_bridge", "serve", "--port", str(args.port), "--token", TOKEN],
                              cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(f"{BASE}/health", timeout=2)
                break
            except Exception:  # noqa: BLE001 — not up yet
                time.sleep(0.5)
        req = urllib.request.Request(f"{BASE}/lane?token={TOKEN}", data=b'{"action":"add","name":"magnus"}',
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)

        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader",
                                              "--enable-precise-memory-info", "--js-flags=--expose-gc"])
            errors: list[str] = []
            console: list[str] = []
            if args.glass_only:
                only = [c for c in args.glass_cases.split(",") if c]
                unknown = [c for c in only if c not in GLASS_CASES]
                if unknown:
                    print(f"unknown --glass-cases {unknown}; known: {list(GLASS_CASES)}")
                    return 2
                glass_cases(browser, args.shots, errors, only)
                browser.close()
                check(not errors, "no page errors in any frame", errors[:5])
                return summary()
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: console.append(m.text[:140]) if m.type == "error" else None)

            page.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
            page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
            ui = next(f for f in page.frames if "/ui" in f.url)
            ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=30000)
            check(tni_frame(page) is None, "no TNI frame until the tab is picked")

            # --- the tab
            t0 = time.monotonic()
            ui.click("#repolayout button[data-mode=colony]")
            floors = wait_for_floors(page)
            check(floors >= 1, "colony tab: TNI drew its floors in the real page", f"{floors} floors in {time.monotonic() - t0:.1f}s")
            check(ui.get_attribute("#repolayout button[data-mode=colony]", "aria-pressed") == "true", "colony tab: pressed")
            f = tni_frame(page)
            snap = f.evaluate("() => { const s = window.__tni.snapshot(); return { order: s.order, workers: s.workers.length }; }")
            check(snap["workers"] > 0, "colony tab: real workers", snap)
            box = ui.evaluate("() => { const r = document.querySelector('#colony iframe').getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; }")
            check(box[2] > 600 and box[3] > 500 and box[0] + box[2] <= 1440 and box[1] + box[3] <= 900, "colony tab: the frame fills the fit area", box)
            # (the cast ships in TNI's repo since 2d17972, read from ./cast/)
            cast = f.evaluate("() => fetch('./cast/roster.json').then(r => r.status)")
            check(cast == 200, "the cast's art resolves under /tni/", cast)
            for _ in range(60):            # TNI sends every 10 s
                if relay.frames_posted:
                    break
                page.wait_for_timeout(500)
            check(bool(relay.frames_posted) and max(relay.frames_posted) > 1000, "TNI's POST ./frames came through the proxy with its JPEG", list(relay.frames_posted[:3]))
            if args.shots:
                page.screenshot(path=os.path.join(args.shots, "cb-tni-tab.png"))

            # (the control for the two "stops asking" checks: shown, the relay does see it read its world, the stream
            # opened since the tab was shown included)
            asked = asked_since(relay, t0)
            check(asked["/world"] >= 1, "colony tab: shown, TNI polls /world through the relay", asked)

            # --- the other tabs on the real page: the frame stays, hidden, and draws nothing
            f.evaluate(RAF_COUNTER)
            ui.click("#repolayout button[data-mode=tree]")
            page.wait_for_timeout(300)
            kept = tni_frame(page)
            check(kept is f and ui.evaluate("() => !document.body.classList.contains('colony') && document.getElementById('colony').hidden"
                                            " && document.querySelectorAll('#colony iframe').length === 1"),
                  "leaving: the frame is kept, hidden")
            check(ui.evaluate("() => getComputedStyle(document.getElementById('fleetcanvas')).visibility") == "visible", "leaving: the fleet canvas is back")
            a = f.evaluate(RAF_COUNTER)
            page.wait_for_timeout(1500)
            b = f.evaluate(RAF_COUNTER)
            check(b - a <= 1, "leaving: the hidden frame draws nothing (its requestAnimationFrame stopped)", f"{b - a} frames in 1.5 s")
            asked = polls(relay, 2.0)
            check(asked["/world"] == 0 and asked["/build"] == 0, "leaving: the hidden frame stops asking TNI (its /world poll and /build check paused)", asked)

            # --- switching: one frame, kept, quick to come back to, and memory flat
            def heaps_now():
                ui.evaluate("() => { window.gc && window.gc(); }")
                fh = f.evaluate("() => { window.gc && window.gc(); return performance.memory.usedJSHeapSize; }")
                return ui.evaluate("() => performance.memory.usedJSHeapSize"), fh
            # The kept frame must never load again by itself: once in an early run it did, cause unknown. Every
            # navigation of it is recorded with TNI's build before and after (TNI reloads itself for a new build,
            # which is right), and one return happens while TNI answers `/build` with a 500, which is a busy TNI,
            # not a gone one.
            navs: list[str] = []
            page.on("framenavigated", lambda fr: navs.append(fr.url) if fr is f else None)
            build0 = relay.build_now()
            heaps, fheaps, enter, wall = [], [], [], []
            for i in range(CYCLES):
                if i == 2:
                    relay.busy_until = time.monotonic() + 3
                t0 = time.monotonic()
                enter.append(entry_ms(ui, f))
                wall.append(round(time.monotonic() - t0, 2))
                if i == 2:
                    page.wait_for_timeout(2500)    # what a reload on a 500 would have done, it does by now
                    if navs:                       # it did: let the new document boot before measuring on
                        wait_for_floors(page)
                ui.click("#repolayout button[data-mode=gatherer]")   # (sunflower ²: the old sunflower tab retired, c8d3f14)
                page.wait_for_timeout(500)
                u, fh = heaps_now()
                heaps.append(u)
                fheaps.append(fh)
            check(ui.evaluate("() => document.querySelectorAll('#colony iframe').length") == 1 and tni_frame(page) is f
                  and sum(1 for x in page.frames if "/tni/" in x.url) == 1,
                  f"{CYCLES} cycles: exactly one frame, the same one", f"{len(page.frames)} frames in the page")
            check(heaps[-1] < heaps[1] * 1.25, f"{CYCLES} cycles: the UI's heap isn't climbing", [h // 1048576 for h in heaps])
            check(fheaps[-1] < fheaps[1] * 1.25, f"{CYCLES} cycles: TNI's heap isn't climbing", [h // 1048576 for h in fheaps])
            rebuilt = relay.build_now() != build0
            check(not navs or rebuilt, f"{CYCLES} cycles: the kept frame never loaded again, a busy TNI included",
                  f"{len(navs)} navigations {navs[:3]}" + (" (TNI was rebuilt meanwhile)" if rebuilt else ""))
            check(max(enter) < ENTRY_MS, f"{CYCLES} cycles: coming back, click to TNI's first frame, under {ENTRY_MS} ms",
                  f"{enter} ms (the driver's wall clock, for comparison: {wall} s)")
            check(page.evaluate("() => window.cbShell.state.connected"), "voice socket stayed up through the switching")

            # --- TNI down
            relay.stop()
            ui.click("#repolayout button[data-mode=colony]")
            # the kept frame still shows TNI's last picture: coming back asks /tni/build and reloads it into the
            # page that says so, so read the text once that navigation lands
            text, end = "", time.monotonic() + 10
            while "isn't running" not in text and time.monotonic() < end:
                ui.wait_for_timeout(250)
                try:
                    text = tni_frame(page).evaluate("() => document.body.innerText")
                except Exception:  # noqa: BLE001 — the frame navigating under the call
                    text = ""
            check("Tokens Not Included isn't running" in text and "serve.ps1" in text, "down: the tab says so, with the command")
            times = []
            for _ in range(5):
                t0 = time.monotonic()
                urllib.request.urlopen(f"{BASE}/health", timeout=2)
                times.append(round((time.monotonic() - t0) * 1000))
            check(max(times) < 500, "down: the server stays quick", f"/health ms {times}")
            check(page.evaluate("() => window.cbShell.state.connected"), "down: the voice socket stays up")
            if args.shots:
                page.screenshot(path=os.path.join(args.shots, "cb-tni-down.png"))
            ui.click("#repolayout button[data-mode=tree]")
            page.wait_for_timeout(300)
            check(ui.evaluate("() => getComputedStyle(document.getElementById('fleetcanvas')).visibility") == "visible", "down: the tree tab is unaffected")
            ui.click("#repolayout button[data-mode=colony]")

            # --- and back, with nobody touching the page
            ui.wait_for_timeout(1000)
            relay.start()
            floors = wait_for_floors(page, 30)
            check(floors >= 1, "recovered by itself when TNI returned", f"{floors} floors")

            # --- TNI coming back while he's on another tab: the "isn't running" page turns into a NEW TNI
            # document behind his back, which never heard the pause sent when he left, so it is told on load
            # (from another tab: only coming back to the tab asks whether TNI is down and loads the page that says so)
            ui.click("#repolayout button[data-mode=tree]")
            page.wait_for_timeout(300)
            relay.stop()
            ui.click("#repolayout button[data-mode=colony]")
            text, end = "", time.monotonic() + 10
            while "isn't running" not in text and time.monotonic() < end:
                ui.wait_for_timeout(250)
                try:
                    text = tni_frame(page).evaluate("() => document.body.innerText")
                except Exception:  # noqa: BLE001 — the frame navigating under the call
                    text = ""
            check("isn't running" in text, "back while hidden: first the tab shows TNI is down")
            ui.click("#repolayout button[data-mode=tree]")
            page.wait_for_timeout(300)
            relay.start()
            booted, end = False, time.monotonic() + 30
            while not booted and time.monotonic() < end:
                ui.wait_for_timeout(500)
                try:
                    booted = bool(tni_frame(page).evaluate("() => !!(window.__tni && window.__tni.snapshot)"))
                except Exception:  # noqa: BLE001
                    booted = False
            page.wait_for_timeout(1500)    # past its boot's own first /world
            asked = polls(relay, 3.0)
            check(booted and asked["/world"] == 0 and asked["/build"] == 0,
                  "back while hidden: the new TNI document rests too (told to pause on load)", {"booted": booted, **asked})
            shown = time.monotonic()
            ui.click("#repolayout button[data-mode=colony]")
            woke = wait_for_floors(page, 30)
            asked = asked_since(relay, shown)
            check(woke >= 1 and asked["/world"] >= 1, "back while hidden: showing the tab wakes it, polling again", {"floors": woke, **asked})
            ui.click("#repolayout button[data-mode=gatherer]")
            ctx.close()

            # --- the sunflower and tree really paint: the fixture has repos, the scratch server doesn't
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"{BASE}/ui?mock=fleet&token={TOKEN}", wait_until="load")
            page.wait_for_timeout(1500)
            ui = page.main_frame
            # (the tree only: sunflower ², the one sunflower left since c8d3f14, draws from a gatherer a mock doesn't have)
            for mode in ("tree",):
                ui.click(f"#repolayout button[data-mode={mode}]")
                page.wait_for_timeout(800)
                n = painted(ui)
                check(n > 2000, f"{mode}: the canvas paints", f"{n} px")
            ctx.close()

            # --- a phone: the tunnel's page in a phone's browser, then the Android app's own page in its WebView
            for case in PHONE_CASES:
                phone(browser, case, args.shots, errors)

            glass_cases(browser, args.shots, errors)
            browser.close()

            check(not errors, "no page errors in any frame", errors[:5])
            print(f"      console errors (network, informational): {sorted(set(console))[:8]}", flush=True)
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()
    return summary()


def summary() -> int:
    print("\n" + (f"{len(fails)} FAILED: {fails}" if fails else "ALL PASS"), flush=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
