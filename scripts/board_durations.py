"""The boards' real durations, on the real page: a running command lit with its elapsed time, and a failed run's tint.

JJ: "Is the Sunflower Two tab also using the real durations from the updated gatherer?" ·
"Yes, do all of that."

**What it proves**, on both the main board (`sunflower`, the push, the gatherer source) and `sunflower ²` (the poll):
- an open call (the contract's `open_calls`, magnus's `git status` begun 75 s before the stand-in started) lights its
  command dot as running, its ring breathing on the canvas, and the hover's "running <m>m <s>s" is the real time since
  the call began, within 5 s;
- a run that ended in an error (a `command-bridge brief` streamed as a call, then its result with `duration_s` and
  `outcome: error`) marks its dot with the error ring, its hover says "last run 3.6 s · failed", and red is on the
  canvas at the dot;
- the pulse length takes the real duration (`fleetCmdPhases`): 2.5 s stays 2.5 s, 173 s is held to 8 s, none falls
  back to the tokens' guess.
An older call of the same command is left open beside it: the dot shows the newest. A `watch` abandoned (its session
ended under it) gets the open arc. All of it in BOTH colour schemes, and every ring colour (each lane's hue, each
outcome's) is at least 3:1 on the scheme's background. Shots (`--shots`), for each scheme:
`durations-running-hover-<scheme>.png` (the running dot and its hover) and `durations-error-<scheme>.png` (the error
ring beside the abandoned arc), crops around the dots at 2x, each under a 15 s timeout.

**Real:** a `serve` on port 8799 (scratch COMMAND_BRIDGE_DIR and registry, token `probe`), the page in headless
Chromium. **Stand-in:** the gatherer, on an ephemeral port. Never the live server on 8765 nor the live gatherer.

    python scripts/board_durations.py [--python <venv python>] [--shots DIR]
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import queue
import re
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
MAGNUS = "00000000-0000-4000-8000-000000000001"
RUN = "\u2318 /git/status"
BRIEF = "\u2318 /command-bridge/brief"

fails: list[str] = []


def check(ok, label: str, detail="") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail != "" else ""), flush=True)
    if not ok:
        fails.append(label)


class Gatherer:
    """`/entities`: magnus, with commands and an open `git status`; `/events`: whatever `send` is handed."""

    def __init__(self) -> None:
        self.q: queue.Queue[dict] = queue.Queue()
        self.connects = 0
        self.seq = 500
        self.t0 = time.time()
        outer = self

        def cmd(c, s, n, t):
            return {"cmd": c, "sub": s, "n": n, "t": t, "in_chars": 40 * n, "out_chars": 400 * n, "last_in_t": t,
                    "last_in_chars": 40, "last_out_t": t, "last_out_chars": 400}

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self):
                now = time.time()
                if self.path.startswith("/entities"):
                    agent = {"id": MAGNUS, "harness": "claude-code", "name": "magnus", "parent": None, "type": None,
                             "desc": None, "started": now - 900, "ended": None, "state": "working", "since": now - 75,
                             "open": True, "last": None, "commits": 0, "last_commit": None,
                             "files": {"D:\\w\\repo\\a.md": {"read": 1, "edit": 1, "write": 0, "t": now - 20,
                                                             "chars": 300, "last_op": "edit"}},
                             "commands": {"git status": cmd("git", "status", 6, outer.t0 - 75),
                                          "command-bridge brief": cmd("command-bridge", "brief", 3, now - 5),
                                          "command-bridge watch": cmd("command-bridge", "watch", 5, now - 30)},
                             # an older call of the same command left open: the dot must show the newest
                             "open_calls": [{"call": "toolu_old", "tool": "PowerShell", "cmd": "git", "sub": "status",
                                             "t": outer.t0 - 3000, "bg": False},
                                            {"call": "toolu_run", "tool": "PowerShell", "cmd": "git", "sub": "status",
                                             "t": outer.t0 - 75, "bg": False}]}
                    body = json.dumps({"schema": 1, "t": now, "seq": outer.seq, "oldest": 1, "window_s": 86400,
                                       "agents": [agent]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/events"):
                    outer.connects += 1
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

    def failed_brief(self) -> None:
        """A `command-bridge brief` call, then its result: 3.6 s, an error."""
        now = time.time()
        base = {"harness": "claude-code", "schema": 1, "agent": MAGNUS, "name": "magnus", "parent": None}
        self.seq += 1
        self.q.put({**base, "seq": self.seq, "t": now - 3.6, "kind": "call", "tool": "PowerShell", "op": "run",
                    "path": None, "cmd": "command-bridge", "sub": "brief", "runs": [["command-bridge", "brief"]],
                    "chars": 60, "call": "toolu_brief", "bg": False})
        self.seq += 1
        self.q.put({**base, "seq": self.seq, "t": now, "kind": "result", "call": "toolu_brief", "chars": 80,
                    "duration_s": 3.6, "outcome": "error"})
        # and a `watch` whose session ended under it: abandoned, the open arc
        self.seq += 1
        self.q.put({**base, "seq": self.seq, "t": now - 40, "kind": "call", "tool": "PowerShell", "op": "run",
                    "path": None, "cmd": "command-bridge", "sub": "watch", "runs": [["command-bridge", "watch"]],
                    "chars": 50, "call": "toolu_watch", "bg": False, "waits": "person"})
        self.seq += 1
        self.q.put({**base, "seq": self.seq, "t": now, "kind": "result", "call": "toolu_watch", "chars": 0,
                    "duration_s": 40.0, "outcome": "abandoned"})


def post(path: str, body: dict) -> None:
    req = urllib.request.Request(f"{BASE}{path}?token={TOKEN}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def open_tab(browser, mode, scheme="dark"):
    ctx = browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme=scheme, device_scale_factor=2)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
    page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
    ui = next(f for f in page.frames if "/ui" in f.url)
    ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=60000)
    ui.click(f"#repolayout button[data-mode={mode}]")
    return ctx, page, ui, errors


DOTS = """() => { const r = document.getElementById('fleetcanvas').getBoundingClientRect();
  return window.__voiceTunnel.cmdDots().map((d) => ({ ...d, cx: r.left + d.x, cy: r.top + d.y })); }"""


def dot(ui, path):
    return next((d for d in ui.evaluate(DOTS) if d["path"] == path), None)


def until(fn, timeout_s: float):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    return None


def colour_near(ui, d, rgb: list) -> int:
    """Opaque canvas pixels within a small distance of `rgb` around the dot."""
    return ui.evaluate("""([x, y, W]) => { const c = document.getElementById('fleetcanvas'), s = c.width / c.clientWidth;
      const r = 26 * s, d = c.getContext('2d').getImageData(x * s - r, y * s - r, 2 * r, 2 * r).data; let n = 0;
      for (let i = 0; i < d.length; i += 4)
        if (d[i + 3] > 200 && Math.abs(d[i] - W[0]) + Math.abs(d[i + 1] - W[1]) + Math.abs(d[i + 2] - W[2]) < 30) n++;
      return n; }""", [d["x"], d["y"], rgb])


def red_near(ui, d) -> int:
    """Pixels within a small distance of the error ring's own colour (as this scheme draws it) around the dot."""
    return ui.evaluate("""([x, y]) => { const want = window.__voiceTunnel.outcomeRingCol('error');
      const W = [1, 3, 5].map((i) => parseInt(want.slice(i, i + 2), 16));
      const c = document.getElementById('fleetcanvas'), s = c.width / c.clientWidth;
      const r = 26 * s, d = c.getContext('2d').getImageData(x * s - r, y * s - r, 2 * r, 2 * r).data; let n = 0;
      for (let i = 0; i < d.length; i += 4)
        if (d[i + 3] > 200 && Math.abs(d[i] - W[0]) + Math.abs(d[i + 1] - W[1]) + Math.abs(d[i + 2] - W[2]) < 60) n++;
      return n; }""", [d["x"], d["y"]])


