"""An open canvas that says "Nothing drawn yet" while frames exist — does the page tell the truth, and heal?

JJ: "So the canvas is open, but it says nothing drawn yet." · "No frames are
showing at all." · "So I just refreshed Command Bridge and now the canvas loads."

Drives the REAL page (shell -> /ui -> /canvas iframe) in headless Chromium through what his page went
through, on an isolated server behind a small relay that can throttle, freeze, cut or refuse an event stream
and hold a library's connection unanswered. A context route breaks a vendored library file.

    B    baseline: 3 streams, the lane draws, nothing asked of the internet, source never flashed on a healthy load
    C1   a library missing, corrupt or truly stalled: frames appear anyway, the stream opens, inspect answers. No
         library failure reads as the agent's error. Back, frames draw properly in the same document, a broken
         diagram on a hidden lane gets its verdict, and a point sent meanwhile lights up
    C2   "Nothing drawn yet" only on a lane with no frames: never while loading, mid lane-switch or opened mid-load;
         a lane that really is empty, or was just emptied, does say it
    C3   the same recovery over a server restart (the live lane survives it) and a pushed reload
    C4   a failed or lost load retries and says so: the canvas's own /events refused, its stream cut, its script
         crashing on load or in `sync`. The watchdog stops, and says so, with sessionStorage denied too
    C5   audio untouched: the shell and the UI frame never navigate and the voice socket stays up. Its
         detector is run against a real shell reload, which must fail it
    C6   rates: an idle page never reopens or reloads; a frozen connection is found and recovers; a stream frozen
         for good, or refused for good, backs off; a slow frame is progress, not a stall
    C7   a chart fed through `chart --rows` has its bars on every fresh load, on a hidden lane and after a reconnect
    C8   healing needs no reconnect: a library missing, or one hung, then served, and its frames draw within seconds
         on a page whose one canvas stream was never reopened

ISOLATED: its own COMMAND_BRIDGE_DIR, server on 8797, relay on 8798, token `probe`. Never 8765.

    <repo>/venv/Scripts/python scripts/canvasempty.py [--only C1,C4] [--session-dir <scratch COPY>] [--shots DIR]

`--session-dir` runs against a prepared scratch copy (his full frame count, with expiry off) instead of seeded
frames; it refuses the live sessions folder, and needs a `magnus` lane holding frames. C6's slow frame is seeded only.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import browser_low
import harness_voice

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "bin", "command-bridge-run.py")
PORT, RELAY_PORT, TOKEN = 8797, 8798, "probe"
BASE = f"http://127.0.0.1:{PORT}"
PAGE = f"http://127.0.0.1:{RELAY_PORT}/?token={TOKEN}"
LANE = "magnus"            # the live lane
OTHER = "vela"             # a lane holding frames, to switch to mid-load
QUIET = "quiet"            # a lane that really has none
HIDDEN = "hiddenlane"      # a lane never on screen, holding a diagram that does not parse
LIE = "Nothing drawn"
THROTTLE = 90_000          # bytes/s on an event stream, so a replay takes seconds and can be interrupted
HEAL_S = 45                # how long a page gets to draw on its own
STALL_S = 45               # page.py STREAM_STALL_MS: a stream silent this long is reopened
LIB_GLOB = "**/vendor/*/*"             # every vendored library file; d3, the UI frame's, sits directly in vendor/
LIB_REQUEST = re.compile(rb"GET /vendor/[^/ ]+/")
GARBAGE = {
    "missing": {"status": 404, "body": ""},
    "garbage": {"status": 200, "content_type": "text/javascript", "body": "<<< this is not javascript ((("},
    "throws": {"status": 200, "content_type": "text/javascript", "body": 'throw new Error("a corrupt library");'},
    # Defines every name a healthy file would, and every call on it throws: the worst kind of corrupt.
    "impostor": {"status": 200, "content_type": "text/javascript",
                 "body": "window.mermaid={};window.marked={};window.hljs={};window.vega={};window.vegaLite={};"
                         'window.vegaEmbed=function(){throw new Error("corrupt")};'},
}

sys.path.insert(0, ROOT)
from command_bridge.config import DEFAULT_SESSION  # noqa: E402

fails: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail else ""), flush=True)
    if not ok:
        fails.append(label)


class Relay:
    """Between the page and the server, on raw sockets, because a browser route cannot stream SSE and an
    event stream is what's under test. It reads each request's first line and Referer, and tells the three event
    streams apart by the document that opened them, so the canvas's can fail alone: the UI frame re-points the
    iframe when its own stream recovers, which would hide whether the canvas recovers by itself."""

    def __init__(self, port: int, upstream: int) -> None:
        self.upstream = upstream
        self.upstream_failures = 0
        self.streams: dict[socket.socket, str] = {}
        self.frozen: set[socket.socket] = set()
        self.opens: list[tuple[float, str]] = []   # (when, kind) of every event stream asked for, answered or not
        self.lock = threading.Lock()
        self.reset()
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", port))
        self.srv.listen(128)
        threading.Thread(target=self._accept, daemon=True).start()

    def reset(self) -> None:
        self.refuse_canvas = False      # answer the canvas's /events 503
        self.hold_canvas = False        # never answer a new canvas /events: a truly hung connection
        self.hold_libs: bool | str = False   # never answer a library request: all of them, or those naming this
        self.delay_libs = 0.0           # answer library requests this late
        self.throttle = 0               # bytes/s on every event stream
        self.throttle_canvas = 0        # bytes/s on the canvas's alone

    def cut(self, kind: str | None = None) -> int:
        with self.lock:
            live = [s for s, k in self.streams.items() if kind is None or k == kind]
        for s in live:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return len(live)

    def freeze(self, kind: str = "canvas") -> int:
        """The connections open now stop passing bytes and stay open, exactly as a hung one does."""
        with self.lock:
            live = [s for s, k in self.streams.items() if k == kind]
            self.frozen.update(live)
        return len(live)

    def count(self, kind: str | None = None) -> int:
        with self.lock:
            return sum(1 for k in self.streams.values() if kind is None or k == kind)

    def opened(self, kind: str = "canvas", since: float = 0) -> int:
        with self.lock:
            return sum(1 for t, k in self.opens if k == kind and t >= since)

    def _accept(self) -> None:
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:      # a browser gave up on a connection first (WinError 64): the listener is fine
                time.sleep(0.05)
                continue
            threading.Thread(target=self._conn, args=(c,), daemon=True).start()

    @staticmethod
    def _kind(request: bytes) -> str:
        m = re.search(rb"(?im)^referer: \S+?://[^/]+(/[^\s?]*)", request)
        path = m.group(1) if m else b"/"
        return "canvas" if path.startswith(b"/canvas") else "ui" if path.startswith(b"/ui") else "shell"

    def _conn(self, c: socket.socket) -> None:
        """Connects upstream only when a request arrives. Chrome preconnects idle sockets and drops them, and passing
        that on would abort a connection the server has not accepted yet: on Windows that is WinError 64, on which
        asyncio's proactor closes the LISTENER for good (proactor_events.py `sock.close()`). A real server bug, but
        not this harness's subject, and it would kill the server under test."""
        up = None
        state: dict[str, Any] = {"kind": None}

        def down(up: socket.socket) -> None:
            try:
                while True:
                    data = up.recv(16384)
                    if not data:
                        break
                    while c in self.frozen:
                        time.sleep(0.1)
                    kind = state["kind"]
                    rate = self.throttle if kind else 0
                    if kind == "canvas" and self.throttle_canvas:
                        rate = self.throttle_canvas
                    if rate:
                        time.sleep(len(data) / rate)
                    c.sendall(data)
            except OSError:
                pass
            self._close(c, up)

        try:
            while True:
                data = c.recv(65536)
                if not data:
                    break
                if data.startswith(b"GET /events"):
                    kind = self._kind(data)
                    with self.lock:
                        self.opens.append((time.monotonic(), kind))
                    if kind == "canvas" and self.refuse_canvas:
                        c.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        break
                    if kind == "canvas" and self.hold_canvas:
                        c.recv(65536)      # hold it open, answering nothing, until the browser lets go
                        break
                    state["kind"] = kind
                    with self.lock:
                        self.streams[c] = kind
                elif LIB_REQUEST.match(data):
                    held = self.hold_libs
                    if held is True or (held and held.encode() in data.split(b"\r\n", 1)[0]):
                        c.recv(65536)      # the same, for a library
                        break
                    if self.delay_libs:
                        time.sleep(self.delay_libs)
                if up is None:
                    try:
                        up = socket.create_connection(("127.0.0.1", self.upstream), timeout=5)
                    except OSError:
                        self.upstream_failures += 1
                        break
                    up.settimeout(None)
                    threading.Thread(target=down, args=(up,), daemon=True).start()
                up.sendall(data)
        except OSError:
            pass
        self._close(c, up)

    def _close(self, c: socket.socket, up: socket.socket | None) -> None:
        with self.lock:
            self.streams.pop(c, None)
            self.frozen.discard(c)
        for s in (c, up):
            if s is None:
                continue
            try:
                s.close()
            except OSError:
                pass


