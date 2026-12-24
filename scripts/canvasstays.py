"""The canvas stays until an agent or he closes it, and `say` / `watch` say what he is looking at.

JJ: "the fact that the canvas hides when I speak, after I speak ... I would like you to
have control on when to show or hide the canvas." · "include feedback of whether the canvas is
open or not and what frame is focused right now so that you know what I'm seeing."

Drives the real CLI against a real server and real headless pages: a clip is synthesized and played, his
turn goes through the page's own message handler, his taps are clicks. What is checked is what the page
shows: the `canvasopen` class, the iframe's size, the camera's transform. `canvas_view` is compared with
that, and comes through `say` and `watch`.

    A  open, he speaks: stays through utterance, turn, reply, a plain clip; frame and camera don't move
    B  `say --show` opens it and it stays after the clip
    C  the agent's hide on the live lane; refused off-lane
    D  his tap wins both ways
    E  lane switch and back; a held `--show`; the frame filter; orb off and on; two pages; `?spectate`
    X  Escape, with the keyboard on the page and after a click into the canvas
    Y  the frame he was reading goes away: lands on what is left, unless he panned off on purpose
    W  the frame he is plainly looking at stays named: 1 px drag, wheel notch, lane back, canvas reload, session
       back, restart; and is null when it really isn't one frame
    S  "this frame": the board moves under a still camera after a look (the frame reflows shorter, a big frame
       lands) and the frame he was brought to stays named while it is the largest share of the view; his hand
       ends that
    F  layouts: desktop and phone, the close control reachable, the transcript back after it (shots)
    P  phone, portrait and landscape: the open canvas clears the lane row, a tap there switches and the
       canvas follows, the close control is reachable, and one tap brings the transcript back (shots)
    T  his fingers on a phone, real multi-touch: one finger pans and never zooms, two fingers zoom about their
       midpoint, on the agent canvas and the repo canvas; still so after a frame re-rendered under his finger
    L  a real `reload` of the UI frame and of the canvas iframe: same open state, lane, frame and camera, and
       `canvas_view` true after it; the shell and socket never notice. Also a restart. Runs its server from a
       copy of the code on --reload-port, so the push has a real change on disk and this checkout does not change.
       And a landscape phone's scrolled tree column stays where it was through the push (L18)
    G  a worker under a lead cannot close his view
    V  `canvas_view`: tap, pan, zoom-out, refused say, closed tab, hidden tab, two pages, headless, rates
    R  a restart: the canvas stays, and `canvas_view` is null until the page reports again

His page is told it is not a robot (`navigator.webdriver`, the user agent): a plain headless page is what
must not count, and one is opened to prove it. ISOLATED: its own COMMAND_BRIDGE_DIR, port 8788 by
default (never 8765), token `probe`. Below-normal priority. Not safe beside anything using that port.

    <venv python> scripts/canvasstays.py [--port 8788] [--shots DIR] [--only A,B] [--rest-s 65]
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any

import browser_low
import harness_voice

ROOT =os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "bin", "command-bridge-run.py")
LANE, OTHER, WORKER = "stay", "away", "helper"
HIS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/130.0.0.0 Safari/537.36")
NOT_A_ROBOT = "Object.defineProperty(navigator, 'webdriver', { get: () => false });"
# Catch the hooks the shell's UI frame attaches, so his turn goes through the page's own handler.
CATCH_HOOKS = r"""(() => {
  if (location.pathname !== '/ui' || !window.parent.cbShell) return;
  const orig = window.parent.cbShell.attach;
  window.parent.cbShell.attach = function (h) { window.__hooks = h; return orig.apply(this, arguments); };
})();"""

fails: list[str] = []


def check(ok: bool, label: str, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail != "" else ""), flush=True)
    if not ok:
        fails.append(label)


class Rig:
    def __init__(self, port: int, run: str = RUN) -> None:
        self.run = run
        self.port, self.base = port, f"http://127.0.0.1:{port}"
        self.dir = tempfile.mkdtemp(prefix="cb-canvasstays-")
        self.env = dict(os.environ, COMMAND_BRIDGE_DIR=self.dir, **harness_voice.env(),
                        COMMAND_BRIDGE_ENV_FILE=os.path.join(self.dir, "no-such.env"))
        self.server: subprocess.Popen | None = None
        self.start()

    def start(self) -> None:
        self.server = subprocess.Popen([sys.executable, self.run, "serve", "--port", str(self.port), "--token", "probe"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env)
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base}/status?token=probe", timeout=3):
                    return
            except OSError:
                time.sleep(0.3)
        raise SystemExit("server did not come up")

    def cli(self, *a: str) -> dict:
        out = subprocess.run([sys.executable, self.run, *a], capture_output=True, text=True, env=self.env, timeout=180)
        try:
            return json.loads(out.stdout)
        except ValueError:
            return {"raw": out.stdout[-400:], "err": out.stderr[-400:], "rc": out.returncode}

    def folder(self, lane: str) -> str:
        with urllib.request.urlopen(f"{self.base}/canvas/status?lane={lane}&token=probe", timeout=10) as r:
            return json.loads(r.read())["folder"]

    def draw(self, lane: str, fid: str, w: int = 520, h: int = 320) -> None:
        folder = self.folder(lane)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, fid + ".html"), "w", encoding="utf-8") as fh:
            fh.write(f'<div style="width:{w}px;height:{h}px;background:#cde;font-size:22px">{fid}</div>')

    def view(self) -> Any:
        with urllib.request.urlopen(f"{self.base}/page/view?token=probe", timeout=10) as r:
            return json.loads(r.read()).get("view")

    def down(self) -> None:
        self.cli("stop")
        if self.server:
            try:
                self.server.wait(15)
            except subprocess.TimeoutExpired:
                self.server.terminate()


class His:
    """One of his pages: the shell, the UI frame in it and the canvas frame in that."""

    def __init__(self, browser, base: str, w: int = 1440, h: int = 900, url: str = "/?token=probe",
                 robot: bool = False, mic: bool = True, touch: bool = False) -> None:
        kw: dict = {} if robot else {"user_agent": HIS_UA}
        if touch:   # a phone's touchscreen, so CDP touches reach the page as real multi-touch
            kw.update(has_touch=True, is_mobile=True, device_scale_factor=2)
        self.ctx = browser.new_context(viewport={"width": w, "height": h}, **kw)
        if not robot:
            self.ctx.add_init_script(NOT_A_ROBOT)
        self.ctx.add_init_script(CATCH_HOOKS)
        self.page = self.ctx.new_page()
        self.reports: list[dict] = []
        self.page.on("request", self._seen)
        self.page.goto(base + url, wait_until="load")
        self.page.wait_for_timeout(1500)
        self.ui = next(f for f in self.page.frames if "/ui" in f.url)
        self.canvas = next(f for f in self.page.frames if "/canvas" in f.url)
        if mic:
            # `#power`: the single orb was retired (0cff352c), so its click found nothing and every scenario died here.
            self.ui.evaluate("() => (document.getElementById('power') || document.getElementById('orb')).click()")
            self.ui.wait_for_function("() => window.__voiceTunnel && window.__voiceTunnel.connected === true",
                                      timeout=30000)
            self.ui.evaluate("() => window.__voiceTunnel.signal('muted', true)")
            self.page.wait_for_timeout(600)

    def _seen(self, req) -> None:
        if "/page/view" in req.url and req.method == "POST":
            try:
                self.reports.append(json.loads(req.post_data or "{}"))
            except ValueError:
                self.reports.append({})

    def is_open(self) -> bool:
        return self.ui.evaluate("() => document.body.classList.contains('canvasopen')")

    def shows(self) -> dict:
        """What is on his screen, read from the page, never from what the server asked for."""
        return {"open": self.is_open(),
                "iframe_w": self.ui.evaluate("() => document.getElementById('sharecanvas').offsetWidth"),
                **self.canvas.evaluate("""() => {
                    const v = document.getElementById('view').getBoundingClientRect();
                    return { camera: getComputedStyle(document.getElementById('stage')).transform,
                             places: Object.fromEntries([...document.querySelectorAll('.card[data-frame]')]
                               .filter((c) => c.offsetWidth).map((c) => [c.dataset.frame, [c.offsetLeft, c.offsetTop]])),
                             cards: [...document.querySelectorAll('.card[data-frame]')].filter((c) => {
                               const r = c.getBoundingClientRect();
                               return v.width && r.right > v.left && r.left < v.right
                                      && r.bottom > v.top && r.top < v.bottom; }).map((c) => c.dataset.frame) }; }""")}

    def turn(self, lane: str, n: int) -> None:
        """A final turn through the page's own handler, as the socket delivers it."""
        self.ui.evaluate("""([lane, n]) => window.__hooks.message(JSON.stringify(
            { type: 'turn', id: 900000 + n, text: 'a thing he said', addressed: true, lane }))""", [lane, n])

    def speaking(self, on: bool) -> None:
        self.ui.evaluate("(on) => window.__voiceTunnel.signal('speaking', on)", on)

    def tap_close(self) -> None:
        self.ui.click("#canvasclose")

    def tap_open(self, lane: str) -> None:
        # The button appears once the lane activity push has said this lane has a frame. That push reads
        # the fleet registry, which a scratch server does not have: say it through the page's own handler.
        # (A real push landing in between says otherwise, and the card is rebuilt: so say it until it holds.)
        self.ui.wait_for_function("""(l) => {
            if (document.querySelector(`[data-open-lane="${l}"]`)) return true;
            window.__hooks.message(JSON.stringify(
              { type: 'lane_activity', server_epoch: Date.now() / 1000, lanes: { [l]: { has_frame: true } } }));
            window.__hooks.applyLaneOrbs();
            return !!document.querySelector(`[data-open-lane="${l}"]`); }""", arg=lane, timeout=15000)
        # A finger arrives before its click, and the button is off screen in some layouts, so both by hand.
        self.ui.evaluate("""(l) => { const b = document.querySelector(`[data-open-lane="${l}"]`);
            b.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })); b.click(); }""", lane)

    def wait(self, ms: int) -> None:
        self.page.wait_for_timeout(ms)

    def close(self) -> None:
        """A tab closing: its documents go away, and say so."""
        self.page.goto("about:blank")
        self.page.wait_for_timeout(400)   # a real browser outlives its tab: the goodbye is on the wire
        self.ctx.close()

    def die(self) -> None:
        """A crash, or a phone out of signal: gone without a word."""
        self.ctx.close()


