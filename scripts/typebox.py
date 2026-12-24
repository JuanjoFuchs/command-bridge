"""The open text box hides nothing: at a phone's size with its keyboard down and up, the page ends above the box.

    python scripts/typebox.py [--view 360x740 360x410] [--shots DIR] [--root CHECKOUT] [--port 8810]

Serves CHECKOUT (default this one; another checkout is how the fault is shown on the page before a fix) on an isolated
server, loads the page as the Android app does at a phone's size, opens the box, then shrinks the window the way a
keyboard does. Three views: the repo graph with the transcript open, the same with it folded, and an agent's canvas.
In each, everything he reads or taps must end above the box, the newest row must still be on screen, a refusal must
cover nothing, "Sending…" must not move the page, and closing the box must give the whole page back. Exit 1 on any.
"""
from __future__ import annotations

import argparse
import json
import os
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
TOKEN = "typebox-check"
KEYBOARD_DOWN, KEYBOARD_UP = (360, 740), (360, 410)     # a common phone; --view for another
LANES = [f"agent{i}" for i in range(12)]   # enough that the dots wrap
ROWS = 12

FRAME = ("<body style='margin:0;height:100vh;display:flex;flex-direction:column;justify-content:space-between;"
         "font:16px sans-serif;background:#fff;color:#222'><p>The frame's first line</p><p>The frame's last line</p>")

# One view of the page. The event stream is stubbed, so nothing but this sets what is open.
VIEW = """([view, frame]) => {
  const sc = document.getElementById('sharecanvas'), b = document.body;
  b.classList.add('sharing');
  b.classList.toggle('canvasopen', view === 'canvas');
  if (view === 'canvas') sc.srcdoc = frame;
  const log = document.getElementById('log'), fold = document.getElementById('collapse');
  if (log.hidden !== (view !== 'transcript')) fold.click();
}"""

MEASURE = """() => {
  const R = (el) => { const b = el.getBoundingClientRect();
    return { top: b.top, bottom: b.bottom, left: b.left, right: b.right, w: b.width, h: b.height }; };
  const shown = (el) => { const r = R(el); return r.w > 0 && r.h > 0 && getComputedStyle(el).visibility !== 'hidden'; };
  const box = document.getElementById('typebox'), log = document.getElementById('log');
  const name = (el) => el.id ? '#' + el.id : el.className ? '.' + String(el.className).split(' ')[0] : el.tagName;
  const parts = [...document.querySelectorAll('button, select, #orbs, .laneorb, #head, #stage, #fleetcanvas, #sharecanvas, #log')]
    .filter((el) => !box.contains(el) && shown(el)).map((el) => {
      // What can be seen of it: a card further down a list that scrolls is not under the box.
      const r = R(el);
      for (let up = el.parentElement; up; up = up.parentElement)
        if (/auto|scroll/.test(getComputedStyle(up).overflowY)) r.bottom = Math.min(r.bottom, R(up).bottom);
      return { name: name(el), ...r }; });
  const rows = [...log.querySelectorAll('.row')].filter(shown), last = rows[rows.length - 1];
  return { winH: innerHeight, box: R(box), state: document.getElementById('typestate').textContent, parts,
           logTop: R(log).top, logBottom: R(log).bottom, logShown: shown(log), rows: rows.length,
           lastBottom: last ? R(last).bottom : null, bodyH: R(document.body).h };
}"""