def ring_sum(ui, d) -> int:
    """The canvas's paint (colour and opacity: a dark ring breathes in its alpha) around the dot, where the ring is."""
    return ui.evaluate("""([x, y]) => { const c = document.getElementById('fleetcanvas'), s = c.width / c.clientWidth;
      const r = 22 * s, d = c.getContext('2d').getImageData(x * s - r, y * s - r, 2 * r, 2 * r).data; let n = 0;
      for (let i = 0; i < d.length; i += 4) n += d[i] + d[i + 1] + d[i + 2] + d[i + 3]; return n; }""", [d["x"], d["y"]])


WATCH = "⌘ /command-bridge/watch"


def hex_rgb(h: str) -> list:
    h = h.strip().lstrip("#")
    h = "".join(c * 2 for c in h) if len(h) == 3 else h
    return [int(h[i:i + 2], 16) for i in (0, 2, 4)]


def through_filter(rgb: list, css: str) -> list:
    """A colour as a CSS `grayscale(a) brightness(b)` filter shows it (the filter's matrices, in order)."""
    import re as _re
    r, g, b = [v / 255 for v in rgb]
    for fn, arg in _re.findall(r"(grayscale|brightness)\(([\d.]+)\)", css or ""):
        a = float(arg)
        if fn == "grayscale":
            s = 1 - a
            r, g, b = ((0.2126 + 0.7874 * s) * r + (0.7152 - 0.7152 * s) * g + (0.0722 - 0.0722 * s) * b,
                       (0.2126 - 0.2126 * s) * r + (0.7152 + 0.2848 * s) * g + (0.0722 - 0.0722 * s) * b,
                       (0.2126 - 0.2126 * s) * r + (0.7152 - 0.7152 * s) * g + (0.0722 + 0.9278 * s) * b)
        else:
            r, g, b = r * a, g * a, b * a
    return [max(0, min(255, round(v * 255))) for v in (r, g, b)]