# Runs in every document. In the canvas it records each change of what #empty claims, and whether a frame ever showed
# its source, into the TOP window so the record outlives an iframe reload. Nothing here touches the page.
SAMPLER = """(() => {
  if (location.pathname !== "/canvas") return;
  const top_ = window.top; top_.__claims = top_.__claims || []; top_.__notes = top_.__notes || 0;
  let last = null;
  const tick = () => {
    if (document.querySelector(".libnote")) top_.__notes += 1;
    const e = document.getElementById("empty");
    if (!e) return;
    const shown = getComputedStyle(e).display !== "none";
    const text = shown ? e.textContent.trim() : "";
    const lane = [...document.querySelectorAll(".canvas")].find(c => c.style.display !== "none");
    const key = text + "|" + (lane ? lane.dataset.lane : "");
    if (key === last) return;
    last = key;
    top_.__claims.push({ text, lane: lane ? lane.dataset.lane : null,
                         cards: lane ? lane.querySelectorAll(".card").length : 0 });
  };
  new MutationObserver(tick).observe(document, { subtree: true, childList: true, attributes: true,
                                                 characterData: true });
})();"""

STATE = """() => {
  const e = document.getElementById("empty");
  const lane = [...document.querySelectorAll(".canvas")].find(c => c.style.display !== "none");
  const shown = e && getComputedStyle(e).display !== "none";
  return { text: shown ? e.textContent.trim() : "", lane: lane ? lane.dataset.lane : null,
           cards: lane ? lane.querySelectorAll(".card").length : 0,
           total: document.querySelectorAll(".card").length };
}"""

CARD = """(id) => {
  const c = [...document.querySelectorAll(".card")].find(c => c.dataset.frame === id);
  if (!c) return null;
  return { h1: !!c.querySelector("h1"), svg: !!c.querySelector("svg"), note: !!c.querySelector(".libnote"),
           bars: c.querySelectorAll(".vega-embed svg .mark-rect path").length,
           pointed: !!(c.querySelector("[data-cb-pointed]") || document.querySelector(".halo")) };
}"""

STORAGE_DENIED = """if (location.pathname === "/canvas") Object.defineProperty(window, "sessionStorage",
  { get() { throw new DOMException("denied", "SecurityError"); } });"""


def http(path: str, body: dict | None = None, base: str = BASE) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"{base}{path}", data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def seed(sdir: str) -> None:
    """Lanes in the shape of his board: the live lane is not first or last, and frames carry some weight."""
    root = os.path.join(sdir, f"{DEFAULT_SESSION}.canvas")
    padding = "A line of prose, so a frame weighs what a real one does. " * 40
    for lane, n in (("atlas", 60), (LANE, 40), ("rigel", 60), (OTHER, 120)):
        folder = os.path.join(root, lane)
        os.makedirs(folder)
        for i in range(n):
            with open(os.path.join(folder, f"f{i:03d}.md"), "w", encoding="utf-8") as f:
                f.write(f"# {lane} {i}\n\n{padding}\n")
    with open(os.path.join(root, LANE, "canary-md.md"), "w", encoding="utf-8") as f:
        f.write("# canary heading\n\nBody.\n")
    with open(os.path.join(root, LANE, "canary-mm.mmd"), "w", encoding="utf-8") as f:
        f.write("flowchart LR\n  alphanode[Alpha] --> betanode[Beta]\n")
    os.makedirs(os.path.join(root, HIDDEN))
    with open(os.path.join(root, HIDDEN, "broken.mmd"), "w", encoding="utf-8") as f:
        f.write("flowchart LR\n  a[[[ --> this does not parse ((\n")


