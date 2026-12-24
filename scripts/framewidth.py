"""Responsive frame width + per-device legibility — does a markdown frame use the canvas THIS screen has,
and does the reading an agent's `say` is gated on come from a screen that is actually showing it?

JJ: "we changed the width of the frames so that they fit my phone in vertical mode. But why
are we enforcing that same width when I'm in the computer? ... they should adapt to the available space
on the canvas, to the screen real estate" — "something that the tool handles by itself dynamically
without the agent having to know to do all of that."

Renders the REAL page (shell -> /ui -> /canvas iframe) at a computer and a phone viewport, with the
canvas opened the way an agent opens it (`canvas open`, `point --look`), and checks:

    W1  computer 1440x900: a paragraph frame is as wide as a 1:1 `look` can show (canvas - 80px gutter),
        not a fixed phone-friendly column, and its text reports readable
    W2  phone 390x844: the same frame still fits a 1:1 `look` across, and reports readable
    W3  a phone whose canvas is CLOSED does not overwrite the open computer's legibility reading
    W4  the `fit_scale` status reports for a long document is the zoom `point --look` actually lands on

Expected values come from the viewport geometry and the camera's own transform, never from the page's
sizing code. ISOLATED: its own COMMAND_BRIDGE_DIR and port 8799 (never 8765), token `probe`.

    <repo>/venv/Scripts/python scripts/framewidth.py [--shots DIR]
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
import harness_voice

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "bin", "command-bridge-run.py")
PORT = 8799
TOKEN = "probe"
BASE = f"http://127.0.0.1:{PORT}"
GUTTER = 80          # the margin `look` leaves around a focused frame (page.py FOCUS_MARGIN)
sys.path.insert(0, ROOT)
# after the sys.path line above: a script run from scripts/ finds the package only through it
from command_bridge.config import CANVAS_READABLE_PX as FLOOR  # noqa: E402
from command_bridge.config import DEFAULT_SESSION  # noqa: E402

PARA = ("A frame's text should use the room the canvas actually has. On a computer the canvas is wide, "
        "so a paragraph that wraps at a phone's line length leaves most of the screen empty beside a "
        "narrow column, and the camera has to zoom out to show a tall card that did not need to be tall.")
TABLE = ("| Option | Width | Font | Verdict |\n|---|---|---|---|\n"
         "| Fixed 30ch | narrow | 15px | wastes the computer |\n"
         "| Fixed 68ch | half | 15px | tiny on the phone |\n"
         "| Responsive | adapts | 15px | readable on both |\n")
LONG = "\n\n".join(f"Paragraph {i}. " + "Some email prose that goes on for a while, " * 7 for i in range(80))

CARD = """(id) => { const c = [...document.querySelectorAll('.card')].find(e => e.offsetWidth > 0
            && e.querySelector('.bar') && e.querySelector('.bar').textContent.includes(id));
  const v = document.querySelector('main').getBoundingClientRect();
  const p = c && c.querySelector('.md p');
  const m = getComputedStyle(document.getElementById('stage')).transform;
  return { card_w: c ? c.offsetWidth : null, canvas_w: Math.round(v.width), canvas_h: Math.round(v.height),
           p_font: p ? parseFloat(getComputedStyle(p).fontSize) : null,
           cam_k: m && m.startsWith('matrix(') ? +m.slice(7).split(',')[0] : 1 }; }"""

fails: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail else ""))
    if not ok:
        fails.append(label)


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(f"{BASE}{path}?token={TOKEN}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"{}")


def status_frame(lane: str, fid: str) -> dict:
    with urllib.request.urlopen(f"{BASE}/canvas/status", timeout=10) as r:
        for f in json.loads(r.read()).get("lanes", {}).get(lane, []):
            if f.get("id") == fid:
                return f
    return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default="", help="write PNGs here")
    args = ap.parse_args()
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)

    sdir = tempfile.mkdtemp(prefix="command-bridge-framewidth-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, **harness_voice.env(),
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"))
    log = open(os.path.join(sdir, "serve.log"), "wb")
    print(f"isolated server on :{PORT}, session dir {sdir}")
    server = subprocess.Popen([sys.executable, RUN, "serve", "--port", str(PORT), "--token", TOKEN],
                              stdout=log, stderr=subprocess.STDOUT, env=env)

    def cli(*a: str) -> str:
        return subprocess.run([sys.executable, RUN, *a], capture_output=True, text=True, env=env).stdout

    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"{BASE}/health", timeout=2)
                break
            except Exception:  # noqa: BLE001 — not up yet
                time.sleep(0.5)
        with urllib.request.urlopen(f"{BASE}/canvas/status", timeout=10) as r:
            lane = json.loads(r.read()).get("live_lane") or "main"
        folder = os.path.join(sdir, f"{DEFAULT_SESSION}.canvas", lane)
        os.makedirs(folder, exist_ok=True)

        def write(fid: str, text: str) -> None:
            with open(os.path.join(folder, f"{fid}.md"), "w", encoding="utf-8") as f:
                f.write(text)

        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p)

            def open_page(w: int, h: int):
                page = browser.new_page(viewport={"width": w, "height": h})
                page.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
                page.wait_for_timeout(3500)
                return page

            def canvas(page):
                return next(f for f in page.frames if "/canvas" in f.url)

            def shot(page, name):
                if args.shots:
                    page.screenshot(path=os.path.join(args.shots, f"framewidth-{name}.png"))

            write("width", PARA + "\n\n" + TABLE)
            time.sleep(1)

            # ---- W1: the computer -------------------------------------------------------------
            desk = open_page(1440, 900)
            cli("point", "width", "--look", "--lane", lane)
            desk.wait_for_timeout(2500)
            d = canvas(desk).evaluate(CARD, "width")
            room = d["canvas_w"] - GUTTER
            check(d["card_w"] is not None and room - 24 <= d["card_w"] <= room,
                  "W1 computer: paragraph frame spans the width a 1:1 look shows",
                  f"card {d['card_w']}px, room {room}px (canvas {d['canvas_w']}px)")
            sf = status_frame(lane, "width")
            check(sf.get("readable") is True, "W1 computer: reported readable",
                  f"min_font_px {sf.get('min_font_px')} (floor {FLOOR:g})")
            desk_reading = sf.get("min_font_px")
            shot(desk, "desktop")

            # ---- W3: a phone with its canvas CLOSED joins; it must not overwrite the reading ---
            phone = open_page(390, 844)
            canvas(phone).evaluate("() => dispatchEvent(new Event('resize'))")   # its report beat
            phone.wait_for_timeout(1500)
            sf = status_frame(lane, "width")
            check(sf.get("min_font_px") == desk_reading,
                  "W3 closed phone canvas leaves the computer's reading alone",
                  f"computer {desk_reading}px, status now {sf.get('min_font_px')}px "
                  f"(fit {sf.get('fit_scale')})")
            desk.close()

            # ---- W2: the phone, canvas open ---------------------------------------------------
            cli("point", "width", "--look", "--lane", lane)
            phone.wait_for_timeout(2500)
            m = canvas(phone).evaluate(CARD, "width")
            room = m["canvas_w"] - GUTTER
            check(m["card_w"] is not None and m["card_w"] <= room,
                  "W2 phone: paragraph frame fits a 1:1 look across",
                  f"card {m['card_w']}px, room {room}px (canvas {m['canvas_w']}px)")
            sf = status_frame(lane, "width")
            check(sf.get("readable") is True, "W2 phone: reported readable",
                  f"min_font_px {sf.get('min_font_px')} (floor {FLOOR:g})")
            shot(phone, "phone")

            # ---- W4: a long document — status's fit is the zoom `look` lands on ----------------
            # `look` is the camera move the legibility reading is defined against (`say --show` sends
            # it; spec 019's "the zoom `look` lands on"). `point --look` frames with a tighter gutter.
            write("letter", LONG)
            phone.wait_for_timeout(2000)
            post("/canvas/look", {"id": "letter", "lane": lane})
            phone.wait_for_timeout(2500)
            k = canvas(phone).evaluate(CARD, "letter")["cam_k"]
            sf = status_frame(lane, "letter")
            fs = sf.get("fit_scale")
            check(fs is not None and abs(fs - k) <= 0.02 * k,
                  "W4 long document: reported fit_scale is the zoom look lands on",
                  f"look k={k:.3f}, status fit_scale={fs}, min_font_px={sf.get('min_font_px')}")
            shot(phone, "phone-letter")
            phone.close()
            browser.close()
    finally:
        server.terminate()

    print()
    print("ALL PASS" if not fails else f"{len(fails)} FAILURES: {fails}")
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