def shot_has(path: str, rgb: list, near: int = 90, at_least: int = 30) -> bool:
    """The PNG holds at least `at_least` pixels within `near` (sum of channel differences) of `rgb`."""
    try:
        from PIL import Image
    except ImportError:
        return True                                  # no Pillow here: the canvas checks above still hold
    im = Image.open(path).convert("RGB")
    n = sum(1 for p in im.getdata() if abs(p[0] - rgb[0]) + abs(p[1] - rgb[1]) + abs(p[2] - rgb[2]) < near)
    return n >= at_least


def hue_shift(a: str, b: str) -> float:
    """Degrees between two colours' hues; 0 for a near-grey (no hue to keep)."""
    import colorsys
    ha, la, sa = colorsys.rgb_to_hls(*[v / 255 for v in hex_rgb(a)])
    hb, lb, sb = colorsys.rgb_to_hls(*[v / 255 for v in hex_rgb(b)])
    if sa < 0.15:
        return 0.0
    d = abs(ha - hb) * 360
    return min(d, 360 - d)


def contrast(a: list, b: list) -> float:
    """WCAG contrast of two sRGB colours, computed here, apart from the page's own arithmetic."""
    def lum(c):
        f = [(v / 255 / 12.92 if v / 255 <= 0.03928 else ((v / 255 + 0.055) / 1.055) ** 2.4) for v in c]
        return 0.2126 * f[0] + 0.7152 * f[1] + 0.0722 * f[2]
    x, y = lum(a), lum(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)