class Harness:
    def __init__(self, sdir: str, shots: str, seeded: bool) -> None:
        self.sdir, self.shots, self.seeded = sdir, shots, seeded
        self.env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, **harness_voice.env(),
                        COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"))
        if not seeded:
            self.env["COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H"] = "0"    # his whole board, whatever its age
        self.server: subprocess.Popen | None = None
        self.relay = Relay(RELAY_PORT, PORT)
        self.browser: Any = None

    def cli(self, *a: str) -> str:
        return subprocess.run([sys.executable, RUN, *a], capture_output=True, text=True, env=self.env).stdout

    def start(self, first: bool = False) -> None:
        log = open(os.path.join(self.sdir, "serve.log"), "ab")
        for attempt in range(40):     # another repo's commit hook borrows this port for a moment: wait it out
            self.server = subprocess.Popen([sys.executable, RUN, "serve", "--port", str(PORT), "--token", TOKEN],
                                           stdout=log, stderr=subprocess.STDOUT, env=self.env)
            for _ in range(240):
                if self.server.poll() is not None:
                    break
                try:
                    urllib.request.urlopen(f"{BASE}/health", timeout=2)
                    break
                except Exception:  # noqa: BLE001 — not up yet
                    time.sleep(0.5)
            if self.server.poll() is None:
                break
            print(f"INFO  the server exited on start (attempt {attempt + 1}): is {PORT} taken? Waiting.", flush=True)
            time.sleep(15)
        else:
            raise RuntimeError(f"the isolated server never came up: see {self.sdir}/serve.log")
        if first:     # the way an agent joins. A restart does none of this: what it keeps is under test
            for lane in (LANE, OTHER, QUIET, HIDDEN):
                self.cli("lane", "add", lane)
            self.live(LANE)

    def stop(self) -> None:
        self.cli("stop")
        if self.server:
            try:
                self.server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.server.kill()    # the pid this harness started, nothing else
            self.server = None

    def live(self, lane: str) -> None:
        self.cli("lane", "switch", lane)

    def live_lane(self) -> str:
        return http("/canvas/status")[1].get("live_lane", "")

    def frame_status(self, lane: str, fid: str) -> dict:
        for f in http("/canvas/status")[1].get("lanes", {}).get(lane, []):
            if f.get("id") == fid:
                return f
        return {}

    def trouble(self) -> list[dict]:
        path = os.path.join(self.sdir, f"{DEFAULT_SESSION}.timing.jsonl")
        rows = []
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "canvas_page_trouble" in line:
                    rows.append(json.loads(line))
        return rows

    def open(self, wait: str = "commit", doc=None, show: bool = True, page_url: str = PAGE, libs: str = "pass",
             init: str = ""):
        """A page, with the canvas open as his was (`show=False` leaves it closed). `libs` breaks the library files:
        see GARBAGE. Returns (ctx, page)."""
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        ctx.add_init_script(SAMPLER)
        if init:
            ctx.add_init_script(init)
        self.set_libs(ctx, libs)
        if doc:
            ctx.route("**/canvas?embed*", doc)
        page = ctx.new_page()
        page.navs = {"shell": 0, "ui": 0}
        page.sockets = []
        page.external = []
        page.docs = []
        page.doc_times = []
        page.stream_asks = []

        def nav(frame):
            if frame == page.main_frame:
                page.navs["shell"] += 1
            elif "/ui" in frame.url and "/canvas" not in frame.url:
                page.navs["ui"] += 1

        def request(r):
            if not r.url.startswith(("http://127.0.0.1", "blob:http://127.0.0.1", "data:")):
                page.external.append(r.url)
            if "/canvas?embed" in r.url:
                page.docs.append(r.url.split("/canvas")[1])
                page.doc_times.append(time.monotonic())
            try:
                if "/events" in r.url and "/canvas" in r.frame.url:
                    page.stream_asks.append(time.monotonic())
            except Exception:  # noqa: BLE001 — a frame already gone
                pass

        page.on("framenavigated", nav)
        page.on("websocket", lambda ws: page.sockets.append(ws))
        page.on("request", request)
        page.goto(page_url, wait_until=wait)
        page.shown = False
        if show:
            self.show(page)
        return ctx, page

    @staticmethod
    def show(page) -> None:
        """The canvas on screen, by the classes that show it as sunflower2.py does: `canvas open` acts only when
        the page's own idea of the live lane agrees, and a headless page with no fleet has none."""
        for _ in range(120):
            ui = next((f for f in page.frames if "/ui" in f.url and "/canvas" not in f.url), None)
            if ui:
                try:
                    if ui.evaluate("() => { if (!document.body) return false;"
                                   " document.body.classList.add('sharing', 'canvasopen'); return true; }"):
                        page.shown = True
                        return
                except Exception:  # noqa: BLE001 — mid-navigation
                    pass
            page.wait_for_timeout(100)
        raise RuntimeError("the UI frame never came up")

    @staticmethod
    def set_libs(ctx, mode: str, only: str = "") -> None:
        ctx.unroute(LIB_GLOB)
        if mode != "pass":
            reply = GARBAGE[mode]

            def handle(route):
                if only and only not in route.request.url:
                    route.continue_()
                else:
                    route.fulfill(**reply)

            ctx.route(LIB_GLOB, handle)

    @staticmethod
    def close(ctx) -> None:
        ctx.unroute_all(behavior="ignoreErrors")
        ctx.close()

    @staticmethod
    def canvas(page):
        return next((f for f in page.frames if "/canvas" in f.url), None)

    def state(self, page) -> dict:
        f = self.canvas(page)
        if not f:
            return {"text": "", "lane": None, "cards": 0, "total": 0, "no_iframe": True}
        try:
            s = f.evaluate(STATE)
            box = f.frame_element().bounding_box()
            s["on_screen"] = bool(box and box["width"] > 200 and box["height"] > 200)
            return s
        except Exception as exc:  # noqa: BLE001 — a page mid-navigation
            return {"text": "", "lane": None, "cards": 0, "total": 0, "error": str(exc)[:80]}

    def card(self, page, fid: str) -> dict:
        f: Any = self.canvas(page)
        try:
            return (f.evaluate(CARD, fid) if f else None) or {}
        except Exception:  # noqa: BLE001 — mid-navigation
            return {}

    def wait_card(self, page, fid: str, field: str, seconds: float = 0, value: Any = True) -> tuple[bool, float, dict]:
        seconds = seconds or HEAL_S
        t0 = time.monotonic()
        c: dict = {}
        while time.monotonic() - t0 < seconds:
            c = self.card(page, fid)
            if c.get(field) == value:
                return True, time.monotonic() - t0, c
            page.wait_for_timeout(250)
        return False, seconds, c

    def wait_cards(self, page, seconds: float = 0, lane: str = LANE, want: int = 1) -> tuple[bool, float, dict]:
        seconds = seconds or HEAL_S
        t0 = time.monotonic()
        s: dict = {}
        while time.monotonic() - t0 < seconds:
            s = self.state(page)
            if (s.get("lane") == lane and s.get("cards", 0) >= want and not s.get("text")
                    and (s.get("on_screen") or not page.shown)):
                return True, time.monotonic() - t0, s
            page.wait_for_timeout(250)
        return False, seconds, s

    def wait_text(self, page, text: str, seconds: float = 0) -> tuple[bool, float, dict]:
        seconds = seconds or HEAL_S
        t0 = time.monotonic()
        s: dict = {}
        while time.monotonic() - t0 < seconds:
            s = self.state(page)
            if text in s.get("text", ""):
                return True, time.monotonic() - t0, s
            page.wait_for_timeout(250)
        return False, seconds, s

    def lies(self, page, lanes_with_frames: tuple[str, ...] = (LANE, OTHER)) -> list:
        """Each moment #empty said "Nothing drawn" about a lane that holds frames."""
        try:
            claims = page.evaluate("() => window.__claims || []")
        except Exception:  # noqa: BLE001
            return ["(the page would not answer)"]
        return [c for c in claims if LIE in c["text"] and (c["lane"] in lanes_with_frames or c["lane"] == "main")]

    def said(self, page) -> list[str]:
        return sorted({c["text"] for c in page.evaluate("() => window.__claims || []") if c["text"]})

    def alarms(self, page) -> list[str]:
        """Each time it said the server was gone, for use where the server was up the whole time."""
        return [s for s in self.said(page) if "Can't reach" in s or "Lost the connection" in s]

    def inspect_settles(self, page) -> tuple[int, list, float]:
        """Ask until the canvas answers. A question waits behind the replay on its stream, so a page still replaying
        a big board answers 504 too: only `asked` tells them apart, 3 streams heard it if the canvas has one, 2 if
        it never opened one. Waits on the page's timer, not time.sleep: that never pumps Playwright, so with a route
        set the page's requests sit waiting on a handler that never runs, and a page that is fine never answers."""
        limit = 25 if self.seeded else 120
        t0 = time.monotonic()
        code, asked = 0, []
        while time.monotonic() - t0 < limit:
            code, body = http("/canvas/inspect", {"selector": "#empty", "lane": LANE})
            if code == 200:
                break
            if body.get("asked") not in asked:
                asked.append(body.get("asked"))
            page.wait_for_timeout(1000)
        return code, asked, time.monotonic() - t0

    def streams_settle(self, page, want: int, seconds: float = 8) -> int:
        """Event streams open right now, read at the relay. The server's own count (`reload`'s `reloaded`) also
        holds a closed page's stream until its next keep-alive write, so it reads high after an earlier page."""
        t0 = time.monotonic()
        n = 0
        while time.monotonic() - t0 < seconds:
            n = self.relay.count()
            if n == want:
                return n
            page.wait_for_timeout(200)
        return n

    def audio_ok(self, page, sockets_may_reconnect: bool = False) -> tuple[bool, str]:
        """C5's detector. A shell or UI navigation beyond the first load is the audio blip spec 023 forbids."""
        open_ws = [w for w in page.sockets if not w.is_closed()]
        # A restart closes the socket whatever the page does, and the shell reopens it only with the mic on
        # (shell.html `if (running) scheduleReconnect()`), which a headless page never is: only loads count there.
        sockets_ok = sockets_may_reconnect or (len(open_ws) == 1 and len(page.sockets) == 1)
        return (page.navs["shell"] == 1 and page.navs["ui"] == 1 and sockets_ok,
                f"shell loads {page.navs['shell']}, UI loads {page.navs['ui']}, sockets "
                f"{len(page.sockets)} ({len(open_ws)} open)")

    def shot(self, page, name: str) -> None:
        if self.shots:
            try:
                page.screenshot(path=os.path.join(self.shots, f"canvasempty-{name}.png"), timeout=60_000)
            except Exception as exc:  # noqa: BLE001 — a picture is evidence, not the test: a busy page may time out
                print(f"INFO  no shot of {name}: {str(exc)[:80]}", flush=True)