def settle(rig: Rig, p: His, lane: str = LANE) -> None:
    """Back to a known start: him on `lane`, the canvas closed, nothing still playing to land on the next
    check. A blocking `say` returns before its clip has finished, so the next step has to wait for that."""
    rig.cli("lane", "switch", lane)
    rig.cli("canvas", "close", "--lane", lane)
    quiet(p)
    p.wait(500)


def quiet(p: His) -> None:
    """Until his page has no clip playing or queued."""
    p.page.wait_for_function(
        "() => { const s = window.cbShell.state; return !s.playing && !(s.clipQueue || []).length; }", timeout=60000)


def holds(p: His, want: bool, past_ms: int = 4000) -> list:
    """Watch his page in real time until the clip has ended and `past_ms` more: every moment it was not `want`.
    The rules being watched for run off a clip's END, which can be several seconds after `say` returns."""
    wrong, t0, calm = [], time.time(), None
    while time.time() - t0 < 60:
        if p.is_open() != want:
            wrong.append(round(time.time() - t0, 1))
        busy = p.page.evaluate("() => { const s = window.cbShell.state; return s.playing || (s.clipQueue || []).length > 0; }")
        calm = None if busy else (calm or time.time())
        if calm and (time.time() - calm) * 1000 >= past_ms:
            break
        p.wait(100)
    return wrong


def scenario_a(rig: Rig, p: His) -> None:
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1500)
    start = p.shows()
    check(start["open"] and start["iframe_w"] > 40, "A0 the look opened it", start["open"])
    p.speaking(True)
    p.wait(1200)
    check(p.shows() == start, "A1 stays, unmoved, while he speaks")
    p.speaking(False)
    p.turn(LANE, 1)
    p.wait(2200)
    check(p.shows() == start, "A2 stays, unmoved, when the turn lands")
    out = rig.cli("say", "--lane", LANE, "Here is a reply with no frame on it.")
    check(out.get("spoke") is True, "A3 the plain clip really played", out.get("spoke", out))
    check(p.shows() == start, "A4 stays, unmoved, through the agent's reply")
    wrong = holds(p, True)      # past the old 1.5 s close after a clip's end, in real time
    check(not wrong and p.shows() == start, "A5 stays, unmoved, past the clip's real end", wrong)
    p.turn(LANE, 2)             # the old hold's "ruling": his first turn after the clip closed it
    p.wait(1500)
    check(p.shows() == start, "A6 stays, unmoved, on his next turn: this one used to close it")


def scenario_b(rig: Rig, p: His) -> None:
    settle(rig, p)
    check(not p.is_open(), "B0 starts closed")
    out = rig.cli("say", "--lane", LANE, "--show", "fb", "This one is about the second frame.")
    check(out.get("spoke") is True, "B1 the clip played", out.get("spoke", out))
    check(p.is_open(), "B2 `say --show` opened it")
    wrong = holds(p, True)
    s = p.shows()
    check(not wrong and s["open"] and "fb" in s["cards"], "B3 still open on that frame past the clip's real end", [wrong, s["cards"]])
    p.turn(LANE, 3)
    p.wait(1000)
    check(p.is_open(), "B4 still open after his next turn")


def scenario_c(rig: Rig, p: His) -> None:
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1200)
    out = rig.cli("canvas", "close", "--lane", LANE)
    p.wait(500)
    check(out.get("ok") is True and out.get("delivered_to", 0) >= 1 and not p.is_open(),
          "C1 the agent's hide closes it on the live lane", out)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1200)
    start = p.shows()
    rig.cli("lane", "add", OTHER)
    out = rig.cli("canvas", "close", "--lane", OTHER)
    p.wait(700)
    check(out.get("code") == "off_lane" and "command-bridge" in str(out.get("remedy")),
          "C2 off his lane the hide is refused, with a remedy", {k: out.get(k) for k in ("code", "remedy")})
    check(p.shows() == start, "C3 ...and his view did not move")
    out = rig.cli("canvas", "open", "--lane", OTHER)
    check(out.get("code") == "off_lane", "C4 off his lane `canvas open` is refused too, not a silent ok", out.get("code"))


def scenario_d(rig: Rig, p: His) -> None:
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1200)
    p.tap_close()
    p.wait(400)
    check(not p.is_open(), "D1 his tap closes it")
    rig.cli("say", "--lane", LANE, "A plain clip after he closed it.")
    wrong = holds(p, False, 2000)
    check(not wrong, "D2 the next plain clip does not reopen it", wrong)
    # A look's flag must not outlive the look, or this plain clip reopens: closed on ANOTHER lane, it isn't cleared.
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1000)
    rig.cli("lane", "switch", OTHER)
    p.wait(600)
    p.tap_close()
    p.wait(300)
    rig.cli("lane", "switch", LANE)
    p.wait(600)
    rig.cli("say", "--lane", LANE, "A plain clip back on this lane.")
    wrong = holds(p, False, 2000)
    check(not wrong, "D2b a show already made leaves nothing for a later plain clip to reopen", wrong)
    rig.cli("say", "--lane", LANE, "--show", "fa", "An agent showing this on purpose.")
    check(p.is_open(), "D3 an agent's next `say --show` does: that is an explicit act")
    settle(rig, p)
    p.tap_open(LANE)
    p.wait(900)
    check(p.is_open(), "D4 his tap opens it")
    rig.cli("say", "--lane", LANE, "A plain clip while he has it open.")
    wrong = holds(p, True, 2500)
    check(not wrong, "D5 a plain clip does not close what he opened", wrong)
    rig.cli("canvas", "close", "--lane", LANE)
    p.wait(400)
    check(not p.is_open(), "D6 an agent's hide closes what he opened: last act wins, and his tap is one away")

    # Closed after the say was sent: that clip must not undo it.
    for i in range(3):
        settle(rig, p)
        rig.cli("say", "--lane", LANE, "--now", "--show", "fb", "This clip was sent before he closed the canvas, and it must leave it closed.")
        p.ui.wait_for_function("() => document.body.classList.contains('canvasopen')", timeout=15000)
        p.tap_close()
        wrong = holds(p, False)
        check(not wrong, f"D7.{i} his tap before the first word holds, past the clip's end", wrong)
    for i in range(3):
        settle(rig, p)
        rig.cli("say", "--lane", LANE, "--show", "fb", "Sent, returned, and then the agent hides it again.")
        rig.cli("canvas", "close", "--lane", LANE)
        wrong = holds(p, False)
        check(not wrong, f"D8.{i} `canvas close` right after `say` returns holds", wrong)
    rig.cli("say", "--lane", LANE, "--show", "fb", "A new say, after that close.")
    check(p.is_open(), "D9 a say sent AFTER the close does open it")
    quiet(p)
    # The same with marks: its cue goes out after synthesis, so a tap can land before it.
    settle(rig, p)
    got: dict = {}
    t = threading.Thread(target=lambda: got.update(rig.cli(
        "say", "--lane", LANE, "--show", "fb", "This one [point:fb]points at the frame while it is being said to him.")))
    t.start()
    p.ui.wait_for_function("() => document.body.classList.contains('canvasopen')", timeout=15000)
    p.tap_close()
    t.join(60)
    wrong = holds(p, False)
    check(not wrong, "D10 a say with marks, closed before its cue: stays closed", [wrong, got.get("deixis")])