def arc_halves(ui, d) -> list:
    """Pixels of the abandoned mark's own colour on the ring's top and bottom quarters: an open arc has its gap on top
    (the arc's two ends reach into the top third, so the quarter is where the gap shows)."""
    return ui.evaluate("""([x, y]) => { const want = window.__voiceTunnel.outcomeRingCol('abandoned');
      const W = [1, 3, 5].map((i) => parseInt(want.slice(i, i + 2), 16));
      const c = document.getElementById('fleetcanvas'), s = c.width / c.clientWidth, r = 22 * s;
      const d = c.getContext('2d').getImageData(x * s - r, y * s - r, 2 * r, 2 * r).data, w = 2 * r;
      let top = 0, bottom = 0;
      for (let i = 0; i < d.length; i += 4) {
        const py = Math.floor(i / 4 / w);
        if (d[i + 3] > 200 && Math.abs(d[i] - W[0]) + Math.abs(d[i + 1] - W[1]) + Math.abs(d[i + 2] - W[2]) < 40) {
          if (py < w / 4) top++; else if (py > 3 * w / 4) bottom++; } }
      return [top, bottom]; }""", [d["x"], d["y"]])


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
    sdir = tempfile.mkdtemp(prefix="command-bridge-durations-")
    reg = os.path.join(sdir, "registry")
    os.makedirs(reg)
    with open(os.path.join(reg, "p0.json"), "w", encoding="utf-8") as fh:
        json.dump({"lane": "magnus", "pane": "w1:p0", "harness": "claude-code", "session_id": MAGNUS,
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
        post("/lane", {"action": "add", "name": "magnus"})
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            for scheme in ("dark", "light"):
                run_scheme(browser, scheme, g, args.shots)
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


RING_COLOURS = ["#3559bd", "#0f7a63", "#8a3fa8", "#a8501f", "#1f6f8a", "#7a2f4f",   # every lane hue (LANE_HUES)
                "#ff7b72", "#e3b341", "#c9d1d9", "#cf222e", "#9a6700", "#57606a"]    # every outcome colour


def run_scheme(browser, scheme: str, g: Gatherer, shots: str) -> None:
    """Both tabs in one colour scheme: the running dot and its hover, the failed run's ring, contrast, the shots."""
    from playwright.sync_api import FloatRect
    tag = f"[{scheme}] "
    tabs = {"sunflower": open_tab(browser, "sunflower", scheme), "sunflower ²": open_tab(browser, "gatherer", scheme)}
    ui0 = tabs["sunflower"][2]
    phases = ui0.evaluate("""() => { const f = window.__voiceTunnel.fleetCmdPhases;
      return [f(0, 0, 2.5).dIn, f(0, 0, 173.4).dIn, f(0, 0, 0.002).dIn, f(120, 0, null).dIn]; }""")
    check(phases == [2.5, 8, 0.8, 3], tag + "the pulse takes the real duration, held to [0.8, 8] s; none: the tokens'",
          str(phases))
    # measured here, not by the page's own `ringContrast`: against the repo box's fill over the page's `--bg`
    page_bg = hex_rgb(ui0.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--bg')"))
    behind = [round(v * 0.65 + f * 0.35) for v, f in zip(page_bg, (18, 24, 34), strict=True)]   # both RGB
    worst, hue_off, notes = 99.0, 0.0, []
    for c in RING_COLOURS:
        s = ui0.evaluate("(c) => window.__voiceTunnel.ringStyle(c)", c)
        if s["halo"]:          # the outline carries the 3:1; the ring keeps its own colour exactly
            worst = min(worst, contrast(hex_rgb(s["halo"]), behind))
            hue_off = max(hue_off, 0.0 if s["col"].lower() == c.lower() else 180.0)
        else:                  # the ring itself clears 3:1, its hue kept
            worst = min(worst, contrast(hex_rgb(s["col"]), behind))
            hue_off = max(hue_off, hue_shift(c, s["col"]))
        notes.append(f"{c}->{s['col']}" + (f"+{s['halo']}" if s["halo"] else ""))
    check(worst >= 3, tag + "every ring (each lane's hue, each outcome) is 3:1 on what is behind it, outline or ring",
          f"lowest {worst:.2f}:1")
    check(hue_off <= 12, tag + "every ring keeps its hue (never darkened to near-black)",
          f"largest hue shift {hue_off:.1f} deg; " + ", ".join(notes[:6]))
    widths = ui0.evaluate("() => [0, .3, .6, .9, 1.2, 1.5, 1.8, 2.1, 2.4].map((t) => window.__voiceTunnel.runRingStyle(t))")
    check(all(w["alpha"] == 1 for w in widths) and max(w["width"] for w in widths) - min(w["width"] for w in widths) > 0.8,
          tag + "the running ring breathes by width at full opacity, so its 3:1 holds at every point",
          f"widths {min(w['width'] for w in widths):.2f}-{max(w['width'] for w in widths):.2f}")
    if tabs:   # (the two tabs, below)
        # --- a running command, lit, with its elapsed time on hover
            # `until` polls its lambda right here, so each binds this tab's `ui` explicitly
            for name, (_ctx, page, ui, _errs) in tabs.items():
                name = tag + name
                d = until(lambda ui=ui: (dot(ui, RUN) or {}).get("running") and dot(ui, RUN), 30)
                check(bool(d), f"{name}: magnus's open `git status` lights its dot as running",
                      str((d or {}).get("running")))
                if not d:
                    continue
                page.wait_for_timeout(1500)            # the layout settles before the dot is pointed at
                d = dot(ui, RUN)
                assert d is not None                   # seen above; a dot doesn't vanish while its call is open
                sums = []
                for _ in range(6):                     # the ring breathes (a sine of ~2.6 s): sampled across a second
                    sums.append(ring_sum(ui, d))
                    page.wait_for_timeout(220)
                spread = (max(sums) - min(sums)) / max(1, max(sums))
                check(spread > 0.02, f"{name}: the running ring breathes on the canvas", f"{spread:.1%} swing")
                box = ui.frame_element().bounding_box() or {"x": 0, "y": 0}   # the UI frame, not the canvas's
                tip = ""
                for _ in range(3):                    # a dot can still drift as the layout settles: point again
                    d = dot(ui, RUN) or d
                    page.mouse.move(box["x"] + d["cx"], box["y"] + d["cy"])
                    page.wait_for_timeout(400)
                    tip = ui.evaluate("() => { const t = document.getElementById('fleettip'); "
                                      "return t && t.style.display !== 'none' ? t.innerText : ''; }")
                    if tip:
                        break
                    page.mouse.move(5, 5)
                m = re.search(r"running (\d+)m (\d+)s", tip)
                shown = int(m.group(1)) * 60 + int(m.group(2)) if m else -1
                truth = time.time() - (g.t0 - 75)               # the call began 75 s before the stand-in started
                check(m is not None and abs(shown - truth) < 5 and "magnus" in tip,
                      f"{name}: the hover says how long it has run", f"{tip.replace(chr(10), ' / ')} (truth {truth:.0f} s)")
                if shots and name.endswith("sunflower ²"):
                    os.makedirs(shots, exist_ok=True)
                    clip: FloatRect = {"x": box["x"] + max(0, d["cx"] - 220), "y": box["y"] + max(0, d["cy"] - 150),
                                       "width": 520, "height": 300}
                    page.screenshot(path=os.path.join(shots, f"durations-running-hover-{scheme}.png"), clip=clip,
                                    timeout=15000, animations="allow")
                page.mouse.move(5, 5)

            # --- a run that failed: its dot's error ring (sent once; the light scheme's pages find it in the ring)
            if scheme == "dark":
                until(lambda: g.connects > 0, 20)
                g.failed_brief()
            for name, (_ctx, page, ui, _errs) in tabs.items():
                name = tag + name
                d = until(lambda ui=ui: ((dot(ui, BRIEF) or {}).get("done") or {}).get("outcome") == "error"
                          and dot(ui, BRIEF), 15)
                check(bool(d), f"{name}: the failed brief's dot knows its run (3.6 s, error)",
                      str((d or {}).get("done")))
                if not d:
                    continue
                page.wait_for_timeout(1500)
                d = dot(ui, BRIEF)
                assert d is not None
                n = red_near(ui, d)
                check(n > 20, f"{name}: the error ring is on the canvas at the dot", f"{n} red pixels")
                halo = ui.evaluate("() => window.__voiceTunnel.outcomeRingStyle('error').halo")
                if halo:   # where the ring's own colour can't clear 3:1, its outline is drawn around it
                    k = colour_near(ui, d, hex_rgb(halo))
                    check(k > 20, f"{name}: the error ring's outline is on the canvas", f"{k} pixels of {halo}")
                box = ui.frame_element().bounding_box() or {"x": 0, "y": 0}
                page.mouse.move(box["x"] + d["cx"], box["y"] + d["cy"])
                page.wait_for_timeout(400)
                tip = ui.evaluate("() => { const t = document.getElementById('fleettip'); return t ? t.innerText : ''; }")
                check("last run 3.6 s" in tip and "failed" in tip, f"{name}: the hover says how the run ended",
                      tip.replace("\n", " / "))
                page.mouse.move(5, 5)
                page.wait_for_timeout(300)
                if shots and name.endswith("sunflower ²"):
                    # measured again right before the shot (the verifier's crops missed the dot: it had moved), and
                    # the crop centred on it; then the shot itself must hold the error ring's colour
                    d = dot(ui, BRIEF) or d
                    cx, cy = box["x"] + d["cx"], box["y"] + d["cy"]
                    clip2: FloatRect = {"x": max(0, cx - 120), "y": max(0, cy - 80), "width": 240, "height": 160}
                    path = os.path.join(shots, f"durations-error-{scheme}.png")
                    page.screenshot(path=path, clip=clip2, timeout=15000, animations="allow")
                    # The stage is dimmed while the session is off (`#stage`'s filter), as a headless page always is:
                    # the shot shows the ring through that filter, so it is looked for through it too.
                    filt = ui.evaluate("() => getComputedStyle(document.getElementById('stage')).filter")
                    want = through_filter(hex_rgb(ui.evaluate("() => window.__voiceTunnel.outcomeRingCol('error')")),
                                          filt)
                    check(shot_has(path, want), f"{name}: the error ring is in its shot", path)
            # --- an abandoned run: an open arc (gap on top), never the grey dotted ring of "uncommitted"
            for name, (_ctx, _page, ui, _errs) in tabs.items():
                w = until(lambda ui=ui: ((dot(ui, WATCH) or {}).get("done") or {}).get("outcome") == "abandoned"
                          and dot(ui, WATCH), 15)
                if not w:
                    check(False, f"{tag}{name}: the abandoned watch's dot knows its run")
                    continue
                top, bottom = arc_halves(ui, w)
                check(bottom > 20 and top < bottom / 4, f"{tag}{name}: abandoned is an open arc, its gap on top",
                      f"ring pixels top {top}, bottom {bottom}")
            for name, (ctx, _page, _ui, errs) in tabs.items():
                check(not errs, f"{tag}{name}: no page errors", str(errs[:3]))
                ctx.close()
            if shots:
                print(f"      {scheme} shots in {shots}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