def scenario_b(h: Harness) -> None:
    ctx, page = h.open()
    ok, t, s = h.wait_cards(page)
    check(ok, "B  a healthy page draws the live lane", f"{t:.1f} s, {s}")
    code, asked, waited = h.inspect_settles(page)
    check(code == 200, "B  a healthy page's canvas answers inspect", f"HTTP {code} after {waited:.0f} s, asked {asked}")
    n = h.streams_settle(page, 3)
    check(n == 3, "B  a healthy page holds 3 streams: shell, UI, canvas", f"{n} at the relay")
    # Seeded frames ask for nothing, so anything here is the page's. His real HTML frames may load what they like.
    if h.seeded:
        check(not page.external, "B  a healthy page asks nothing of the internet", str(page.external[:3]))
    else:
        reaching = sorted({u for u in page.external if not u.startswith("blob:")})
        print(f"INFO  frames on his board reaching for the internet themselves: {reaching[:6]}", flush=True)
    notes = page.evaluate("() => window.__notes")
    check(not notes, "B  a healthy load never shows a frame's source", f"notes {notes}")
    print(f"INFO  canvas documents requested by one load: {page.docs}", flush=True)
    # A diagram naming an icon pack is the one library fetched on demand: from the repo too.
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "icons.json" in r.url else None)
    http("/canvas/frame", {"id": "icon-diagram", "kind": "mermaid", "lane": LANE,
                           "content": "architecture-beta\n  service db(logos:python)[Db]\n"})
    drew, t, c = h.wait_card(page, "icon-diagram", "svg", HEAL_S)
    check(drew and bool(asked) and all("127.0.0.1" in u and "/vendor/" in u for u in asked),
          "B  a diagram naming an icon pack draws from the repo", f"{t:.1f} s, asked {asked[:2]}")
    http("/canvas/remove", {"id": "icon-diagram", "lane": LANE})
    h.close(ctx)

    if h.seeded:
        # Frames beat their libraries here, which an ordinary load must not show as a flash of source. Seeded only:
        # with 3 s added per file behind his whole board's replay, a gap past the limit is the honest answer.
        h.relay.delay_libs = 3       # mermaid lands at 9 s, past the page's 8 s limit: only a limit on PROGRESS passes
        ctx, page = h.open()
        h.wait_cards(page)
        drew, t, c = h.wait_card(page, "canary-mm", "svg")
        notes = page.evaluate("() => window.__notes")
        h.relay.reset()
        check(drew and not notes, "B  libraries a moment behind the frames: source never flashes", f"{t:.1f} s, {c}, notes {notes}")
        h.close(ctx)

        # `command-bridge shot`'s capture page: its look waits for the frame to be drawn, not just to exist, or the
        # packing that follows moves the frame out from under the camera.
        h.relay.delay_libs = 0.7     # a cold load: the card is there well before the library that draws it
        ctx = h.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        page.goto(f"http://127.0.0.1:{RELAY_PORT}/canvas?shot=6000&lane={LANE}&look=canary-mm", wait_until="commit")
        page.wait_for_timeout(11000)
        h.relay.reset()
        on = page.evaluate("""() => {
          const c = [...document.querySelectorAll(".card")].find(c => c.dataset.frame === "canary-mm");
          if (!c) return null;
          const r = c.getBoundingClientRect();
          return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
                   seen: r.right > 0 && r.left < innerWidth && r.bottom > 0 && r.top < innerHeight };
        }""")
        check(bool(on and on["seen"]), "B  a capture's look lands on the frame it asked for", str(on))
        ctx.close()


def recovery(h: Harness, ctx, page, label: str) -> None:
    """The file is fine now: reconnecting asks again, and everything that waited for it catches up."""
    docs = len(page.docs)
    h.set_libs(ctx, "pass")
    h.relay.hold_libs = False
    h.relay.delay_libs = 2      # later than the replay, so what lights the point and redraws is the repaint
    h.relay.cut("canvas")
    md, t, c = h.wait_card(page, "canary-md", "h1", 30)
    check(md, f"C1 {label}, then fine: markdown draws properly in the same document",
          f"{t:.1f} s, {c}, documents {docs} then {len(page.docs)}")
    mm, t, c = h.wait_card(page, "canary-mm", "svg", 30)
    check(mm and len(page.docs) == docs, f"C1 {label}, then fine: the diagram draws too", f"{t:.1f} s, {c}")
    h.relay.reset()


