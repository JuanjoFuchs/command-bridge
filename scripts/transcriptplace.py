"""The transcript stays where he was when he looks away from it and comes back, on the real page at a phone's size.

    python scripts/transcriptplace.py [--view 360x740] [--shots DIR] [--root CHECKOUT] [--port 8811]

Serves CHECKOUT (default this one; another checkout is how the fault is shown on the page before a fix) on an isolated
server and loads the page as the Android app does. Each way of coming back is run twice, from the newest line and from a
place he scrolled up to: another agent and back, the app reconnecting (the whole log rebuilt), an agent reading a turn,
a canvas opened and closed, the transcript folded and unfolded (which opens at its end, on purpose), and the phone
turned. What is compared is the row at the top of the view and how far down it sits, after two seconds. Exit 1 on any.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import browser_low
from pagesplit import ui_frame
from phone_fit import size

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH_PORTS = range(8810, 8820)
TOKEN = "transcriptplace-check"
PHONE = (360, 740)     # a common phone; --view for another
LONG, SHORT = "atlas", "vega"
ROWS = 60


def history() -> dict:
    row = lambda i, lane: {"key": f"t:{i}", "from": "you", "id": i, "lane": lane, "addressed": True,  # noqa: E731
                           "text": f"line {i} for {lane}, long enough to wrap on a phone's width",
                           "wall": "2026-01-01T00:00:00"}
    return {"rows": [row(i, LONG) for i in range(1, ROWS + 1)] + [row(900 + i, SHORT) for i in range(2)], "more": False}


READY = """(lane) => window.__voiceTunnel.deliver({ type: 'ready', lanes: ['atlas', 'vega'], lane, default_lane: 'atlas',
  broadcast: 'everyone', waiting: {}, lane_states: {} })"""
LANE = """(lane) => window.__voiceTunnel.deliver({ type: 'lane', lanes: ['atlas', 'vega'], lane, waiting: {} })"""
CONSUMED = "() => window.__voiceTunnel.deliver({ type: 'consumed', cursor: 5, pending: 0 })"
OTHERS_LINE = "() => window.__voiceTunnel.addRow('vega', 'a line he is not shown', 'claude', 'c:999', 'vega')"
CANVAS = "(on) => document.body.classList.toggle('canvasopen', on)"
FOLD = "() => document.getElementById('collapse').click()"
SCROLL = "(up) => { const l = document.getElementById('log'); l.scrollTop = up ? 600 : l.scrollHeight; }"
WHERE = """() => {
  const l = document.getElementById('log'), top = l.getBoundingClientRect().top;
  const left = Math.round(l.scrollHeight - l.scrollTop - l.clientHeight);
  for (const r of l.querySelectorAll('.row')) { const b = r.getBoundingClientRect();
    if (b.height && b.bottom > top) return { id: r.dataset.id, off: Math.round(b.top - top), left,
                                             scroll: Math.round(l.scrollTop), high: l.scrollHeight }; }
  return { id: null, off: 0, left, scroll: Math.round(l.scrollTop), high: l.scrollHeight };
}"""


def moved(was: dict, now: dict, from_end: bool) -> list:
    """What is wrong with where he is now, given where he was."""
    if was["id"] is None or now["id"] is None:
        return ["no row was on screen, so nothing was measured"]
    if from_end:
        return [] if now["left"] <= 2 else [f"he was at the newest line; now {now['left']}px above it (scroll {now['scroll']})"]
    if was["left"] < 100 or was["scroll"] < 100:
        return [f"he was not scrolled up in the middle of the log, so nothing was measured: {was}"]
    if now["id"] != was["id"] or abs(now["off"] - was["off"]) > 2:
        return [f"he was at row {was['id']} ({was['off']}px); now at row {now['id']} ({now['off']}px), "
                f"{now['left']}px above the newest line"]
    return []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default=None, help="directory to write one PNG per way of coming back")
    ap.add_argument("--view", type=size, default=PHONE, help="the page's size upright (default: 360x740)")
    ap.add_argument("--root", default=HERE, help="the checkout whose page is served (default: this one)")
    ap.add_argument("--port", type=int, default=8811)
    args = ap.parse_args()
    wide, high = args.view
    if args.port not in SCRATCH_PORTS:
        print(json.dumps({"error": f"port {args.port} is not a scratch port", "code": "port_outside_scratch",
                          "remedy": f"pass --port in {SCRATCH_PORTS.start}-{SCRATCH_PORTS.stop - 1}"}))
        return 2
    with socket.socket() as s:
        s.settimeout(0.5)
        if s.connect_ex(("127.0.0.1", args.port)) == 0:   # a leftover server would be measured instead of ours
            print(json.dumps({"error": f"port {args.port} is in use", "code": "port_busy", "remedy": "pass another --port"}))
            return 2
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)
    root = os.path.abspath(args.root)
    home = tempfile.mkdtemp(prefix="command-bridge-place-home-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=tempfile.mkdtemp(prefix="command-bridge-place-"), PYTHONPATH=root,
               USERPROFILE=home, HOME=home, HOMEPATH=home,
               # nothing spoken or heard here, so no voice, and no model on the graphics card
               COMMAND_BRIDGE_ENV_FILE=os.path.join(home, "none.env"), COMMAND_BRIDGE_TTS="none",
               COMMAND_BRIDGE_TTS_PROVIDER="cpu", COMMAND_BRIDGE_ASR_PROVIDER="cpu")
    server = subprocess.Popen([sys.executable, os.path.join(root, "bin", "command-bridge-run.py"), "serve", "--session",
                               "place", "--port", str(args.port), "--token", TOKEN],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    failures = []
    try:
        deadline = time.time() + 90
        while True:
            if server.poll() is not None or time.time() > deadline:
                raise SystemExit("the server never became healthy")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/health", timeout=2) as r:
                    if json.loads(r.read().decode() or "{}").get("ok"):
                        break
            except OSError:
                pass
            time.sleep(0.3)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--disable-gpu"])

            def another_agent(top, page):
                page.evaluate(LANE, SHORT)
                top.wait_for_timeout(400)
                page.evaluate(LANE, LONG)

            def reconnect(top, page):
                page.evaluate(CONSUMED)
                page.evaluate(READY, LONG)

            def hidden_line(top, page):
                page.evaluate(OTHERS_LINE)

            def turn_read(top, page):
                page.evaluate(CONSUMED)

            def canvas(top, page):
                page.evaluate(CANVAS, True)
                top.wait_for_timeout(400)
                page.evaluate(CANVAS, False)

            def fold(top, page):
                page.evaluate(FOLD)
                top.wait_for_timeout(400)
                page.evaluate(FOLD)

            def reload(top, page):
                page.evaluate("() => setTimeout(() => location.reload(), 0)")
                top.wait_for_timeout(1500)
                ui_frame(top).evaluate(READY, LONG)

            def sideways(top, page):
                top.set_viewport_size({"width": high, "height": wide})
                top.wait_for_timeout(400)
                top.set_viewport_size({"width": wide, "height": high})

            ways = [("another agent and back", another_agent, (False, True)), ("the app reconnecting", reconnect, (False, True)),
                    ("an agent reading a turn", turn_read, (False, True)), ("a canvas opened and closed", canvas, (False, True)),
                    ("another agent's line", hidden_line, (False, True)),
                    ("folded and unfolded", fold, (False,)), ("the phone turned", sideways, (False,)), ("the page reloaded", reload, (False, True))]
            for name, way, places in ways:
                for up in places:
                    top = browser.new_page(viewport={"width": wide, "height": high})
                    top.add_init_script("window.EventSource = function () { this.addEventListener = function () {};"
                                        " this.close = function () {}; };")
                    top.route("**/history*", lambda r: r.fulfill(status=200, content_type="application/json",
                                                                 body=json.dumps(history())))
                    top.goto(f"http://127.0.0.1:{args.port}/?token={TOKEN}&native=1&app=0.9.2&path=home", wait_until="load")
                    page = ui_frame(top)
                    page.evaluate(READY, LONG)
                    page.wait_for_function("(n) => [...document.querySelectorAll('#log .row')]"
                                           ".filter((r) => !r.classList.contains('offscope')).length === n", arg=ROWS,
                                           timeout=15000)
                    top.wait_for_timeout(500)
                    page.evaluate(SCROLL, up)
                    top.wait_for_timeout(600)   # the page saves his place once he stops scrolling
                    was = page.evaluate(WHERE)
                    way(top, page)
                    top.wait_for_timeout(2000)
                    now = ui_frame(top).evaluate(WHERE)   # (a reload left the old frame behind)
                    found = moved(was, now, not up)
                    label = f"{name}, from {'a place he scrolled up to' if up else 'the newest line'}"
                    print(f"{'PASS' if not found else 'FAIL'}  {label}   {json.dumps(now)}")
                    for f in found:
                        print(f"      -> {f}")
                        failures.append(label)
                    if args.shots:
                        top.screenshot(path=os.path.join(args.shots, label.replace(" ", "-").replace(",", "") + ".png"))
                    top.close()
            browser.close()
    finally:
        server.terminate()
    print("\nALL PASS" if not failures else f"\n{len(failures)} FAILURES")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