def scenario_e(rig: Rig, p: His, browser) -> None:
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fb", "--look")
    p.wait(1200)
    here = p.shows()
    rig.draw(OTHER, "fo")
    p.wait(1500)
    rig.cli("lane", "switch", OTHER)
    p.wait(1500)
    there = p.shows()
    check(there["open"] and "fo" in there["cards"], "E1 switching with it open: it stays open, on that lane's frames",
          there["cards"])
    rig.cli("lane", "switch", LANE)
    p.wait(1500)
    back = p.shows()
    check(back["open"] and back["camera"] == here["camera"], "E2 switching back: open, the camera where he left it",
          {"before": here["camera"], "after": back["camera"]})

    settle(rig, p)
    rig.cli("lane", "switch", LANE)
    rig.cli("canvas", "close", "--lane", LANE)
    p.wait(300)
    out = rig.cli("say", "--lane", OTHER, "--show", "fo", "A held clip about my frame.")
    check(out.get("spoke") == "held", "E3 the clip was held off-lane", out.get("spoke", out))
    check(not p.is_open(), "E4 ...and held, it moved nothing")
    rig.cli("lane", "switch", OTHER)
    p.wait(6000)
    s = p.shows()
    check(s["open"] and "fo" in s["cards"], "E5 the held `--show` opens it when he comes back", s["cards"])
    wrong = holds(p, True, 2500)
    check(not wrong, "E6 ...and it stays past that clip's end", wrong)
    rig.cli("lane", "switch", LANE)
    p.wait(800)
    check(p.is_open(), "E7 ...and across the switch away")

    # A close on the lane he is on says nothing about a clip held for another.
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1000)
    out = rig.cli("say", "--lane", OTHER, "--show", "fo", "A clip held while he closes this lane's canvas.")
    check(out.get("spoke") == "held", "E7b held", out.get("spoke", out))
    p.tap_close()
    p.wait(300)
    rig.cli("lane", "switch", OTHER)
    p.wait(5000)
    check(p.is_open(), "E7c that held `--show` still opens when he comes back")
    quiet(p)

    # A frame gone while open: the last one on its lane, by the file going away (what the filter does).
    settle(rig, p)
    rig.cli("lane", "add", "lone")
    rig.draw("lone", "only")
    p.wait(1500)
    rig.cli("lane", "switch", "lone")
    rig.cli("point", "--lane", "lone", "only", "--look")
    p.wait(1500)
    os.remove(os.path.join(rig.folder("lone"), "only.html"))
    p.wait(3500)
    s = p.shows()
    check(s["open"] and s["iframe_w"] > 40, "E8 its last frame leaving does not close the canvas", s)
    v = rig.view()
    check(isinstance(v, dict) and v["open"] is True and v["frame"] is None,
          "E9 ...and canvas_view says open, on nothing", v)
    rig.cli("lane", "remove", "lone")

    # Orb off and on.
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1200)
    start = p.shows()
    p.ui.evaluate("() => document.getElementById('power').click()")
    p.wait(1200)
    check(p.shows() == start, "E10 orb off: stays, unmoved")
    check((rig.view() or {}).get("frame") == "fa", "E11 orb off: canvas_view still says what the page shows", rig.view())
    p.ui.evaluate("() => document.getElementById('power').click()")
    p.wait(1500)
    check(p.shows() == start, "E12 orb on: stays, unmoved")
    p.ui.evaluate("() => window.__voiceTunnel.signal('muted', true)")

    # A second page.
    two = His(browser, rig.base, mic=False)
    try:
        settle(rig, p)
        rig.cli("point", "--lane", LANE, "fa", "--look")
        p.wait(1400)
        check(p.is_open() and two.is_open(), "E13 two pages: an agent's look opens both")
        two.tap_close()
        p.wait(400)
        check(p.is_open() and not two.is_open(), "E14 two pages: his tap is that page's alone")
        rig.cli("canvas", "close", "--lane", LANE)
        p.wait(400)
        check(not p.is_open() and not two.is_open(), "E15 two pages: an agent's hide closes both")
    finally:
        two.close()

    # ?spectate never drives his lane.
    # Told it is no robot, as his page is: the only thing keeping it from reporting is that it is `?spectate`.
    spec = His(browser, rig.base, url="/?token=probe&spectate=1", mic=False)
    try:
        rig.cli("lane", "switch", LANE)
        p.wait(300)
        spec.tap_open(OTHER)   # a real tap on its button: this is what once pulled him off his lane
        p.wait(800)
        check(spec.is_open(), "E15b ...the tap did reach the `?spectate` page's handler")
        with urllib.request.urlopen(f"{rig.base}/status?token=probe", timeout=10) as r:
            live = json.loads(r.read()).get("live_lane") or json.loads(urllib.request.urlopen(f"{rig.base}/canvas/status?token=probe").read())["live_lane"]
        check(live == LANE, "E16 a tap on a `?spectate` page does not move his lane", live)
        check(not spec.reports, "E17 a `?spectate` page never reports", len(spec.reports))
    finally:
        spec.close()


def scenario_f(rig: Rig, p: His, browser, shots: str) -> None:
    def shot(page: His, name: str) -> None:
        if shots:
            page.page.screenshot(path=os.path.join(shots, name))

    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1200)
    rig.cli("say", "--lane", LANE, "The desktop, open, after a clip.")
    p.wait(2200)
    check(p.is_open(), "F1 desktop: open after a clip")
    shot(p, "desktop-open.png")
    tr = p.ui.evaluate("""() => { const l = document.getElementById('log').getBoundingClientRect(),
                                     c = document.getElementById('sharecanvas').getBoundingClientRect();
                                  return { log_w: l.width, log_left: l.left, canvas_right: c.right }; }""")
    check(tr["log_w"] > 100 and tr["canvas_right"] <= tr["log_left"] + 1, "F2 desktop: the transcript stays beside it", tr)

    phone = His(browser, rig.base, 390, 844, mic=False)
    try:
        rig.cli("point", "--lane", LANE, "fa", "--look")
        phone.wait(1600)
        check(phone.is_open(), "F3 phone: open")
        hit = phone.ui.evaluate("""() => { const b = document.getElementById('canvasclose').getBoundingClientRect();
            const el = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
            return { w: b.width, h: b.height, top: b.top, right: b.right,
                     on: !!(el && el.closest('#canvasclose')), vw: innerWidth, vh: innerHeight }; }""")
        check(hit["on"] and hit["w"] >= 24 and hit["h"] >= 24 and 0 <= hit["top"] < hit["vh"] and hit["right"] <= hit["vw"],
              "F4 phone: the close control is on screen, on top, and big enough", hit)
        shot(phone, "phone-open.png")
        phone.tap_close()
        phone.wait(500)
        log = phone.ui.evaluate("""() => { const l = document.getElementById('log'); const r = l.getBoundingClientRect();
            return { hidden: l.hidden, h: r.height, bottom: r.bottom, vh: innerHeight, sc: document.getElementById('sharecanvas').offsetWidth }; }""")
        check(not phone.is_open() and log["sc"] == 0 and not log["hidden"] and log["h"] > 0 and log["bottom"] <= log["vh"] + 1,
              "F5 phone: one tap and the transcript is back", log)
        shot(phone, "phone-closed.png")
    finally:
        phone.close()


def scenario_p(rig: Rig, browser, shots: str) -> None:
    """The phone: the open canvas leaves the lane row visible and tappable (JJ: "never cover the
    agent cards"; magnus). A real click at the dot's own coordinates, so what is on top wins."""
    settle_lane = """(l) => { const b = document.querySelector(`#orbs button[data-lane="${l}"]`);
        if (!b) return null; const r = b.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
        const el = document.elementFromPoint(x, y);
        return { x, y, top: r.top, bottom: r.bottom, left: r.left, right: r.right, w: r.width, h: r.height,
                 on: !!(el && el.closest(`button[data-lane="${l}"]`)), hit: el ? el.id || el.tagName : null }; }"""
    canvas_box = """() => { const c = document.getElementById('sharecanvas').getBoundingClientRect(),
        b = document.getElementById('canvasclose').getBoundingClientRect(),
        el = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
        return { top: c.top, left: c.left, right: c.right, bottom: c.bottom, close_on: !!(el && el.closest('#canvasclose')),
                 close_top: b.top, close_right: b.right, vw: innerWidth, vh: innerHeight }; }"""

    def live() -> str:
        with urllib.request.urlopen(f"{rig.base}/canvas/status?token=probe", timeout=10) as r:
            return json.loads(r.read())["live_lane"]

    rig.cli("lane", "switch", LANE)
    rig.cli("say", "--lane", LANE, "A clip, so the transcript has something on it.")   # an empty one has no height
    for name, w, h in (("portrait", 390, 844), ("landscape", 844, 390), ("small-landscape", 667, 375)):
        rig.cli("lane", "switch", LANE)
        phone = His(browser, rig.base, w, h, mic=False)
        try:
            rig.cli("canvas", "close", "--lane", LANE)
            rig.cli("point", "--lane", LANE, "fa", "--look")
            phone.wait(1800)
            check(phone.is_open(), f"P1 {name}: open")
            row = phone.ui.evaluate(settle_lane, OTHER)
            box = phone.ui.evaluate(canvas_box)
            if phone and shots:
                phone.page.screenshot(path=os.path.join(shots, f"phone-{name}-open.png"))
            check(bool(row) and row["on"], f"P2 {name}: the other lane's control is on top with the canvas open", {"row": row})
            clear = bool(row) and (row["bottom"] <= box["top"] + 1 or row["right"] <= box["left"] + 1)
            check(clear, f"P3 {name}: the canvas sits clear of the lane row", {"row": row, "canvas": box})
            check(box["close_on"] and 0 <= box["close_top"] < box["vh"] and box["close_right"] <= box["vw"],
                  f"P4 {name}: the close control is on screen and on top", box)
            check(box["bottom"] - box["top"] > 150, f"P5 {name}: the canvas still has room to read", box)
            if row:
                phone.page.mouse.click(row["x"], row["y"])
                phone.wait(1500)
                s = phone.shows()
                check(live() == OTHER, f"P6 {name}: a tap there switches his lane without closing first", live())
                check(s["open"] and "fo" in s["cards"], f"P7 {name}: the canvas stays open and follows the lane", s["cards"])
                v = rig.view()
                check(isinstance(v, dict) and v["open"] is True and v["lane"] == OTHER, f"P8 {name}: canvas_view follows", v)
                if shots:
                    phone.page.screenshot(path=os.path.join(shots, f"phone-{name}-switched.png"))
            # No keyboard on a phone: the route to the transcript is his finger on the close control.
            b = phone.ui.evaluate("() => { const r = document.getElementById('canvasclose').getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; }")
            phone.page.mouse.click(b[0], b[1])
            phone.wait(600)
            rig.cli("lane", "switch", LANE)   # the transcript follows the lane, and this lane has the clip
            phone.wait(900)
            log = phone.ui.evaluate("""() => { const l = document.getElementById('log'), r = l.getBoundingClientRect();
                return { hidden: l.hidden, h: r.height, top: r.top, bottom: r.bottom, vh: innerHeight,
                         rows: [...l.querySelectorAll('.row')].filter((e) => e.offsetHeight > 0).length }; }""")
            check(not phone.is_open() and not log["hidden"] and log["rows"] >= 1 and log["top"] < log["vh"] and log["bottom"] <= log["vh"] + 1,
                  f"P9 {name}: one tap and the transcript is on screen", log)
            if shots:
                phone.page.screenshot(path=os.path.join(shots, f"phone-{name}-closed.png"))
        finally:
            phone.close()