def scenario_c1(h: Harness) -> None:
    for mode in GARBAGE:
        ctx, page = h.open(libs=mode)
        ok, t, s = h.wait_cards(page)
        h.shot(page, f"c1-lib-{mode}")
        check(ok, f"C1 library {mode}: live-lane frames appear with no refresh", f"{t:.1f} s, {s}")
        code, asked, waited = h.inspect_settles(page)
        check(code == 200, f"C1 library {mode}: the canvas answers inspect", f"HTTP {code} after {waited:.0f} s, asked {asked}")
        n = h.streams_settle(page, 3)
        check(n == 3, f"C1 library {mode}: the stream is open", f"{n} streams at the relay")
        if mode == "missing" and h.seeded:
            page.wait_for_timeout(1500)
            st = h.frame_status(LANE, "canary-mm")
            check(not st.get("render_error"), "C1 library missing: the diagram is not called the agent's error", str(st)[:160])
            told = [r for r in h.trouble() if r.get("what") == "libs_missing"]
            check(bool(told), "C1 library missing: the timing log says so", str(told[-1:])[:180])
            bad = h.frame_status(HIDDEN, "broken")
            check(not bad.get("render_error"), "C1 library missing: no verdict yet on a hidden lane's diagram", str(bad)[:120])
            http("/canvas/frame", {"id": "long-source", "kind": "markdown", "lane": LANE, "content": "words " * 9000})
            h.wait_card(page, "long-source", "note", 10)
            frame: Any = h.canvas(page)
            shown = frame.evaluate("""() => [...document.querySelectorAll(".card")]
              .find(c => c.dataset.frame === "long-source").querySelector("pre").textContent.length""")
            check(shown < 21000, "C1 library missing: a long frame shows a capped excerpt of its source", f"{shown} characters of 54000")
            http("/canvas/remove", {"id": "long-source", "lane": LANE})
            http("/canvas/point", {"selector": "alphanode", "lane": LANE})
            page.wait_for_timeout(300)
            recovery(h, ctx, page, "library missing")
            lit, t, c = h.wait_card(page, "canary-mm", "pointed", 10)
            check(lit, "C1 a point sent while its frame showed source lights up once it draws", f"{t:.1f} s, {c}")
            t0 = time.monotonic()
            bad = {}
            while time.monotonic() - t0 < 15 and not bad.get("render_error"):
                bad = h.frame_status(HIDDEN, "broken")
                page.wait_for_timeout(300)
            check(bool(bad.get("render_error")), "C1 a broken diagram on a hidden lane gets its verdict once the parser is back",
                  str(bad.get("render_error"))[:100])
            http("/canvas/point", {"selector": "", "lane": LANE})
        audio, detail = h.audio_ok(page)
        check(audio, f"C5 audio untouched: library {mode}", detail)
        h.close(ctx)

    # A connection that truly hangs: held open and unanswered by the relay, not a browser route a harness can release.
    # 8 such requests would take every connection a page has to this origin if they went ahead of the stream.
    h.relay.hold_libs = True
    ctx, page = h.open()
    ok, t, s = h.wait_cards(page)
    h.shot(page, "c1-lib-stalled")
    check(ok, "C1 libraries truly stalled: live-lane frames appear with no refresh", f"{t:.1f} s, {s}")
    if h.seeded:
        note, t, c = h.wait_card(page, "canary-md", "note", 20)
        check(note, "C1 libraries truly stalled: frames show their source and say so, not blank forever", f"{t:.1f} s, {c}")
    n = h.streams_settle(page, 3)
    check(n == 3, "C1 libraries truly stalled: the stream is open", f"{n} streams at the relay")
    if h.seeded:
        recovery(h, ctx, page, "libraries truly stalled")
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: libraries truly stalled", detail)
    h.relay.reset()
    h.close(ctx)

    # One hung file, nothing else wrong and no reconnect to help: it is given up on, and those behind it still load.
    h.relay.hold_libs = "mermaid"
    ctx, page = h.open()
    h.wait_cards(page)
    f: Any = h.canvas(page)
    t0 = time.monotonic()
    got = False
    while time.monotonic() - t0 < 30 and not got:
        got = f.evaluate("() => !!window.vegaEmbed")
        page.wait_for_timeout(500)
    h.relay.reset()
    check(got, "C1 one library hung: the ones behind it still load", f"vega-embed after {time.monotonic() - t0:.1f} s")
    h.close(ctx)


def scenario_c2(h: Harness) -> None:
    # Loading: the replay is slowed so each moment of it can be looked at.
    h.relay.throttle = THROTTLE
    ctx, page = h.open()
    page.wait_for_timeout(800)
    mid = h.state(page)
    ok, t, s = h.wait_cards(page, want=1)
    h.relay.reset()
    lies = h.lies(page)
    check(not lies, "C2 while frames load it never says Nothing drawn", f"lies {lies[:2]}, said {h.said(page)}, early {mid}")
    check(not h.alarms(page), "C2 ...and never that the server is gone, which it is not", str(h.alarms(page)))
    check(ok, "C2 ...and the frames arrive", f"{t:.1f} s, {s}")
    h.close(ctx)

    # A lane switch mid-load, to a lane whose frames have not arrived.
    h.relay.throttle = THROTTLE
    ctx, page = h.open()
    page.wait_for_timeout(1500)
    h.live(OTHER)
    ok, t, s = h.wait_cards(page, lane=OTHER)
    h.relay.reset()
    lies = h.lies(page)
    check(not lies, "C2 a lane switch mid-load never says Nothing drawn", f"lies {lies[:2]}, said {h.said(page)}")
    check(not h.alarms(page), "C2 ...and never that the server is gone, which it is not", str(h.alarms(page)))
    check(ok, "C2 ...and the lane it switched to draws", f"{t:.1f} s, {s}")
    h.live(LANE)
    h.close(ctx)

    # Opening the canvas before its frames arrived.
    h.relay.throttle = THROTTLE
    ctx, page = h.open(show=False)
    page.wait_for_timeout(600)
    h.show(page)
    ok, t, s = h.wait_cards(page)
    h.relay.reset()
    lies = h.lies(page)
    h.shot(page, "c2-opened-mid-load")
    check(not lies, "C2 opening the canvas mid-load never says Nothing drawn", f"lies {lies[:2]}, said {h.said(page)}")
    check(ok, "C2 ...and the frames arrive", f"{t:.1f} s, {s}")
    h.close(ctx)

    # A lane that really has nothing does say so: the state still exists, only the lie went.
    ctx, page = h.open()
    h.wait_cards(page)
    h.live(QUIET)
    ok, t, s = h.wait_text(page, LIE)
    h.shot(page, "c2-truly-empty")
    check(ok and s.get("lane") == QUIET, "C2 a lane with no frames does say Nothing drawn", str(s))
    h.live(LANE)
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: lane switches", detail)
    h.close(ctx)

    # A lane emptied frame by frame: what `sync` promised has arrived and gone, so it owes nothing.
    small = "emptied"
    h.cli("lane", "add", small)
    for fid in ("one", "two"):
        http("/canvas/frame", {"id": fid, "kind": "markdown", "content": f"# {fid}", "lane": small})
    ctx, page = h.open()
    h.wait_cards(page)
    h.live(small)
    h.wait_cards(page, lane=small, want=2)
    for fid in ("one", "two"):
        http("/canvas/remove", {"id": fid, "lane": small})
    ok, t, s = h.wait_text(page, LIE, 10 if h.seeded else 60)
    check(ok, "C2 a lane just emptied says Nothing drawn, not still loading", f"{t:.1f} s, {s}")
    h.live(LANE)
    h.close(ctx)


def scenario_c3(h: Harness) -> None:
    # A restart with the canvas open and drawn. The server gets no help finding the lane again.
    ctx, page = h.open()
    h.wait_cards(page)
    h.stop()
    page.wait_for_timeout(1500)
    down = h.state(page)
    h.start()
    check(h.live_lane() == LANE, "C3 the live lane survives a restart", f"live lane {h.live_lane()!r}")
    page.wait_for_timeout(1500)
    ok, t, s = h.wait_cards(page)
    lies = h.lies(page)
    check(not lies, "C3 a restart with the canvas open never says Nothing drawn", f"lies {lies[:2]}, while down {down}")
    check(ok, "C3 ...frames there after the restart", f"{t:.1f} s, {s}")
    n = h.streams_settle(page, 3, 15)
    check(n == 3, "C3 ...and all 3 streams came back", f"{n} at the relay")
    audio, detail = h.audio_ok(page, sockets_may_reconnect=True)
    check(audio, "C5 audio untouched: server restart", detail)
    h.close(ctx)

    # A restart while a library is broken: the state that used to stay empty.
    ctx, page = h.open(libs="missing")
    page.wait_for_timeout(3000)
    h.stop()
    page.wait_for_timeout(1500)
    h.start()
    ok, t, s = h.wait_cards(page)
    h.shot(page, "c3-restart-lib-missing")
    check(ok, "C3 a restart, library missing: frames appear with no refresh", f"{t:.1f} s, {s}")
    h.close(ctx)

    # The push at 10:39: a canvas reload into a page in that state.
    ctx, page = h.open(libs="missing")
    page.wait_for_timeout(3000)
    n = h.streams_settle(page, 3)
    http("/reload", {})
    ok, t, s = h.wait_cards(page)
    check(n == 3, "C3 a pushed reload reaches the canvas of a page with a broken library", f"{n} streams at the relay when it was pushed")
    check(ok, "C3 ...and frames appear with no refresh", f"{t:.1f} s, {s}")
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: pushed reload", detail)
    h.close(ctx)

    # A pushed reload landing mid-load.
    h.relay.throttle = THROTTLE
    ctx, page = h.open()
    page.wait_for_timeout(1800)
    http("/reload", {})
    ok, t, s = h.wait_cards(page)
    h.relay.reset()
    lies = h.lies(page)
    check(not lies, "C3 a reload landing mid-load never says Nothing drawn", f"lies {lies[:2]}, said {h.said(page)}")
    check(not h.alarms(page), "C3 ...and never that the server is gone, which it is not", str(h.alarms(page)))
    check(ok, "C3 ...and the frames arrive", f"{t:.1f} s, {s}")
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: reload mid-load", detail)
    h.close(ctx)


