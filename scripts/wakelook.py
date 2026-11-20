"""The latest look lands when his screen wakes (JJ, 2026-11-07 12:19:54, on his phone: "You didn't focus the
frame." 12:20:00: "I had the screen off and for some reason the the frame didn't focus").

A real server, the real CLI and a real headless page, with the page reaching the server through a relay on raw
sockets so his network can really go away: every stream and the voice socket cut, new connections refused, then
let back in. A screen that is off is emulated in EVERY document of his page (shell, UI frame, canvas): the
document says `hidden` and fires `visibilitychange`, `requestAnimationFrame` callbacks are held until it is shown
again (what a hidden document does), and timers are throttled to a second. Headless Chromium cannot hide a page
itself: a second tab in front leaves both `visible`, and a frozen lifecycle state still runs timers.

    K1  a look while the screen is off and the page still connected, then the connections die and come back
    K1f the same across the board, a flight rather than a hop (a hidden document draws no animation frame)
    K2  a look while he is away entirely (hidden AND disconnected): it lands when he is back
    K3  several looks while away: only the last one is on screen
    K4  a look before the screen goes off, and another after: the later one wins
    K5  his own pan before the screen went off is kept when nothing newer came
    K6  his close before the screen went off is kept; a later agent look opens it on its frame
    K7  a `say --show` while he is away: its clip plays when he is back and opens its frame
    K8  a `say --show` held with the orb off plays at orb-on, then the shell's quiet reload (a stale shell found
        on return): the frame is still on screen after the reload (JJ 2026-11-13 15:12, on the laptop)
    each: `canvas_view` says what the page shows, once he is back

ISOLATED: its own COMMAND_BRIDGE_DIR, server on 8791 (never 8765), relay on 8796, token `probe`. Below-normal
priority, headless, every page closed. Not safe beside anything else on those ports.

    <venv python> scripts/wakelook.py [--port 8791] [--relay-port 8796] [--only K1,K3]
"""
from __future__ import annotations

import argparse
import ctypes
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import canvasstays as cs  # noqa: E402 — the same Rig and page as the canvas-stays harness

LANE = cs.LANE
MODE = ["tab"]
HOLD_S, SETTLE_S = 3.0, 8.0   # see `lands`


def check(ok: bool, label: str, detail: object = "") -> None:
    cs.check(ok, f"[{MODE[0]}] {label}", detail)

# Every document of his page: a screen that is off. `window.top.__cbHidden` is the one switch, so a canvas iframe
# re-pointed while he is away starts hidden too.
SCREEN = r"""(() => {
  let top_ = window; try { top_ = window.top; } catch (_) {}
  const off = () => Boolean(top_.__cbHidden);
  let shown = !off();
  const raf = window.requestAnimationFrame.bind(window), caf = window.cancelAnimationFrame.bind(window);
  const held = new Map(); let n = 0;
  window.requestAnimationFrame = (cb) => { if (!off()) return raf(cb); const id = -(++n); held.set(id, cb); return id; };
  window.cancelAnimationFrame = (id) => { if (held.delete(id)) return; caf(id); };
  // A hidden tab throttles timers to a second; an app in the background (`__cbPaused`, the WebView's pauseTimers)
  // runs none at all until it is back.
  const st = window.setTimeout.bind(window), si = window.setInterval.bind(window), ct = window.clearTimeout.bind(window);
  const paused = () => off() && Boolean(top_.__cbPaused);
  const timers = new Map(); let tn = 0;
  window.setTimeout = (f, ms, ...a) => {
    if (typeof f !== "function") return st(f, ms, ...a);
    const id = ++tn;
    const run = () => {
      if (!timers.has(id)) return;
      if (paused()) { timers.set(id, st(run, 200)); return; }
      timers.delete(id); f(...a);
    };
    timers.set(id, st(run, off() ? Math.max(Number(ms) || 0, 1000) : ms));
    return id;
  };
  window.clearTimeout = (id) => { if (timers.has(id)) { ct(timers.get(id)); timers.delete(id); } else ct(id); };
  window.setInterval = (f, ms, ...a) => si((...b) => { if (!paused()) f(...a, ...b); }, off() ? Math.max(Number(ms) || 0, 1000) : ms);
  Object.defineProperty(document, "visibilityState", { get: () => off() ? "hidden" : "visible", configurable: true });
  Object.defineProperty(document, "hidden", { get: () => off(), configurable: true });
  window.__cbScreen = () => {
    const now = !off();
    if (now === shown) return;
    shown = now;
    document.dispatchEvent(new Event("visibilitychange"));
    if (now) {
      const cbs = [...held.values()]; held.clear();
      raf((t) => cbs.forEach((cb) => { try { cb(t); } catch (e) { console.error(e); } }));
    }
  };
})();"""