def scenario_t(rig: Rig, browser, shots: str) -> None:
    """His fingers on a phone (JJ: "It's right now responding to just one finger. I cannot
    pan around. If I just move with one finger, it zooms, and two fingers does nothing."). Real multi-touch through
    CDP, on the agent canvas and on the repo canvas: one finger pans and never zooms, two fingers zoom about their
    midpoint. Then the case that broke it: his finger on a card while the agent rewrites that frame. The card is
    re-rendered under the finger, its lift never reaches #view, and the pinch tracker kept a ghost finger."""
    cam = """() => { const m = new DOMMatrix(getComputedStyle(document.getElementById('stage')).transform);
        return [m.a, m.e, m.f]; }"""
    for name, w, h in (("portrait", 390, 844), ("landscape", 844, 390)):
        rig.cli("lane", "switch", LANE)
        rig.cli("canvas", "close", "--lane", LANE)
        phone = His(browser, rig.base, w, h, mic=False, touch=True)
        try:
            cdp = phone.ctx.new_cdp_session(phone.page)

            # These run only inside this iteration; each binds this iteration's phone, name and CDP session.
            def send(kind: str, pts: list, cdp=cdp) -> None:
                cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [
                    {"x": x, "y": y, "id": i} for i, (x, y) in pts]})

            def gesture(steps: list, phone=phone) -> None:
                send("touchStart", steps[0])
                phone.wait(30)
                for s in steps[1:]:
                    send("touchMove", s)
                    phone.wait(20)
                send("touchEnd", [])
                phone.wait(300)

            def drag(x: float, y: float, dx: float, dy: float) -> None:
                gesture([[(1, (x + dx * i / 10, y + dy * i / 10))] for i in range(11)])

            def pinch(x: float, y: float, d0: float, d1: float) -> None:
                gesture([[(1, (x - d / 2, y)), (2, (x + d / 2, y))] for d in [d0 + (d1 - d0) * i / 10 for i in range(11)]])

            def view_off(phone=phone) -> list:
                o = phone.ui.evaluate("() => { const r = document.getElementById('sharecanvas').getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; }")
                v = phone.canvas.evaluate("() => { const r = document.getElementById('view').getBoundingClientRect(); return [r.left, r.top]; }")
                return [o[0] + v[0], o[1] + v[1], o[2], o[3], o[0], o[1]]

            def pans(label: str, phone=phone, name=name) -> None:
                v = view_off()
                x, y = v[4] + v[2] / 2, v[5] + v[3] / 2
                a = phone.canvas.evaluate(cam)
                drag(x, y, 60, 40)
                b = phone.canvas.evaluate(cam)
                check(abs(b[0] - a[0]) < 1e-3 and abs(b[1] - a[1] - 60) < 2 and abs(b[2] - a[2] - 40) < 2,
                      f"T {name} {label}: one finger pans the agent canvas by its own travel and does not zoom",
                      {"before": a, "after": b})

            # The stage's own box on screen: its top-left is where canvas point (0, 0) is drawn.
            origin = "() => { const r = document.getElementById('stage').getBoundingClientRect(); return [r.left, r.top]; }"

            def pinches(label: str, phone=phone, name=name, origin=origin) -> None:
                v = view_off()
                x, y = v[4] + v[2] / 2, v[5] + v[3] / 2
                a = phone.canvas.evaluate(cam)
                o = phone.canvas.evaluate(origin)
                mx, my = x - v[4], y - v[5]   # the midpoint in the canvas document's coordinates
                wx, wy = (mx - o[0]) / a[0], (my - o[1]) / a[0]   # the canvas point under the fingers' midpoint
                pinch(x, y, 60, 180)
                b = phone.canvas.evaluate(cam)
                o2 = phone.canvas.evaluate(origin)
                drift = ((o2[0] + wx * b[0] - mx) ** 2 + (o2[1] + wy * b[0] - my) ** 2) ** 0.5
                # 8 px: a clean x3 pinch leaves 5.7 px on 8381d21 with or without the ghost fix (unexplained,
                # not what he reported); the ghost leaves ~48 px and a x1.2 zoom.
                check(2.6 < b[0] / a[0] < 3.4 and drift < 8,
                      f"T {name} {label}: two fingers zoom the agent canvas x3 about their midpoint",
                      {"zoom": round(b[0] / a[0], 3), "midpoint_drift_px": round(drift, 1)})

            rig.cli("point", "--lane", LANE, "fa", "--look")
            phone.wait(1800)
            check(phone.is_open(), f"T {name}: the agent canvas is open")
            reports = len(phone.reports)
            pans("fresh")
            phone.wait(1200)
            check(any(r.get("touch") for r in phone.reports[reports:]),
                  f"T {name}: his touch on the canvas is still reported (canvas_view's touch)", phone.reports[reports:][-2:])
            pinches("fresh")
            # His finger on a card while the agent rewrites that frame: the card re-renders under the finger.
            v = view_off()
            c = phone.canvas.evaluate("""() => { const r = document.querySelector('.card[data-frame="fa"]').getBoundingClientRect();
                return [r.left + r.width / 2, r.top + r.height / 2]; }""")
            send("touchStart", [(1, (v[4] + c[0], v[5] + c[1]))])
            phone.wait(100)
            rig.draw(LANE, "fa", 520, 330)
            phone.wait(2500)
            send("touchEnd", [])
            phone.wait(400)
            pans("after the frame under his finger re-rendered")
            pinches("after the frame under his finger re-rendered")
            if shots:
                phone.page.screenshot(path=os.path.join(shots, f"touch-{name}-agent.png"))
            # His tap still wins: the close control under his finger closes it.
            b = phone.ui.evaluate("() => { const r = document.getElementById('canvasclose').getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; }")
            gesture([[(1, (b[0], b[1]))]])
            phone.wait(600)
            check(not phone.is_open(), f"T {name}: his tap on the close control closes it")
            # The repo canvas, the same two gestures.
            fv = "() => { const v = window.__voiceTunnel.fleet.view; return [v.k, v.cx, v.cy]; }"
            r = phone.ui.evaluate("() => { const r = document.getElementById('fleetcanvas').getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; }")
            x, y = r[0] + r[2] * 0.6, r[1] + r[3] * 0.5
            a = phone.ui.evaluate(fv)
            drag(x, y, 60, 40)
            b2 = phone.ui.evaluate(fv)
            check(abs(b2[0] - a[0]) < 1e-3 and abs(b2[1] - a[1] - 60) < 2 and abs(b2[2] - a[2] - 40) < 2,
                  f"T {name}: one finger pans the repo canvas and does not zoom", {"before": a, "after": b2})
            pinch(x, y, 60, 120)
            b3 = phone.ui.evaluate(fv)
            check(b3[0] > b2[0] * 1.5, f"T {name}: two fingers zoom the repo canvas", {"before": b2, "after": b3})
            if shots:
                phone.page.screenshot(path=os.path.join(shots, f"touch-{name}-repo.png"))
        finally:
            phone.close()
            rig.draw(LANE, "fa")


def scenario_x(rig: Rig, p: His) -> None:
    """Escape, with the keyboard wherever it happens to be, because the canvas is open far more now."""
    settle(rig, p)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1000)
    p.ui.click("#power", trial=True)   # nothing pressed: the UI frame has the keyboard
    p.page.keyboard.press("Escape")
    p.wait(300)
    check(not p.is_open(), "X1 Escape closes it with the keyboard on the page")
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1000)
    box = p.ui.locator("#sharecanvas").bounding_box()
    assert box is not None
    p.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    p.wait(200)
    check(p.is_open(), "X2 a click into the canvas leaves it open")
    p.page.keyboard.press("Escape")
    p.wait(300)
    check(not p.is_open(), "X3 Escape closes it after a click into the canvas")