def crash_route(served: dict, needle: str, insert: str):
    def handle(route):
        served["urls"].append(route.request.url.split(str(RELAY_PORT))[1])
        served["times"].append(time.monotonic())
        resp = route.fetch()
        body = resp.text()
        if served["broken"]:
            assert needle in body, needle
            body = body.replace(needle, insert + needle, 1)
        route.fulfill(response=resp, body=body)
    return handle


def scenario_c4(h: Harness) -> None:
    # The canvas's own /events refused at load, the UI's and the shell's fine: only its own retry can save it.
    h.relay.refuse_canvas = True
    ctx, page = h.open()
    page.wait_for_timeout(5000)
    refused = h.state(page)
    h.shot(page, "c4-refused")
    check(LIE not in refused.get("text", "") and "Can't reach" in refused.get("text", ""),
          "C4 /events refused: the canvas says so instead of Nothing drawn", str(refused))
    h.relay.reset()
    docs = len(page.docs)
    ok, t, s = h.wait_cards(page)
    check(ok and len(page.docs) == docs, "C4 /events back: it retries and draws with no refresh, and no reload",
          f"{t:.1f} s, documents {docs} then {len(page.docs)}, {s}")
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: refused stream", detail)
    h.close(ctx)

    # The stream cut mid-replay.
    h.relay.throttle = THROTTLE
    ctx, page = h.open()
    page.wait_for_timeout(1200)
    cut = h.relay.cut("canvas")
    h.relay.reset()
    ok, t, s = h.wait_cards(page)
    lies = h.lies(page)
    check(not lies, "C4 stream cut mid-replay: never says Nothing drawn", f"cut {cut}, lies {lies[:2]}, said {h.said(page)}")
    check(ok, "C4 ...it reconnects and draws", f"{t:.1f} s, {s}")
    h.close(ctx)

    # A blip on an empty lane: back within a second, so it was never worth telling him about.
    h.live(QUIET)
    ctx, page = h.open()
    h.wait_text(page, LIE)
    n = page.evaluate("() => window.__claims.length")
    h.relay.cut("canvas")
    page.wait_for_timeout(3500)
    after = page.evaluate("(n) => window.__claims.slice(n).map(c => c.text)", n)
    check(not any("Can't reach" in t or "Lost" in t for t in after), "C4 a stream back within a second raises no alarm", str(after))
    ok, _, s = h.wait_text(page, LIE, 5)
    check(ok, "C4 ...and the empty lane says Nothing drawn again", str(s))
    h.live(LANE)
    h.close(ctx)

    # The canvas script dying on load, however it dies next time: it must not read as an empty canvas.
    served: dict[str, Any] = {"urls": [], "times": [], "broken": True}
    route = crash_route(served, 'const stage = document.getElementById("stage");', 'throw new Error("canvasempty: a crash on load");\n')
    # show=False: a normal load's iframe may be re-pointed, and that must not get to heal this by coincidence.
    ctx, page = h.open(doc=route, show=False)
    page.wait_for_timeout(6000)
    crashed = h.state(page)
    h.shot(page, "c4-crashed")
    check(LIE not in crashed.get("text", "") and "didn't start" in crashed.get("text", ""),
          "C4 the canvas script crashing on load says so", f"{crashed}, documents {served['urls']}")
    served["broken"] = False
    ok, t, s = h.wait_cards(page)
    check(ok and len(served["urls"]) >= 3, "C4 ...once it can, it reloads itself and draws",
          f"{t:.1f} s, documents {len(served['urls'])}, {s}")
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: a canvas crash and its self-reload", detail)
    h.close(ctx)

    # Crashing for good, sessionStorage denied as a locked-down browser does: it stops, and says so.
    served = {"urls": [], "times": [], "broken": True}
    route = crash_route(served, 'const stage = document.getElementById("stage");', 'throw new Error("canvasempty: a crash on load");\n')
    ctx, page = h.open(doc=route, show=False, init=STORAGE_DENIED)
    stopped, t, s = h.wait_text(page, "stopped trying", 75)
    page.wait_for_timeout(15000)      # long enough to see a reload that should not come
    h.show(page)                      # closed until now, so a re-point can't heal it: open, so the shot shows what he'd read
    page.wait_for_timeout(500)
    h.shot(page, "c4-gave-up")
    boots = [b - a for a, b in zip(served["times"], served["times"][1:], strict=False)]
    # The first gap is a normal load's re-point; each one after it is a retry.
    retries = [round(g, 1) for g in boots[1:]]
    good = len(retries) == 3 and all(abs(g - w) < w * 0.5 + 1.5 for g, w in zip(retries, (6, 12, 24), strict=True))
    check(stopped, "C4 a canvas that can never start stops and says so", f"{t:.1f} s, {s}")
    check(good, "C4 ...after backing off: gaps near 6, 12, 24 s and then no more", f"gaps {retries}, documents {len(served['urls'])}")
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: a canvas that gave up", detail)
    h.close(ctx)

    # sessionStorage denied on a healthy page costs nothing.
    ctx, page = h.open(init=STORAGE_DENIED)
    ok, t, s = h.wait_cards(page)
    check(ok, "C4 sessionStorage denied, nothing else wrong: the canvas draws", f"{t:.1f} s, {s}")
    h.close(ctx)

    # A throw in `sync`, after the watchdog has stood down: it must not sit on "Connecting…".
    served = {"urls": [], "times": [], "broken": True}
    route = crash_route(served, "hands.clear();", 'throw new Error("canvasempty: a crash in sync");\n')
    ctx, page = h.open(doc=route, show=False)
    said, t, s = h.wait_text(page, "didn't start", 10)
    check(said, "C4 a throw in sync says so, not Connecting forever", f"{t:.1f} s, {s}")
    told = [r for r in h.trouble() if r.get("what") == "handler_threw"]
    check(bool(told), "C4 ...and the timing log has it", str(told[-1:])[:160])
    served["broken"] = False
    ok, t, s = h.wait_cards(page)
    check(ok, "C4 ...and it recovers once it can", f"{t:.1f} s, documents {len(served['urls'])}, {s}")
    h.close(ctx)