def problems(m: dict, want_transcript: bool) -> list:
    """What the open box hides, from one measurement of the page."""
    out, top = [], m["box"]["top"]
    if m["box"]["h"] <= 0 or m["box"]["bottom"] > m["winH"] + 1 or top < 0:
        return [f"the box is not on screen: {m['box']}"]
    names = {p["name"] for p in m["parts"]}
    for need in ("#head", "#stage", "#typebtn"):
        if need not in names:
            out.append(f"{need} was not on the page, so nothing was measured")
    for p in m["parts"]:
        if p["bottom"] > top + 1:
            out.append(f"{p['name']} ends at {p['bottom']:.0f}, under the box at {top:.0f}")
    if want_transcript:
        if not m["logShown"] or not m["rows"]:
            out.append("the transcript was not on the page, so nothing was measured")
        elif m["lastBottom"] > min(m["logBottom"], top) + 1 or m["lastBottom"] <= m["logTop"]:
            out.append(f"the newest row ends at {m['lastBottom']:.0f}; the transcript shows {m['logTop']:.0f} to "
                       f"{min(m['logBottom'], top):.0f}")
    return out


def wait_for_health(server, port: int, limit_s: float = 90.0) -> None:
    deadline = time.time() + limit_s
    while time.time() < deadline:
        if server.poll() is not None:
            raise SystemExit(f"the server exited before it was healthy (code {server.returncode})")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if json.loads(r.read().decode() or "{}").get("ok"):
                    return
        except OSError:
            pass
        time.sleep(0.3)
    raise SystemExit(f"the server was not healthy within {limit_s:.0f}s")