def scenario_y(rig: Rig, p: His) -> None:
    """The frame he was looking at goes away, with others on the lane: the canvas must not sit there blank."""
    lane = "gap"
    rig.cli("lane", "add", lane)
    rig.draw(lane, "keep")
    rig.draw(lane, "gone")
    rig.draw(lane, "gone2")
    p.wait(2000)
    settle(rig, p, lane)
    rig.cli("point", "--lane", lane, "gone", "--look")
    p.wait(1500)
    check((rig.view() or {}).get("frame") == "gone", "Y0 reading it", rig.view())
    # Off screen goes first: nothing he is looking at changed, so the camera has no business moving.
    far = rig.folder(lane)
    before = p.shows()
    onscreen = set(before["cards"])
    leave = next((f for f in ("keep", "gone2") if f not in onscreen), None)
    if leave:
        os.remove(os.path.join(far, leave + ".html"))
        p.wait(1500)
        check(p.shows()["camera"] == before["camera"], "Y1 a frame off screen leaving moves nothing", leave)
        rig.draw(lane, leave)
        p.wait(1500)
    os.remove(os.path.join(far, "gone.html"))
    p.wait(2500)
    s, v = p.shows(), rig.view()
    check(s["open"] and bool(s["cards"]), "Y2 it lands on what is left, not on nothing", s)
    check(isinstance(v, dict) and v["open"] is True and v["frame"] in ("keep", "gone2"), "Y3 canvas_view names it", v)
    # Panned off on purpose, then a frame elsewhere leaving: his blank view is his.
    box = p.ui.locator("#sharecanvas").bounding_box()
    assert box is not None
    for _ in range(3):
        p.page.mouse.move(box["x"] + 30, box["y"] + 30)
        p.page.mouse.down()
        p.page.mouse.move(box["x"] + box["width"] - 60, box["y"] + box["height"] - 100, steps=6)
        p.page.mouse.up()
    p.wait(700)
    blank = p.shows()
    check(not blank["cards"], "Y4 panned onto nothing", blank["cards"])
    os.remove(os.path.join(far, "gone2.html"))
    p.wait(1500)
    check(p.shows()["camera"] == blank["camera"], "Y5 a frame leaving does not take him off where he panned to")
    # While he is on another lane, and while the canvas is closed.
    rig.draw(lane, "gone3")
    p.wait(1500)
    rig.cli("point", "--lane", lane, "gone3", "--look")
    p.wait(1500)
    rig.cli("lane", "switch", LANE)
    p.wait(800)
    os.remove(os.path.join(far, "gone3.html"))
    p.wait(1200)
    rig.cli("lane", "switch", lane)
    p.wait(1500)
    check(bool(p.shows()["cards"]), "Y6 the frame left while he was away: back here is not blank", p.shows()["cards"])
    rig.draw(lane, "gone4")
    p.wait(1500)
    rig.cli("point", "--lane", lane, "gone4", "--look")
    p.wait(1500)
    p.tap_close()
    p.wait(300)
    os.remove(os.path.join(far, "gone4.html"))
    p.wait(1200)
    rig.cli("canvas", "open", "--lane", lane)
    p.wait(1500)
    check(bool(p.shows()["cards"]), "Y7 the frame left while the canvas was closed: opening it is not blank", p.shows()["cards"])
    rig.cli("lane", "switch", LANE)
    rig.cli("lane", "remove", lane)
    p.wait(500)