def scenario_c5_detector(h: Harness) -> None:
    """Doctored: a real shell reload must fail C5's detector, or a clean C5 means nothing."""
    ctx, page = h.open()
    h.wait_cards(page)
    clean, clean_detail = h.audio_ok(page)
    check(clean, "C5 detector: clean on an untouched page", clean_detail)
    page.evaluate("() => location.reload()")
    page.wait_for_timeout(2500)
    dirty, dirty_detail = h.audio_ok(page)
    check(not dirty, "C5 detector: fails on a real shell reload, as it must", dirty_detail)
    h.close(ctx)


def scenario_c6_idle(h: Harness) -> None:
    # An idle page is left alone: two and a half stall windows of nothing but keep-alives.
    ctx, page = h.open()
    h.wait_cards(page)
    t0, docs = time.monotonic(), len(page.docs)
    page.wait_for_timeout(int((STALL_S * 2.5) * 1000))
    reopens = h.relay.opened("canvas", t0)
    check(reopens == 0 and len(page.docs) == docs, "C6 an idle page never reopens or reloads",
          f"reopens {reopens}, documents {docs} then {len(page.docs)}, over {STALL_S * 2.5:.0f} s")
    http("/canvas/frame", {"id": "after-idle", "kind": "markdown", "content": "# after idle", "lane": LANE})
    ok, t, c = h.wait_card(page, "after-idle", "h1", 15)
    check(ok, "C6 ...and a new frame still arrives", f"{t:.1f} s, {c}")
    http("/canvas/remove", {"id": "after-idle", "lane": LANE})
    h.close(ctx)


def scenario_c6_frozen(h: Harness) -> None:
    # A connection frozen on an idle page, silently: only the page can find out.
    ctx, page = h.open()
    h.wait_cards(page)
    h.wait_card(page, "canary-md", "h1", 20) if h.seeded else None
    page.wait_for_timeout(1000)
    t0 = time.monotonic()
    froze = h.relay.freeze("canvas")
    http("/canvas/frame", {"id": "after-freeze", "kind": "markdown", "content": "# after freeze", "lane": LANE})
    ok, t, c = h.wait_card(page, "after-freeze", "h1", STALL_S * 2)
    reopens = h.relay.opened("canvas", t0)
    check(ok and reopens == 1, "C6 a frozen connection on an idle page is found: it reopens once and the new frame arrives",
          f"froze {froze}, reopens {reopens}, {t:.1f} s, {c}")
    audio, detail = h.audio_ok(page)
    check(audio, "C5 audio untouched: a reopened stream", detail)
    http("/canvas/remove", {"id": "after-freeze", "lane": LANE})
    h.close(ctx)


def scenario_c6_storm(h: Harness) -> None:
    # Frozen for good, new connections too: reopening costs a replay each time, so it has to back off.
    ctx, page = h.open()
    h.wait_cards(page)
    t0 = time.monotonic()
    h.relay.freeze("canvas")
    h.relay.hold_canvas = True
    page.wait_for_timeout(200_000)
    # The page's own requests, not the relay's count: Chromium re-sends a request that has had no answer for 20 s
    # or so by itself, seen as a second GET on a new socket with no request from the page behind it.
    at = [round(t - t0) for t in page.stream_asks if t >= t0]
    wire = h.relay.opened("canvas", t0)
    h.relay.reset()
    check(1 <= len(at) <= 2, "C6 frozen for good: it keeps trying but backs off, 2 reopens in 200 s",
          f"the page asked at {at} s, {wire} on the wire, documents {len(page.docs)}")
    h.close(ctx)


def scenario_c6_refused(h: Harness) -> None:
    # Refused for good: the same, on the other path.
    h.relay.refuse_canvas = True
    t0 = time.monotonic()
    ctx, page = h.open()
    page.wait_for_timeout(40_000)
    asked = h.relay.opened("canvas", t0)
    h.relay.reset()
    docs = len(page.docs)
    check(asked <= 2 * 8, "C6 refused for good: it backs off, 16 tries or fewer in 40 s across 2 documents",
          f"{asked} tries, documents {docs}")
    check(docs <= 2, "C6 ...and never reloads for it", f"documents {docs}")
    h.close(ctx)


def scenario_c6_slow(h: Harness) -> None:
    # A slow frame is progress, not a stall: it takes longer to land than the stall window, and nothing reopens.
    if h.seeded:
        big = "# big\n\n" + ("A slow frame, trickling in the whole time. " * 30 + "\n\n") * 2400   # about 3 MB
        folder = os.path.join(h.sdir, f"{DEFAULT_SESSION}.canvas", QUIET)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "bigone.md"), "w", encoding="utf-8") as fh:    # a file, as his are
            fh.write(big)
        for _ in range(40):
            if h.frame_status(QUIET, "bigone"):
                break
            time.sleep(0.5)
        check(bool(h.frame_status(QUIET, "bigone")), "C6 (the 3 MB frame reached the server)")
        h.relay.throttle_canvas = 40_000
        t0 = time.monotonic()
        ctx, page = h.open(show=False)
        landed = None
        while time.monotonic() - t0 < 180:
            f: Any = h.canvas(page)
            try:
                if f and f.evaluate("() => [...document.querySelectorAll('.card')].some(c => c.dataset.frame === 'bigone')"):
                    landed = time.monotonic() - t0
                    break
            except Exception:  # noqa: BLE001 — a page mid-navigation
                pass
            page.wait_for_timeout(500)
        # A normal load's re-point opens a second stream; beyond that is a false reopen.
        asked = h.relay.opened("canvas", t0)
        h.relay.reset()
        check(landed is not None and asked <= 2, "C6 a 3 MB frame at 40 kB/s lands with no false reopen",
              f"landed after {landed and round(landed, 1)} s, canvas streams asked for {asked}")
        h.close(ctx)
        http("/canvas/remove", {"id": "bigone", "lane": QUIET})