# The frame under the centre of his canvas, and how much of the view it fills: read from the screen.
CENTRE = """() => {
  const v = document.getElementById('view').getBoundingClientRect();
  if (v.width < 40 || v.height < 40) return { frame: null, fill: 0 };
  const cx = v.left + v.width / 2, cy = v.top + v.height / 2;
  const c = [...document.querySelectorAll('.card[data-frame]')].find((c) => {
    const r = c.getBoundingClientRect();
    return c.offsetWidth && r.left <= cx && r.right >= cx && r.top <= cy && r.bottom >= cy; });
  const r = c && c.getBoundingClientRect();
  return { frame: c ? c.dataset.frame : null,
           fill: r ? Math.round(Math.min(r.width / v.width, r.height / v.height) * 100) / 100 : 0,
           camera: getComputedStyle(document.getElementById('stage')).transform };
}"""


class Relay:
    """Every connection his page makes, on raw sockets, so `down` is his network going away: all of them cut at
    once (streams, the voice socket, anything in flight) and new ones refused until `up`."""

    def __init__(self, port: int, upstream: int) -> None:
        self.upstream = upstream
        self.conns: set[socket.socket] = set()
        self.refusing = False
        self.lock = threading.Lock()
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", port))
        self.srv.listen(128)
        threading.Thread(target=self._accept, daemon=True).start()

    def down(self) -> int:
        with self.lock:
            self.refusing = True
            live = list(self.conns)
        for s in live:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return len(live)

    def up(self) -> None:
        with self.lock:
            self.refusing = False

    def _accept(self) -> None:
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                time.sleep(0.05)
                continue
            if self.refusing:
                try:
                    c.shutdown(socket.SHUT_RDWR)
                    c.close()
                except OSError:
                    pass
                continue
            threading.Thread(target=self._conn, args=(c,), daemon=True).start()

    def _conn(self, c: socket.socket) -> None:
        up = None

        def pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        try:
            data = c.recv(65536)   # upstream only once a request arrives: Chrome preconnects and drops sockets
            if not data:
                c.close()
                return
            up = socket.create_connection(("127.0.0.1", self.upstream), timeout=5)
            up.settimeout(None)
            with self.lock:
                self.conns.update((c, up))
            up.sendall(data)
            t = threading.Thread(target=pump, args=(up, c), daemon=True)
            t.start()
            pump(c, up)
            t.join()
        except OSError:
            pass
        finally:
            with self.lock:
                self.conns.discard(c)
                if up is not None:
                    self.conns.discard(up)
            for s in (c, up):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


class Phone(cs.His):
    """His page with a screen that can go off, behind the relay."""

    def frames(self) -> None:
        self.ui = next(f for f in self.page.frames if "/ui" in f.url)
        self.canvas = next(f for f in self.page.frames if "/canvas" in f.url)

    app = False   # away = the Android app in the background (timers paused), not only a hidden tab

    def screen(self, on: bool) -> None:
        self.page.evaluate("([off, app]) => { window.__cbHidden = off; window.__cbPaused = off && app; }", [not on, self.app])
        for f in self.page.frames:
            try:
                f.evaluate("() => window.__cbScreen && window.__cbScreen()")
            except Exception:  # noqa: BLE001 — a frame navigating right now starts in the right state anyway
                pass

    def centre(self) -> dict:
        self.frames()
        return self.canvas.evaluate(CENTRE)