def scenario_w(rig: Rig, p: His) -> None:
    """The frame he is plainly looking at stays named. Two tall frames both on screen, the verifier's picture:
    the shares come out about equal (0.298 v 0.288), so a rule that compares them flips on a pixel."""
    lane = "wob"
    rig.cli("lane", "add", lane)
    rig.draw(lane, "home", 400, 1000)    # brought to it: narrow enough that the neighbour fills the rest
    rig.draw(lane, "next", 1000, 1400)
    p.wait(2000)
    settle(rig, p, lane)
    rig.cli("point", "--lane", lane, "home", "--look")
    p.wait(1600)
    want = {"open": True, "lane": lane, "frame": "home"}
    check(rig.view() == want, "W0 looked at", rig.view())
    box = p.ui.locator("#sharecanvas").bounding_box()
    assert box is not None
    mid = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    p.page.mouse.move(*mid)
    p.page.mouse.down()
    p.page.mouse.move(mid[0] + 1, mid[1], steps=1)
    p.page.mouse.up()
    p.wait(800)
    check(rig.view() == want, "W1 a 1 px drag: still that frame", rig.view())
    p.page.mouse.wheel(0, -100)
    p.wait(800)
    check(rig.view() == want, "W2 one wheel notch in: still that frame", rig.view())
    p.page.mouse.wheel(0, 100)
    p.wait(800)
    check(rig.view() == want, "W3 one wheel notch out: still that frame", rig.view())
    rig.cli("lane", "switch", LANE)
    p.wait(800)
    rig.cli("lane", "switch", lane)
    p.wait(1000)
    check(rig.view() == want, "W4 lane away and back", rig.view())
    p.canvas.evaluate("() => location.reload()")
    p.wait(3500)
    p.canvas = next(f for f in p.page.frames if "/canvas" in f.url)
    check(rig.view() == want, "W5 canvas reload", [rig.view(), p.shows()])

    # The session goodbye, and session back.
    def session(name: str) -> None:
        req = urllib.request.Request(f"{rig.base}/session?token=probe", data=json.dumps({"name": name}).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()
    with urllib.request.urlopen(f"{rig.base}/session?token=probe", timeout=10) as r:
        home = json.loads(r.read()).get("active")
    session("elsewhere")
    p.wait(1500)
    with urllib.request.urlopen(f"{rig.base}/page/view?token=probe&session={home}", timeout=10) as r:
        left = json.loads(r.read()).get("view")
    check(left is None, "W6 the session he left stops reporting at once: the page said goodbye", left)
    session(home)
    p.wait(3000)
    p.canvas = next(f for f in p.page.frames if "/canvas" in f.url)
    check(rig.view() == want, "W7 session back", [rig.view(), p.shows()])

    assert rig.server is not None
    rig.cli("stop")
    rig.server.wait(20)
    rig.start()
    p.wait(7000)
    p.canvas = next(f for f in p.page.frames if "/canvas" in f.url)
    check(rig.view() == want, "W8 a restart", rig.view())

    # A drag that puts another frame under the centre, and far out, are different pictures.
    p.page.mouse.move(*mid)
    for _ in range(14):
        p.page.mouse.wheel(0, 400)
        p.wait(30)
    p.wait(900)
    v = rig.view()
    check(isinstance(v, dict) and v["frame"] is None, "W9 far zoomed out: no one frame", [v, p.shows()["cards"]])
    rig.cli("point", "--lane", lane, "home", "--look")
    p.wait(1600)
    check(rig.view() == want, "W10 looked at again", rig.view())
    p.page.mouse.move(box["x"] + box["width"] - 30, box["y"] + 200)
    p.page.mouse.down()
    p.page.mouse.move(box["x"] + 30, box["y"] + 200, steps=8)
    p.page.mouse.up()
    p.wait(900)
    v = rig.view()
    check(isinstance(v, dict) and v["frame"] != "home", "W11 dragged so another is under the centre: not that frame", [v, p.shows()["cards"]])
    rig.cli("lane", "switch", LANE)
    rig.cli("lane", "remove", lane)
    # Two narrow frames, both whole on screen: geometry can't choose, so only the camera's aim names one.
    pair = "pair"
    rig.cli("lane", "add", pair)
    rig.draw(pair, "left", 300, 800)
    rig.draw(pair, "right", 300, 800)
    p.wait(2000)
    settle(rig, p, pair)
    rig.cli("point", "--lane", pair, "left", "--look")
    p.wait(1600)
    wanted = {"open": True, "lane": pair, "frame": "left"}
    check(rig.view() == wanted and len(p.shows()["cards"]) == 2, "W12 both whole, the camera was brought to one: that one", [rig.view(), p.shows()["cards"]])
    p.canvas.evaluate("() => location.reload()")
    p.wait(3500)
    p.canvas = next(f for f in p.page.frames if "/canvas" in f.url)
    check(rig.view() == wanted, "W13 ...and it is still that one after a canvas reload", rig.view())
    rig.cli("lane", "switch", LANE)
    rig.cli("lane", "remove", pair)
    p.wait(500)


def scenario_s(rig: Rig, p: His) -> None:
    """"This frame" is the frame he was brought to while the board moves under a still camera: a look at a very tall
    frame, then the frame reflows shorter and a big new frame lands, so another frame takes the view's centre with a
    sliver of the first still on screen. Named until his own hand moves the camera; then the centre decides."""
    lane = "thisf"
    rig.cli("lane", "add", lane)
    rig.draw(lane, "journal", 900, 4000)
    p.wait(2000)
    settle(rig, p, lane)
    rig.cli("point", "--lane", lane, "journal", "--look")
    p.wait(1800)
    want = {"open": True, "lane": lane, "frame": "journal"}
    check(rig.view() == want, "S0 looked at the very tall frame", rig.view())

    def centre() -> Any:
        return p.canvas.evaluate("""() => { const v = document.getElementById('view').getBoundingClientRect();
            const el = document.elementFromPoint((v.left + v.right) / 2, (v.top + v.bottom) / 2);
            const c = el && el.closest('.card[data-frame]'); return c ? c.dataset.frame : null; }""")

    def largest() -> Any:
        """The frame taking the largest share of the view, measured on the page."""
        return p.canvas.evaluate("""() => { const v = document.getElementById('view').getBoundingClientRect();
            let best = null, most = 0;
            for (const c of document.querySelectorAll('.card[data-frame]')) {
              const r = c.getBoundingClientRect();
              const a = Math.max(0, Math.min(r.right, v.right) - Math.max(r.left, v.left))
                      * Math.max(0, Math.min(r.bottom, v.bottom) - Math.max(r.top, v.top));
              if (a > most) { most = a; best = c.dataset.frame; } }
            return best; }""")

    rig.draw(lane, "journal", 900, 1400)         # its pictures reflow: shorter under the same camera
    rig.draw(lane, "copy", 1400, 2400)           # and a big frame lands beside or below it
    p.wait(2500)
    on_screen, at_centre, most = p.shows()["cards"], centre(), largest()
    # Which way the board moved is the packer's, so it is reported, not judged: the frame he looked at may stay at the
    # centre (layout follows the frame he is looking at), or another may take it. S2 holds either way.
    print(f"INFO  S1 after the board moved: centre {at_centre}, largest share {most}, on screen {on_screen}", flush=True)
    named = rig.view()
    expect = "journal" if most == "journal" else at_centre
    check(isinstance(named, dict) and named["frame"] == expect,
          "S2 ...canvas_view names his frame while it is the largest share of the view, else the one at the centre",
          [named, {"largest": most, "centre": at_centre}])
    box = p.ui.locator("#sharecanvas").bounding_box()
    assert box is not None
    p.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    p.page.mouse.wheel(0, -100)                  # his hand
    p.wait(900)
    v = rig.view()
    check(isinstance(v, dict) and v["frame"] == centre(),
          "S3 his hand moved the camera: now the frame at the centre", [v, centre()])
    rig.cli("lane", "switch", LANE)
    rig.cli("lane", "remove", lane)
    p.wait(500)


def reload_rig(port: int) -> tuple[Rig, str]:
    """A server run from a COPY of the code, so a real `command-bridge reload` has a real change on disk to
    push, without the checkout under test changing."""
    root = tempfile.mkdtemp(prefix="cb-canvasstays-code-")
    for sub in ("command_bridge", "bin"):
        shutil.copytree(os.path.join(ROOT, sub), os.path.join(root, sub), ignore=shutil.ignore_patterns("__pycache__"))
    return Rig(port, run=os.path.join(root, "bin", "command-bridge-run.py")), root


def scenario_l(port: int, browser) -> None:
    """A pushed reload shouldn't change what he is reading (magnus, 2026-11-06 18:17). Real pushes."""
    rig, root = reload_rig(port)
    ui_file, page_file = (os.path.join(root, "command_bridge", "web", "index.html"),
                          os.path.join(root, "command_bridge", "canvas", "page.py"))
    n = [0]

    def push(path: str, marker: str, into: str) -> dict:
        n[0] += 1
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text.replace(marker, into.format(n[0]), 1))
        return rig.cli("reload")

    def push_ui() -> dict:
        return push(ui_file, "</html>", "<!-- pushed {} --></html>")

    def push_canvas() -> dict:
        return push(page_file, 'PAGE = """<!doctype html>', 'PAGE = """<!doctype html><!-- pushed {} -->')

    def marks(p: His) -> None:
        p.page.evaluate("() => { window.__shellMark = 1; }")
        p.ui.evaluate("() => { window.__uiMark = 1; }")
        p.canvas.evaluate("() => { window.__canvasMark = 1; }")

    def refetch(p: His) -> None:
        p.ui = next(f for f in p.page.frames if "/ui" in f.url)
        p.canvas = next(f for f in p.page.frames if "/canvas" in f.url)

    try:
        rig.cli("lane", "add", LANE)
        rig.cli("lane", "add", OTHER)
        rig.cli("lane", "switch", LANE)
        p = His(browser, rig.base)
        # With his page already up, out of name order, each landing on its own: the board is packed in arrival
        # order, and a reload replays in another. One run in ten did this by chance.
        for fid in ("fa", "fc", "fb"):
            rig.draw(LANE, fid)
            p.wait(1500)
        rig.cli("canvas", "close", "--lane", LANE)
        rig.cli("point", "--lane", LANE, "fb", "--look")
        p.wait(1500)
        # His own hand: a small pan, so "where it was" is not somewhere an agent could have asked for.
        box = p.ui.locator("#sharecanvas").bounding_box()
        assert box is not None
        p.page.mouse.move(box["x"] + 30, box["y"] + 30)
        p.page.mouse.down()
        p.page.mouse.move(box["x"] + 70, box["y"] + 50, steps=4)
        p.page.mouse.up()
        p.wait(900)
        start, view = p.shows(), rig.view()
        check(start["open"] and view == {"open": True, "lane": LANE, "frame": "fb"}, "L0 reading fb, panned by hand", view)

        marks(p)
        played = p.page.evaluate("() => window.__voiceTunnel.played ? window.__voiceTunnel.played.length : 0")
        out = push_ui()
        p.wait(3500)
        refetch(p)
        check(p.ui.evaluate("() => !window.__uiMark"), "L1 the UI frame really did reload", out.get("target", out))
        now = p.shows()
        check(now == start, "L2 UI reload: same open state and camera", {"before": start, "after": now})
        check(rig.view() == view, "L3 UI reload: canvas_view is the same and true", rig.view())
        check(p.page.evaluate("() => window.__shellMark === 1") and p.page.evaluate("() => window.__voiceTunnel.connected === true"),
              "L4 UI reload: the shell and its socket never noticed (spec 023)")
        check(p.page.evaluate("() => window.__voiceTunnel.played ? window.__voiceTunnel.played.length : 0") == played,
              "L5 UI reload: no clip replayed")

        marks(p)
        out = push_canvas()
        p.wait(3500)
        refetch(p)
        check(p.canvas.evaluate("() => !window.__canvasMark"), "L6 the canvas iframe really did reload", out.get("target", out))
        check(p.ui.evaluate("() => window.__uiMark === 1"), "L7 ...and only it")
        now = p.shows()
        check(now == start, "L8 canvas reload: same open state and camera", {"before": start, "after": now})
        check(rig.view() == view, "L9 canvas reload: canvas_view is the same and true", rig.view())
        check(p.page.evaluate("() => window.__voiceTunnel.connected === true"), "L10 canvas reload: the socket never noticed")

        # A frame only the camera's aim says is focused: small, at the capped zoom, with a big neighbour.
        rig.cli("lane", "add", "tiny")
        rig.draw("tiny", "large", 1100, 800)
        rig.draw("tiny", "wee", 200, 120)
        p.wait(1500)
        rig.cli("lane", "switch", "tiny")
        p.wait(800)
        p.tap_close()
        p.wait(300)
        p.tap_open("tiny")
        p.wait(1500)
        before = rig.view()
        check(before == {"open": True, "lane": "tiny", "frame": "wee"}, "L11 opened on a small frame among bigger", before)
        start = p.shows()
        push_ui()
        p.wait(3500)
        refetch(p)
        check(rig.view() == before and p.shows() == start, "L12 UI reload: still that frame, by the camera's aim", rig.view())
        push_canvas()
        p.wait(3500)
        refetch(p)
        check(rig.view() == before and p.shows() == start, "L13 canvas reload: still that frame", rig.view())
        rig.cli("lane", "switch", LANE)
        p.wait(800)

        # What he closed stays closed.
        p.tap_close()
        p.wait(400)
        push_ui()
        p.wait(3500)
        refetch(p)
        check(not p.is_open(), "L14 a reload does not reopen what he closed")
        v = rig.view()
        check(isinstance(v, dict) and v["open"] is False, "L15 ...and canvas_view says so", v)

        # The restart, measured, for the honest answer on its camera.
        rig.cli("point", "--lane", LANE, "fb", "--look")
        p.wait(1500)
        p.page.mouse.move(box["x"] + 30, box["y"] + 30)
        p.page.mouse.down()
        p.page.mouse.move(box["x"] + 70, box["y"] + 50, steps=4)
        p.page.mouse.up()
        p.wait(900)
        start, view = p.shows(), rig.view()
        marks(p)
        rig.cli("stop")
        assert rig.server is not None
        rig.server.wait(20)
        rig.start()
        p.wait(7000)
        refetch(p)
        # Without this L16 proves nothing: an iframe that never reloaded keeps its camera trivially.
        check(p.canvas.evaluate("() => !window.__canvasMark"), "L15b a restart really does reload the canvas iframe")
        now = p.shows()
        check(now == start, "L16 a restart: same open state and camera", {"before": start, "after": now})
        check(rig.view() == view, "L17 a restart: canvas_view is the same again", rig.view())
        p.close()

        # The tree column on a landscape phone, scrolled (mizar, 2026-11-07: with many agents up the lanes below
        # the fold couldn't be reached). A real pushed reload keeps where he scrolled it. The finger itself is
        # repotree.py's (CDP touch on a static page); here the scroll is set, and the push is real.
        for i in range(14):
            rig.cli("lane", "add", f"crew{i:02}")
        phone = His(browser, rig.base, 844, 390, mic=False)
        col = """() => { const o = document.getElementById('orbs'), r = o.getBoundingClientRect(),
            top = [...o.querySelectorAll('button[data-lane]')].filter((b) => b.getBoundingClientRect().top >= r.top - 1)
              .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0];
            return { scroll: o.scrollTop, room: o.scrollHeight - o.clientHeight, top: top ? top.dataset.lane : null,
                     tree: document.body.classList.contains('wvtree') }; }"""
        phone.ui.evaluate("() => { document.getElementById('orbs').scrollTop = 400; }")
        phone.wait(300)
        before = phone.ui.evaluate(col)
        marks(phone)
        push_ui()
        phone.wait(3500)
        refetch(phone)
        after = phone.ui.evaluate(col)
        check(phone.ui.evaluate("() => !window.__uiMark") and before["scroll"] > 0
              and abs(after["scroll"] - before["scroll"]) <= 1 and after["top"] == before["top"],
              "L18 landscape phone, 17+ lanes: a pushed reload keeps the tree column where he scrolled it",
              {"before": before, "after": after})
        phone.close()
    finally:
        rig.down()
        shutil.rmtree(root, ignore_errors=True)