def port_taken(port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default=None, help="directory to write one PNG per step")
    ap.add_argument("--view", nargs=2, type=size, default=(KEYBOARD_DOWN, KEYBOARD_UP), metavar=("DOWN", "UP"),
                    help="the page's size with the keyboard down and up (default: 360x740 360x410)")
    ap.add_argument("--root", default=HERE, help="the checkout whose page is served (default: this one)")
    ap.add_argument("--port", type=int, default=SCRATCH_PORTS.start)
    args = ap.parse_args()
    tall, short = args.view
    if args.port not in SCRATCH_PORTS:
        print(json.dumps({"error": f"port {args.port} is not a scratch port", "code": "port_outside_scratch",
                          "remedy": f"pass --port in {SCRATCH_PORTS.start}-{SCRATCH_PORTS.stop - 1}"}))
        return 2
    if port_taken(args.port):   # a leftover server would be measured instead of ours
        print(json.dumps({"error": f"port {args.port} is in use", "code": "port_busy", "remedy": "pass another --port"}))
        return 2
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)
    root = os.path.abspath(args.root)
    home = tempfile.mkdtemp(prefix="command-bridge-typebox-home-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=tempfile.mkdtemp(prefix="command-bridge-typebox-"), PYTHONPATH=root,
               USERPROFILE=home, HOME=home, HOMEPATH=home,
               # nothing spoken or heard here, so no voice, and no model on the graphics card
               COMMAND_BRIDGE_ENV_FILE=os.path.join(home, "none.env"), COMMAND_BRIDGE_TTS="none",
               COMMAND_BRIDGE_TTS_PROVIDER="cpu", COMMAND_BRIDGE_ASR_PROVIDER="cpu")
    server = subprocess.Popen([sys.executable, os.path.join(root, "bin", "command-bridge-run.py"), "serve", "--session",
                               "typebox", "--port", str(args.port), "--token", TOKEN],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    history = [{"key": f"t:{i}", "from": "you", "id": i, "lane": None, "addressed": True,
                "text": f"line {i} of the transcript, long enough to wrap on a phone's width", "wall": "2026-01-01T00:00:00"}
               for i in range(ROWS)]
    failures = []
    try:
        wait_for_health(server, args.port)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--disable-gpu"])
            for view in ("transcript", "graph", "canvas"):
                top = browser.new_page(viewport={"width": tall[0], "height": tall[1]})
                top.add_init_script("window.EventSource = function () { this.addEventListener = function () {};"
                                    " this.close = function () {}; };")
                top.route("**/history*", lambda r: r.fulfill(status=200, content_type="application/json",
                                                             body=json.dumps({"rows": history})))
                top.goto(f"http://127.0.0.1:{args.port}/?token={TOKEN}&native=1&app=0.9.2&path=home", wait_until="load")
                page = ui_frame(top)
                rows = "(n) => document.querySelectorAll('#log .row').length === n"
                page.wait_for_function(rows, arg=ROWS, timeout=15000)
                page.evaluate("(L) => window.__voiceTunnel.deliver({ type: 'ready', lanes: L, lane: L[0],"
                              " default_lane: L[0], broadcast: 'everyone', waiting: {}, lane_states: {} })", LANES)
                page.wait_for_function(rows, arg=ROWS, timeout=15000)
                page.evaluate(VIEW, [view, FRAME])
                page.evaluate("() => { const l = document.getElementById('log'); l.scrollTop = l.scrollHeight; }")
                top.wait_for_timeout(500)
                before = page.evaluate(MEASURE)["bodyH"]

                def step(name, found, view=view, top=top):
                    print(f"{'PASS' if not found else 'FAIL'}  {view}: {name}")
                    for f in found:
                        print(f"      -> {f}")
                        failures.append(f"{view}, {name}: {f}")
                    if args.shots:
                        top.screenshot(path=os.path.join(args.shots, f"typebox-{view}-{name.replace(' ', '-')}.png"))

                def look(name, view=view, top=top, page=page, step=step):
                    top.wait_for_timeout(400)
                    m = page.evaluate(MEASURE)
                    step(name, problems(m, view == "transcript"))
                    return m
                page.evaluate("() => document.getElementById('typebtn').click()")
                look("keyboard down")
                top.set_viewport_size({"width": short[0], "height": short[1]})
                up = look("keyboard up")
                # Scrolled up, he keeps his place when the page gets shorter.
                if view == "transcript":
                    top.set_viewport_size({"width": tall[0], "height": tall[1]})
                    top.wait_for_timeout(400)
                    place = "() => Math.round(document.getElementById('log').scrollTop)"
                    page.evaluate("() => { document.getElementById('log').scrollTop = 120; }")
                    top.wait_for_timeout(200)
                    was = page.evaluate(place)
                    top.set_viewport_size({"width": short[0], "height": short[1]})
                    top.wait_for_timeout(400)
                    now = page.evaluate(place)
                    step("scrolled up", [] if was > 0 and abs(now - was) <= 1 else [f"his place went from {was} to {now}"])
                    page.evaluate("() => { const l = document.getElementById('log'); l.scrollTop = l.scrollHeight; }")
                # "Sending…": the button is held, the state is short, and it comes on every send.
                page.evaluate("() => { const s = document.getElementById('typesend'); s.disabled = true;"
                              " s.setAttribute('aria-busy', 'true');"
                              " document.getElementById('typestate').textContent = 'Sending\\u2026'; }")
                top.wait_for_timeout(300)
                held = page.evaluate(MEASURE)
                step("sending moves nothing", [] if abs(held["bodyH"] - up["bodyH"]) < 1 else
                     [f"the page went from {up['bodyH']:.0f} to {held['bodyH']:.0f} high"])
                page.evaluate("() => { const s = document.getElementById('typesend'); s.disabled = false;"
                              " s.setAttribute('aria-busy', 'false');"
                              " document.getElementById('typestate').textContent = 'Not confirmed. Send again?'; }")
                look("a refusal")
                top.set_viewport_size({"width": tall[1], "height": tall[0]})
                look("held sideways")
                page.evaluate("() => { document.getElementById('typestate').textContent = '';"
                              " document.getElementById('typebtn').click(); }")
                top.set_viewport_size({"width": tall[0], "height": tall[1]})
                top.wait_for_timeout(400)
                after = page.evaluate(MEASURE)["bodyH"]
                step("closed again", [] if abs(after - before) < 1 else
                     [f"the page was {before:.0f} high before the box opened and is {after:.0f} now"])
                top.close()
            browser.close()
    finally:
        server.terminate()
    print("\nALL PASS" if not failures else f"\n{len(failures)} FAILURES")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