def phone(browser, base: str) -> Phone:
    # The shim must be in place before any document runs, so it rides the context, ahead of His's own scripts.
    orig = browser.new_context

    def with_screen(**kw):
        ctx = orig(**kw)
        ctx.add_init_script(SCREEN)
        return ctx
    browser.new_context = with_screen
    try:
        return Phone(browser, base)
    finally:
        browser.new_context = orig


def away(p: Phone, relay: Relay) -> None:
    """The screen goes off, and then his connections die (Android cuts them while it sleeps)."""
    p.screen(False)
    p.wait(800)
    relay.down()
    p.wait(1500)


def back(p: Phone, relay: Relay) -> None:
    """The screen comes on and the network with it."""
    relay.up()
    p.screen(True)


def lands(rig: cs.Rig, p: Phone, want: str | None, seconds: float = 25, closed: bool = False) -> tuple[bool, dict]:
    """Until his screen shows `want` framed (or the canvas closed), and `canvas_view` says the same, HELD for
    HOLD_S without a break and no earlier than SETTLE_S after the wake: on wake the UI frame re-points the canvas
    once its own stream is back, and that new document boots on the default camera until its `sync`, so a
    moment's right answer before it (or a moment's boot after) is not what he is left looking at."""
    t0, seen, since = time.time(), {}, None
    while time.time() - t0 < seconds:
        try:
            c = p.centre()
            seen = {"open": p.is_open(), **c, "view": rig.view()}
        except Exception as exc:  # noqa: BLE001 — a frame mid-navigation
            seen, since = {"err": repr(exc)[:120]}, None
            p.wait(300)
            continue
        v = seen["view"] or {}
        if closed:
            ok = not seen["open"] and v.get("open") is False
        else:
            ok = seen["open"] and seen["frame"] == want and seen["fill"] > 0.5 \
                and v.get("open") is True and v.get("frame") == want
        since = (since or time.time()) if ok else None
        if since and time.time() - since >= HOLD_S and time.time() - t0 >= SETTLE_S:
            return True, {**seen, "held_s": round(time.time() - since, 1)}
        p.wait(300)
    return False, seen


def start(rig: cs.Rig, p: Phone, fid: str = "fa") -> None:
    """Awake, connected, the canvas open on `fid`, nothing playing."""
    rig.cli("lane", "switch", LANE)
    cs.quiet(p)
    rig.cli("point", "--lane", LANE, fid, "--look")
    ok, seen = lands(rig, p, fid)
    if not ok:
        raise RuntimeError(f"could not start on {fid}: {seen}")