def scenario_g(rig: Rig, p: His) -> None:
    settle(rig, p)
    rig.cli("lane", "add", WORKER)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1200)
    rig.cli("liaison", "on", LANE)
    p.wait(500)
    start = p.shows()
    out = rig.cli("canvas", "close", "--lane", WORKER)
    p.wait(500)
    check(out.get("code") in ("liaison_mode", "off_lane"), "G1 a worker's hide is refused", out.get("code", out))
    check(p.shows() == start, "G2 ...and his view did not move")
    out = rig.cli("canvas", "close", "--lane", LANE)
    p.wait(500)
    check(out.get("ok") is True and not p.is_open(), "G3 the lead's hide works", out)
    rig.cli("liaison", "off", LANE)


def scenario_v(rig: Rig, p: His, browser, rest_s: int) -> None:
    settle(rig, p)
    p.wait(900)
    closed = rig.view()
    check(isinstance(closed, dict) and closed["open"] is False and closed["lane"] == LANE and closed["frame"] is None,
          "V1 closed: reported closed, on his lane, no frame", closed)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1500)
    v = rig.view()
    check(v == {"open": True, "lane": LANE, "frame": "fa"}, "V2 a look: open, this lane, that frame", v)
    out = rig.cli("say", "--lane", LANE, "A say that reports.")
    check(out.get("canvas_view") == v, "V3 `say` carries it", out.get("canvas_view", out))
    # The most common call: an accepted `say --show`, short enough to come back before the camera lands.
    bad = []
    for fid in ("fb", "fc", "fa", "fc", "fb", "fa"):
        before = (rig.view() or {}).get("frame")
        played = p.page.evaluate("() => window.__voiceTunnel.played.length")
        out = rig.cli("say", "--lane", LANE, "--now", "--show", fid, "Look.")
        got = out.get("canvas_view") or {}
        if got.get("frame") == before != fid:
            bad.append(["old frame named", before, got])
        if got.get("frame") not in (fid, None) or (got.get("frame") is None and got.get("on_its_way") != fid):
            bad.append(["wrong", fid, got])
        if got.get("frame") == fid and "on_its_way" in got:
            bad.append(["landed yet on its way", fid, got])
        # `--now` returns before synthesis: this clip has to arrive and play before the next, or the next
        # look lands and then this clip's own show carries the camera back.
        p.page.wait_for_function("(n) => window.__voiceTunnel.played.length > n", arg=played, timeout=30000)
        quiet(p)
        p.wait(1200)
        if (rig.view() or {}).get("frame") != fid:
            bad.append(["never got there", fid, rig.view(), p.shows()])
    check(not bad, "V3b `say --show` never names the old frame: what is true, and what is on its way", bad)
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1500)
    check(len(json.dumps(out.get("canvas_view"))) < 90, "V5 it is small", len(json.dumps(out.get("canvas_view"))))

    # A refused say, with the page's value, from a real server path.
    code = ("import time; from command_bridge import config, store; t = time.time(); "
            "store.append_turn(session=config.DEFAULT_SESSION, text='wait, one more thing', t_start=t, "
            f"t_end=t, addressed=True, reason='probe', lane={LANE!r}, stamp_lane=True)")
    subprocess.run([sys.executable, "-c", code], env=rig.env, cwd=ROOT, check=True, timeout=60)
    out = rig.cli("say", "--lane", LANE, "--show", "fa", "This one is refused.")
    check(out.get("code") == "unread_turns" and out.get("canvas_view") == v, "V6 a refused `say` carries it",
          {k: out.get(k) for k in ("code", "canvas_view")})
    out = rig.cli("watch", "--json", "--lane", LANE, "--since", "-1")   # that turn is what it comes back with
    check(out.get("canvas_view") == v and bool(out.get("turns")), "V4 `watch` carries it",
          {k: out.get(k) for k in ("canvas_view", "reason", "code")})

    # His hand, not a server order: a pan away.
    box = p.ui.locator("#sharecanvas").bounding_box()
    assert box is not None
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    before = len(p.reports)
    for _ in range(2):         # from the top-left, clear of the Pen/Erase toolbar, so the board slides away
        p.page.mouse.move(box["x"] + 30, box["y"] + 30)
        p.page.mouse.down()
        p.page.mouse.move(box["x"] + box["width"] - 60, box["y"] + box["height"] - 100, steps=12)
        p.page.mouse.up()
    p.wait(900)
    s, v = p.shows(), rig.view()
    check(v == {"open": True, "lane": LANE, "frame": None} and "fa" not in s["cards"], "V7 a pan off the frame: open, frame null",
          {"view": v, "cards": s["cards"]})
    check(len(p.reports) - before <= 4, "V8 a pan costs a handful of reports", len(p.reports) - before)

    # A zoom-out showing several frames.
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1400)
    p.page.mouse.move(cx, cy)
    for _ in range(14):
        p.page.mouse.wheel(0, 400)
        p.wait(30)
    p.wait(900)
    s, v = p.shows(), rig.view()
    check(len(s["cards"]) >= 2 and v == {"open": True, "lane": LANE, "frame": None},
          "V9 a zoom-out over several frames: frame null", {"view": v, "cards": s["cards"]})

    # A tap closing it reports at once, with no agent involved.
    p.tap_close()
    p.wait(300)
    v = rig.view()
    check(isinstance(v, dict) and v["open"] is False and v["frame"] is None, "V10 his tap closing it", v)

    # The rate: one flight, one report.
    rig.cli("point", "--lane", LANE, "fa", "--look")
    p.wait(1500)
    before = len(p.reports)
    rig.cli("point", "--lane", LANE, "fb", "--look")
    p.wait(1500)
    flight = len([r for r in p.reports[before:] if not r.get("beat")])   # a heartbeat can fall in this window
    check((rig.view() or {}).get("frame") == "fb" and flight <= 1, "V11 one flight, one report", flight)
    # A camera move just before the flight leaves its settle timer running into the flight's middle.
    box2 = p.ui.locator("#sharecanvas").bounding_box()
    assert box2 is not None
    p.page.mouse.move(box2["x"] + box2["width"] / 2, box2["y"] + box2["height"] / 2)
    said = []
    for delay_s in (0.09, 0.105, 0.12, 0.135, 0.15, 0.165):   # so the settle timer falls about halfway, over the gutter
        before = len(p.reports)
        p.page.mouse.wheel(0, -1)
        time.sleep(delay_s)
        req = urllib.request.Request(f"{rig.base}/canvas/look?token=probe",
                                     data=json.dumps({"lane": LANE, "id": "fa", "all": False}).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()
        p.wait(1800)
        said += [r.get("frame") for r in p.reports[before:] if "frame" in r]
        rig.cli("point", "--lane", LANE, "fb", "--look")
        p.wait(1500)
    check(bool(said) and all(f in ("fa", "fb") for f in said), "V11b mid-flight it says nothing: only where it lands", said)
    before = len(p.reports)
    t0 = time.time()
    p.wait(rest_s * 1000)
    rest = len(p.reports) - before
    rate = rest / ((time.time() - t0) / 60)
    # A 30 s beat lands 3 times in a 65 s window when the window opens just before one.
    check(rest <= rest_s // 30 + 1, "V12 at rest, only the heartbeat: 2 a minute", f"{rest} in {rest_s}s = {rate:.1f}/min")
    check(rest >= 1 or rest_s < 30, "V13 at rest it does beat, or the stale limit would null a live page", rest)

    # A hidden tab shows him nothing, and says so at once.
    p.ui.evaluate("""() => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
                             document.dispatchEvent(new Event('visibilitychange')); }""")
    p.wait(400)
    check(rig.view() is None, "V14 hidden: null", rig.view())
    p.ui.evaluate("""() => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
                             document.dispatchEvent(new Event('visibilitychange')); }""")
    p.wait(400)
    check((rig.view() or {}).get("frame") == "fb", "V15 back: reported at once", rig.view())

    # Another window's word is not the canvas's.
    for who, frame in (("the page itself", p.ui), ("the shell around it", p.page)):
        frame.evaluate("""(l) => { const t = document.getElementById('ui');
            (t ? t.contentWindow : window).postMessage({ type: 'cb-view', lane: l, frame: 'SPOOFED' }, location.origin); }""", LANE)
        p.wait(400)
        check((rig.view() or {}).get("frame") == "fb", f"V15b a cb-view from {who} is not believed", rig.view())

    # The sequence: strictly rising across a reload, so a held-back report can be told from a newer one.
    seqs = [r["seq"] for r in p.reports if "seq" in r]
    check(len(seqs) >= 3 and seqs == sorted(set(seqs)), "V15c reports carry a rising sequence", seqs[-5:])

    # A report that was held up on the way: the newer one stands when it finally lands.
    held: list = []
    p.ctx.route("**/page/view*", lambda route: held.append(route) if not held else route.continue_())
    p.tap_close()              # this one is held
    p.wait(400)
    rig.cli("point", "--lane", LANE, "fb", "--look")
    p.wait(1500)
    newest = rig.view()
    check(isinstance(newest, dict) and newest["open"] is True, "V15d the newer report landed", newest)
    if held:
        held[0].continue_()
    p.wait(500)
    p.ctx.unroute("**/page/view*")
    check(rig.view() == newest, "V15e the older one, landing late, does not overwrite it", rig.view())

    # Two pages: the one he touched.
    p.wait(5200)               # his hand says so at most once per VIEW_TOUCH_GAP_MS
    p.ui.evaluate("() => document.getElementById('log').dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))")
    p.wait(400)
    laptop = rig.view()
    two = His(browser, rig.base, 390, 844, mic=False)
    try:
        two.wait(800)
        seen = {k: (rig.view() or {}).get(k) for k in ("open", "lane", "frame")}   # with two pages it says more
        check(seen == {k: laptop.get(k) for k in ("open", "lane", "frame")} and laptop["open"] is True, "V15f a second page loading is not him touching it: the laptop still answers", [laptop, rig.view()])
        p.wait(5200)           # his hand says so at most once per VIEW_TOUCH_GAP_MS
        p.tap_close()
        p.wait(500)
        v = rig.view()
        check(isinstance(v, dict) and v["open"] is False, "V16 two pages: laptop touched last, closed there, so closed", v)
        two.tap_open(LANE)
        two.wait(1200)
        v = rig.view()
        check(isinstance(v, dict) and v["open"] is True, "V17 two pages: he tapped the phone, the phone answers", v)
    finally:
        two.close()
    p.wait(600)
    v = rig.view()
    check(isinstance(v, dict) and v["open"] is False, "V18 a closed tab stops counting at once", v)

    # A robot does not count: with his page closed, nothing answers.
    robot = His(browser, rig.base, robot=True, mic=False)
    try:
        robot.wait(800)
        check(not robot.reports, "V19 a plain headless page never reports", len(robot.reports))
    finally:
        robot.close()


def scenario_r(rig: Rig, browser) -> None:
    p = His(browser, rig.base)
    try:
        settle(rig, p)
        rig.cli("point", "--lane", LANE, "fa", "--look")
        p.wait(1500)
        check((rig.view() or {}).get("frame") == "fa", "R0 reporting before the restart", rig.view())
        # A reload of the UI frame: mid-way null, or the new page's own word, which is the same frame.
        p.ui.evaluate("() => location.reload()")
        p.wait(150)
        v = rig.view()
        check(v is None or v.get("frame") in (None, "fa"), "R1 mid-reload: nothing untrue", v)
        p.wait(2500)
        p.ui = next(f for f in p.page.frames if "/ui" in f.url)
        v = rig.view()
        check(v == {"open": True, "lane": LANE, "frame": "fa"}, "R2 ...and the new page reports the same", v)
        rig.cli("stop")
        assert rig.server is not None
        rig.server.wait(20)
        rig.start()
        v = rig.view()
        check(v is None or v.get("open") in (True, False), "R3 just restarted: null, or the page already spoke", v)
        p.wait(6000)
        check(p.is_open(), "R4 a restart leaves the canvas open")
        v = rig.view()
        check(isinstance(v, dict) and v["open"] is True, "R5 ...and the page reports again on its own", v)
        # With the canvas closed nothing about the page changes across a restart, so only `ready` says so.
        p.tap_close()
        p.wait(500)
        # Just after a heartbeat, so the next is a good 25 s off and can't be mistaken for `ready`.
        beats = len(p.reports)
        t_beat = time.time()
        while len(p.reports) == beats and time.time() - t_beat < 35:
            p.wait(200)
        rig.cli("stop")
        rig.server.wait(20)
        rig.start()
        t0 = time.time()       # well inside the 30 s heartbeat: only `ready` can be this quick
        while rig.view() is None and time.time() - t0 < 25:
            p.wait(200)
        took, v = time.time() - t0, rig.view()
        check(isinstance(v, dict) and v["open"] is False and took < 8, "R5b closed, restarted: back within seconds, not at the next beat",
              [round(took, 1), v, {k: x for k, x in p.reports[-1].items() if k not in ("id", "load")} if p.reports else None])
        # The canvas document going away takes its word with it, even if the new one never speaks.
        rig.cli("point", "--lane", LANE, "fa", "--look")
        p.wait(1500)
        p.ctx.route("**/canvas?*", lambda route: route.abort())
        p.ui.evaluate("() => { document.getElementById('sharecanvas').src = '/canvas?embed=1&r=' + Date.now(); }")
        p.wait(1500)
        v = rig.view()
        check(isinstance(v, dict) and v["frame"] is None, "R5c the canvas gone and not back: frame null, not the old one", v)
        p.ctx.unroute("**/canvas?*")
    finally:
        p.close()
    time.sleep(0.5)
    check(rig.view() is None, "R6 the tab closed: null at once", rig.view())
    # The backstop: a page that dies without a word stops being believed.
    p = His(browser, rig.base, mic=False)
    p.wait(1500)
    check(isinstance(rig.view(), dict), "R7 a new page reports", rig.view())
    p.die()
    t0 = time.time()
    while rig.view() is not None and time.time() - t0 < 100:
        time.sleep(2)
    took = time.time() - t0
    check(rig.view() is None and took <= 80, "R8 a page dead without a word: null once stale", f"{took:.0f}s")


def main() -> int:  # noqa: C901 — one list of scenarios
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--reload-port", type=int, default=8793)
    ap.add_argument("--shots", default="")
    ap.add_argument("--only", default="")
    ap.add_argument("--rest-s", type=int, default=65)
    args = ap.parse_args()
    if {args.port, args.reload_port} & {8765, 8790, 8792}:
        raise SystemExit("that port is not a scratch server")
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)
    try:     # BELOW_NORMAL, inherited by the server and the browser: this is JJ's working machine
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # type: ignore[attr-defined]
    except AttributeError:
        pass
    from playwright.sync_api import sync_playwright

    want = set(args.only.split(",")) if args.only else set("ABCDEXYWSFPTGVRL")
    rig = Rig(args.port)
    try:
        rig.cli("lane", "add", LANE)
        rig.cli("lane", "add", OTHER)
        rig.cli("lane", "switch", LANE)
        for fid in ("fa", "fb", "fc"):
            rig.draw(LANE, fid)
        rig.draw(OTHER, "fo")
        time.sleep(2.5)
        check(True, "no page yet", "")
        if "V" in want:
            check(rig.view() is None, "V0 no page: null", rig.view())
        with sync_playwright() as pw:
            browser = browser_low.launch(pw, args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                               "--autoplay-policy=no-user-gesture-required"])
            p = His(browser, rig.base)
            for name, run in (("A", lambda: scenario_a(rig, p)), ("B", lambda: scenario_b(rig, p)),
                              ("C", lambda: scenario_c(rig, p)), ("D", lambda: scenario_d(rig, p)),
                              ("E", lambda: scenario_e(rig, p, browser)),
                              ("X", lambda: scenario_x(rig, p)),
                              ("Y", lambda: scenario_y(rig, p)),
                              ("W", lambda: scenario_w(rig, p)),
                              ("S", lambda: scenario_s(rig, p)),
                              ("F", lambda: scenario_f(rig, p, browser, args.shots)),
                              ("P", lambda: scenario_p(rig, browser, args.shots)),
                              ("T", lambda: scenario_t(rig, browser, args.shots)),
                              ("L", lambda: scenario_l(args.reload_port, browser)),
                              ("G", lambda: scenario_g(rig, p)),
                              ("V", lambda: scenario_v(rig, p, browser, args.rest_s))):
                if name in want:
                    try:
                        run()
                    except Exception as exc:   # noqa: BLE001 — one scenario's crash is a finding, not the end
                        check(False, f"{name} crashed", repr(exc)[:400])
            p.close()
            if "R" in want:
                try:
                    scenario_r(rig, browser)
                except Exception as exc:   # noqa: BLE001
                    check(False, "R crashed", repr(exc)[:400])
            browser.close()
    finally:
        rig.down()
    print(f"\n{len(fails)} failed" + (": " + ", ".join(fails) if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