def scenario_c7(h: Harness) -> None:
    spec = {"$schema": "https://vega.github.io/schema/vega-lite/v5.json", "data": {"name": "table"}, "mark": "bar",
            "encoding": {"x": {"field": "a", "type": "ordinal"}, "y": {"field": "b", "type": "quantitative"}}}
    rows = json.dumps([{"a": i, "b": i + 1} for i in range(5)])
    path = os.path.join(h.sdir, "chart-spec.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(spec, f)

    def draw(lane: str) -> None:
        h.cli("chart", "--lane", lane, "--id", "rw", "--spec", path)
        h.cli("chart", "--lane", lane, "--id", "rw", "--rows", rows)

    draw(LANE)
    for i in range(3):
        ctx, page = h.open()
        h.wait_cards(page)
        ok, t, c = h.wait_card(page, "rw", "bars", value=5)
        if i == 0:
            h.shot(page, "c7-chart-fresh")
        check(ok, f"C7 a chart fed through --rows has its bars on fresh load {i + 1}", f"{t:.1f} s, {c}")
        h.close(ctx)

    # Rows before the library: vega-embed lands a moment after the frame and its rows.
    h.relay.delay_libs = 2
    ctx, page = h.open()
    h.wait_cards(page)
    ok, t, c = h.wait_card(page, "rw", "bars", value=5)
    h.relay.reset()
    check(ok, "C7 ...and when its library lands after the rows", f"{t:.1f} s, {c}")

    # A reconnect replays the frame, then its rows: they belong to the new chart, not the old one.
    h.relay.cut("canvas")
    page.wait_for_timeout(1500)
    ok, t, c = h.wait_card(page, "rw", "bars", value=5)
    check(ok, "C7 ...and after a reconnect", f"{t:.1f} s, {c}")
    h.close(ctx)
    http("/canvas/remove", {"id": "rw", "lane": LANE})

    # On a lane not on screen at load: the rows are not his to drop for that.
    draw(QUIET)
    ctx, page = h.open()
    h.wait_cards(page)
    h.inspect_settles(page)
    h.live(QUIET)
    ok, t, c = h.wait_card(page, "rw", "bars", value=5, seconds=20)
    check(ok, "C7 ...and on a lane that was hidden at load", f"{t:.1f} s, {c}")
    h.live(LANE)
    h.close(ctx)
    http("/canvas/remove", {"id": "rw", "lane": QUIET})


def scenario_c8(h: Harness) -> None:
    """The canvas heals when the cause goes, not when its stream next happens to reconnect. mizar on canvas-empty:
    "stream healing needs a reconnect" — a library that failed was asked for again only from the stream's `onopen`,
    so on a page whose stream stayed up, frames showed their source until a restart, a cut or a refresh. C1's
    `recovery` cuts the stream to heal, which is exactly what hid this. Here nothing touches the stream: it is
    opened once, and the count of opens at the relay and from the page must stay one."""
    cases = (("missing", "every library 404s"), ("stalled", "mermaid's connection hangs"))
    for mode, what in cases:
        t_open = time.monotonic()
        if mode == "stalled":
            h.relay.hold_libs = "mermaid"
            ctx, page = h.open()
        else:
            ctx, page = h.open(libs="missing")
        h.wait_cards(page)
        if mode == "missing":
            shows, t, c = h.wait_card(page, "canary-md", "note", 20)
            check(shows, f"C8 {what}: frames show their source first", f"{t:.1f} s, {c}")
        else:
            # The page gives up on the hung file after LIB_STALL_MS and moves on: wait for that to have happened.
            shows, t, c = h.wait_card(page, "canary-mm", "note", 40)
            check(shows, f"C8 {what}: the diagram shows its source first", f"{t:.1f} s, {c}")
        page.wait_for_timeout(5000)      # the cause outlasts the first load's attempt by a while
        t0 = time.monotonic()
        h.set_libs(ctx, "pass")
        h.relay.hold_libs = False
        healed_md, t_md, c_md = h.wait_card(page, "canary-md", "h1", 30)
        healed_mm, t_mm, c_mm = h.wait_card(page, "canary-mm", "svg", 30)
        opens = h.relay.opened("canvas", t_open)
        during = h.relay.opened("canvas", t0)
        asks = [round(a - t_open, 1) for a in page.stream_asks if a >= t_open]
        check(healed_md and healed_mm, f"C8 {what}, then served: its frames draw with no reconnect",
              f"markdown {t_md:.1f} s, diagram {t_mm:.1f} s after the cause went, {c_md}, {c_mm}")
        check(healed_md and healed_mm and max(t_md, t_mm) < 10, f"C8 {what}, then served: healed within 10 s",
              f"{max(t_md, t_mm):.1f} s")
        check(opens == 1 and during == 0 and len(asks) == 1, f"C8 {what}: exactly one canvas stream open throughout",
              f"{opens} at the relay ({during} after the cause went), the page asked at {asks} s")
        audio, detail = h.audio_ok(page)
        check(audio, f"C5 audio untouched: {what}, healed in place", detail)
        h.relay.reset()
        h.close(ctx)

    # Asking again must not become load: missing for good, it backs off to one try per file every LIB_RETRY_MAX_MS
    # (1, 2, 4, 8, 15, 15... s, about 8 tries in 60 s); and a healthy page asks for nothing once it has them all.
    for mode in ("missing", "pass"):
        ctx, page = h.open(libs=mode)
        h.wait_cards(page)
        page.wait_for_timeout(3000)
        asked: list[str] = []
        # `asked` bound now: a late request from this page must never land in the next mode's list
        page.on("request", lambda r, asked=asked: asked.append(r.url)
                if "/vendor/" in r.url and "icons" not in r.url else None)
        page.wait_for_timeout(60_000)
        per_file = max([asked.count(u) for u in set(asked)] or [0])
        if mode == "missing":
            check(0 < per_file <= 9, "C8 a library missing for good is asked for again, backing off",
                  f"at most {per_file} tries of one file in 60 s, {len(asked)} requests in all")
        else:
            check(not asked, "C8 a healthy page asks for no library again", f"{len(asked)} requests in 60 s")
        h.close(ctx)


def scenario_c6(h: Harness) -> None:
    for part in (scenario_c6_idle, scenario_c6_frozen, scenario_c6_storm, scenario_c6_refused, scenario_c6_slow):
        h.relay.reset()
        part(h)


SCENARIOS = {"B": scenario_b, "C1": scenario_c1, "C2": scenario_c2, "C3": scenario_c3, "C4": scenario_c4,
             "C5": scenario_c5_detector, "C6": scenario_c6, "C7": scenario_c7, "C8": scenario_c8}
# C6's parts, run alone when only one is in question: `--only C6frozen`. A whole C6 takes about eight minutes.
PARTS = {"C6idle": scenario_c6_idle, "C6frozen": scenario_c6_frozen, "C6storm": scenario_c6_storm,
         "C6refused": scenario_c6_refused, "C6slow": scenario_c6_slow}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated scenarios: " + ",".join(SCENARIOS))
    ap.add_argument("--session-dir", default="", help="a prepared scratch COPY with his frames (never the live one)")
    ap.add_argument("--shots", default="", help="write PNGs here")
    args = ap.parse_args()
    if os.name == "nt":          # his working machine: this and everything it starts yields to him
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)

    seeded = not args.session_dir
    global THROTTLE, HEAL_S
    if args.session_dir:
        THROTTLE, HEAL_S = 8_000_000, 150   # his board is hundreds of MB, and a fresh load takes ~20 s unthrottled
        real = os.path.realpath(args.session_dir)
        live = os.path.realpath(os.path.join(ROOT, "..", "command-bridge", "sessions"))
        if real == live or real == os.path.realpath(os.path.join(ROOT, "sessions")):
            print("refusing the live sessions folder: pass a scratch copy")
            return 2
    sdir = args.session_dir or tempfile.mkdtemp(prefix="command-bridge-canvasempty-")
    if seeded:
        seed(sdir)
    print(f"isolated server on :{PORT}, relay :{RELAY_PORT}, session dir {sdir}", flush=True)

    h = Harness(sdir, args.shots, seeded)
    h.start(first=True)
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            h.browser = browser_low.launch(p)
            wanted = [s.strip() for s in args.only.split(",") if s.strip()] or list(SCENARIOS)
            for name in wanted:
                print(f"--- {name}", flush=True)
                h.relay.reset()
                (SCENARIOS.get(name) or PARTS[name])(h)
            h.browser.close()
    finally:
        h.stop()
        if fails or sys.exc_info()[0]:
            print(f"relay: {h.relay.upstream_failures} failed connections to the server", flush=True)
            with open(os.path.join(sdir, "serve.log"), "rb") as f:
                print("serve.log tail:", f.read()[-600:].decode("utf-8", "replace"), flush=True)
        if seeded:
            shutil.rmtree(sdir, ignore_errors=True)
    print(f"\n{len(fails)} failed" + (": " + "; ".join(fails) if fails else ""), flush=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