def k1(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    start(rig, p, "fa")
    p.screen(False)
    p.wait(800)
    navs: list[str] = []
    p.page.on("framenavigated", lambda f: navs.append(f.url) if "/canvas" in f.url else None)
    out = rig.cli("point", "--lane", LANE, "fb", "--look")   # delivered: his page is still connected
    p.wait(2500)
    asleep = p.centre().get("camera")
    relay.down()                                            # ...then the phone's connections die
    p.wait(1500)
    back(p, relay)
    ok, seen = lands(rig, p, "fb")
    check(ok, "K1 a look delivered while the screen was off is on screen after it wakes",
          {"delivered_to": out.get("delivered_to"), "camera_while_off": asleep, "canvas_reloads": len(navs), **seen})


def k1f(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    """JJ's two cases (12:19:31, 13:40:58): a `say --show` while the screen is off and the page still connected, so
    its clip plays there. Its look FLIES (`point --look` jumps, which is why K1 passes on main), fa to fi across the
    board. A hidden document draws no animation frame, so the flight's camera never moved, and the re-point on
    wake parked that stale camera."""
    start(rig, p, "fa")
    p.screen(False)
    p.wait(800)
    out = rig.cli("say", "--lane", LANE, "--show", "fi", "This one is about the last frame on the board.")
    # The clip played on the sleeping page. Polled from here: a page-side wait polls by animation frame, held now.
    t0 = time.time()
    while time.time() - t0 < 60 and p.page.evaluate(
            "() => { const s = window.cbShell.state; return s.playing || (s.clipQueue || []).length > 0; }"):
        time.sleep(0.3)
    asleep = p.centre().get("frame")
    # His socket came back BEFORE he touched the phone, both times (client_connected 12:19:44 vs his tap 12:19:50.9;
    # 13:41:05 vs 13:41:17.6): the page reconnects, and the UI frame re-points the canvas, still in the background.
    navs: list[str] = []
    p.page.on("framenavigated", lambda f: navs.append(f.url) if "/canvas" in f.url else None)
    relay.down()
    time.sleep(1.5)
    relay.up()
    t0 = time.time()
    while not navs and time.time() - t0 < 20:
        time.sleep(0.3)
    time.sleep(1.0)
    p.screen(True)
    ok, seen = lands(rig, p, "fi")
    check(ok, "K1f a `say --show` played while the screen was off, the page reconnected before he woke it: "
              "its frame is on screen", {"spoke": out.get("spoke"), "framed_while_off": asleep,
                                         "repointed_while_off": bool(navs), **seen})


def k2(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    start(rig, p, "fa")
    away(p, relay)
    out = rig.cli("point", "--lane", LANE, "fb", "--look")
    p.wait(1000)
    back(p, relay)
    ok, seen = lands(rig, p, "fb")
    check(ok, "K2 a look sent while he was away (hidden and offline) lands when he is back",
          {"ok": out.get("ok"), **seen})


def k3(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    start(rig, p, "fa")
    away(p, relay)
    for fid in ("fc", "fa", "fb"):
        rig.cli("point", "--lane", LANE, fid, "--look")
        time.sleep(0.4)
    back(p, relay)
    ok, seen = lands(rig, p, "fb")
    check(ok, "K3 several looks while away: the last one is what he sees", seen)


def k4(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    start(rig, p, "fa")
    rig.cli("point", "--lane", LANE, "fb", "--look")        # before the screen goes off: lands
    ok, _ = lands(rig, p, "fb")
    away(p, relay)
    rig.cli("point", "--lane", LANE, "fc", "--look")        # after: must win
    back(p, relay)
    ok2, seen = lands(rig, p, "fc")
    check(ok and ok2, "K4 a look before the screen went off and one after: the later wins", seen)


def drag(p: Phone, dx: int, dy: int) -> None:
    box = p.ui.locator("#sharecanvas").bounding_box()   # page coordinates, through the UI frame
    assert box is not None
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    p.page.mouse.move(x, y)
    p.page.mouse.down()
    for i in range(1, 11):
        p.page.mouse.move(x + dx * i / 10, y + dy * i / 10)
        p.wait(16)
    p.page.mouse.up()
    p.wait(500)


def k5(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    start(rig, p, "fa")
    drag(p, 260, 140)                    # his hand: off the frame on purpose
    before = p.centre()["camera"]
    away(p, relay)
    back(p, relay)
    p.wait(6000)                         # every stream back, and longer than any replay could take
    after = p.centre()["camera"]
    check(before == after, "K5 his pan before the screen went off is kept when no newer look came",
          {"before": before, "after": after})


def k6(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    start(rig, p, "fa")
    p.tap_close()
    p.wait(800)
    away(p, relay)
    back(p, relay)
    ok, seen = lands(rig, p, None, closed=True)
    p.wait(4000)
    still = not p.is_open()
    check(ok and still, "K6a his close before the screen went off is kept when no newer look came", seen)
    away(p, relay)
    rig.cli("point", "--lane", LANE, "fc", "--look")         # later than his close: the agent's show wins
    back(p, relay)
    ok, seen = lands(rig, p, "fc")
    check(ok, "K6b ...and a look sent after his close, while he was away, opens it on its frame", seen)


def k7(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    start(rig, p, "fa")
    rig.cli("canvas", "close", "--lane", LANE)
    p.wait(800)
    away(p, relay)
    box: dict = {}
    t = threading.Thread(target=lambda: box.update(rig.cli("say", "--lane", LANE, "--show", "fc",
                                                           "This one is about the third frame.")), daemon=True)
    t.start()
    time.sleep(4)
    back(p, relay)
    ok, seen = lands(rig, p, "fc", seconds=30)
    t.join(120)
    check(ok, "K7 a `say --show` sent while he was away opens its frame when its clip plays after he is back",
          {"say": {k: box.get(k) for k in ("ok", "spoke", "held", "code")}, **seen})


def orb(rig: cs.Rig, p: Phone, on: bool) -> None:
    """His orb, by the same click His uses to start; checked against the server, because a click on a control
    the fleet layout hides could do nothing and this scenario would then test nothing."""
    p.frames()
    if bool(rig.cli("status").get("channel_open")) != on:
        # `#power`: the fleet layout hides `#orb` (06e2a10), and a click on the hidden orb changed nothing
        # (first K8 run, 2026-11-13: channel_open never moved).
        p.ui.evaluate("() => (document.getElementById('power') || document.getElementById('orb')).click()")
    t0 = time.time()
    while time.time() - t0 < 15:
        if bool(rig.cli("status").get("channel_open")) == on:
            return
        time.sleep(0.3)
    raise RuntimeError(f"the orb did not turn {'on' if on else 'off'} (channel_open never changed)")


def k8(rig: cs.Rig, p: Phone, relay: Relay) -> None:
    """JJ, 2026-11-13 15:12:01, on the LAPTOP: "you didn't focus that frame". A `say --show` sent with his orb off
    (13:51:15) was held; his orb came on at 15:11:06 and the clip played at 15:11:27; at 15:11:32 a new socket
    connected, most likely the shell's quiet reload of an update pushed at 14:45 and found stale when his tab came
    back (checkFresh), held while he was live and applied at the first quiet moment. The new page came up without
    the canvas the clip had just opened. No screen-off here: the page stays visible and connected throughout.

    The stale shell is made pending at orb-on through the shell's own hook (`diag.pendShellUpdate`), the same
    hold-then-quiet path checkFresh takes. PASS = the frame is still on screen after the reload."""
    start(rig, p, "fa")
    rig.cli("canvas", "close", "--lane", LANE)
    p.wait(800)
    orb(rig, p, False)
    out = rig.cli("say", "--lane", LANE, "--now", "--show", "fc", "This one is about the third frame.")
    p.wait(1500)
    navs: list[str] = []
    p.page.on("framenavigated", lambda f: navs.append(f.url) if f == p.page.main_frame else None)
    orb(rig, p, True)                                         # the held clip flushes and plays
    p.page.evaluate("() => window.cbShell.diag.pendShellUpdate()")   # live, so it is held for quiet
    t0 = time.time()
    quiet_inputs: list[dict] = []                            # what the quiet rule saw, so a miss names its cause
    while not navs and time.time() - t0 < 60:                # the clip ends, the quiet window passes, it reloads
        time.sleep(0.3)
        if len(quiet_inputs) < int((time.time() - t0) / 5) + 1:
            try:
                st = rig.cli("status")
                pg = p.page.evaluate("() => { const s = window.cbShell.state; return {playing: s.playing, "
                                     "queued: (s.clipQueue || []).length}; }")
                waiting = p.ui.evaluate("() => document.documentElement.hasAttribute('data-update-waiting')")
                quiet_inputs.append({"t": round(time.time() - t0, 1), "user_speaking": st.get("user_speaking"),
                                     "speech_active": st.get("speech_active"), **pg, "update_waiting": waiting})
            except Exception as exc:  # noqa: BLE001 — the page may be mid-reload
                quiet_inputs.append({"t": round(time.time() - t0, 1), "err": repr(exc)[:80]})
    reloaded = bool(navs)
    p.wait(2000)
    ok, seen = lands(rig, p, "fc", seconds=30)
    check(reloaded and ok, "K8 a held `say --show` played at orb-on, then the shell's quiet reload: its frame is "
                            "still on screen after the reload",
          {"say": {k: out.get(k) for k in ("ok", "spoke", "held", "code")}, "reloaded": reloaded,
           "quiet_inputs": quiet_inputs, **seen})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--relay-port", type=int, default=8796)
    ap.add_argument("--only", default="")
    ap.add_argument("--mode", choices=("tab", "app", "both"), default="both")
    ap.add_argument("--silent-mic", action="store_true",
                    help="the fake microphone plays silence instead of Chromium's tone, which otherwise keeps the "
                         "page's speaking signal on, so a quiet reload never comes (K8, 2026-11-13)")
    args = ap.parse_args()
    if {args.port, args.relay_port} & {8765, 8790, 8792}:
        raise SystemExit("that port is not a scratch server")
    try:     # BELOW_NORMAL, inherited by the server and the browser: this is JJ's working machine
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # type: ignore[attr-defined]
    except AttributeError:
        pass
    from playwright.sync_api import sync_playwright

    want = set(args.only.split(",")) if args.only else {"K1", "K1f", "K2", "K3", "K4", "K5", "K6", "K7", "K8"}
    rig = cs.Rig(args.port)
    relay = Relay(args.relay_port, args.port)
    try:
        rig.cli("lane", "add", LANE)
        rig.cli("lane", "switch", LANE)
        for fid in ("fa", "fb", "fc", "fd", "fe", "ff", "fg", "fh", "fi"):   # a 3x3 board: fa to fi is a flight
            rig.draw(LANE, fid)
            time.sleep(0.05)   # in order, so the packer lays them out in order
        time.sleep(2.5)
        with sync_playwright() as pw:
            launch = ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                      "--autoplay-policy=no-user-gesture-required"]
            if args.silent_mic:
                import tempfile
                import wave
                silent = os.path.join(tempfile.gettempdir(), "wakelook-silence.wav")
                with wave.open(silent, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(48000)
                    w.writeframes(b"\x00\x00" * 48000 * 30)
                launch.append(f"--use-file-for-fake-audio-capture={silent}")
            browser = pw.chromium.launch(args=launch)
            for mode in (["tab", "app"] if args.mode == "both" else [args.mode]):
                print(f"-- away as: {'a hidden tab (timers throttled)' if mode == 'tab' else 'the app in the background (timers paused)'}",
                      flush=True)
                for name, run in (("K1", k1), ("K1f", k1f), ("K2", k2), ("K3", k3), ("K4", k4), ("K5", k5), ("K6", k6),
                                  ("K7", k7), ("K8", k8)):
                    if name not in want:
                        continue
                    p = phone(browser, f"http://127.0.0.1:{args.relay_port}")   # a fresh tab each: no state carried over
                    p.app, MODE[0] = mode == "app", mode
                    try:
                        run(rig, p, relay)
                    except Exception as exc:   # noqa: BLE001 — one scenario's crash is a finding, not the end
                        check(False, f"{name} crashed", repr(exc)[:400])
                    finally:
                        relay.up()
                        p.close()
            browser.close()
    finally:
        rig.down()
    print(f"\n{len(cs.fails)} failed" + (": " + ", ".join(cs.fails) if cs.fails else ""))
    return 1 if cs.fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
