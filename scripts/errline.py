"""The error line can be read: below the header, over whatever is under it, at phone and desktop width, light and dark.

    python scripts/errline.py [--shots DIR] [--root CHECKOUT]

It was on the stage, which runs under the header: the bar's buttons lay on it and its glass washed it out, so "no token",
"microphone unavailable" and "this page's key has changed" were on the page and unreadable. The words being there proves
nothing, so this asks the browser what is on top at the line's own place. Every view he can be in: the graph, the tree,
an open canvas, a page still loading. Serves CHECKOUT's page (default this one; another is how the fault is shown) as
static files: no Command Bridge server. Needs Playwright. Exit 1 on any problem.
"""
from __future__ import annotations

import argparse
import functools
import http.server
import os
import sys
import threading

import browser_low
from pagesplit import SplitPages

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIZES = {"phone-360": (360, 740), "phone-412": (412, 880), "landscape": (844, 390), "desktop": (1440, 900)}
MESSAGES = ("no token in URL — append ?token=…", "microphone unavailable: Permission denied",
            "this page's key has changed — open it again from its new address")
VIEWS = {
    "graph": "() => {}",
    "tree": "() => document.querySelector('#repolayout [data-mode=tree]').click()",
    "canvas": "() => { document.getElementById('sharecanvas').srcdoc = '<body style=\"background:#fff\">a frame';"
              " document.body.classList.add('canvasopen'); }",
    "loading": "() => document.body.classList.add('booting')",
}

MEASURE = """(text) => {
  const err = document.getElementById('err'), head = document.getElementById('head').getBoundingClientRect();
  err.textContent = text; err.hidden = false;
  const range = document.createRange(); range.selectNodeContents(err);
  const lines = [...range.getClientRects()].filter((r) => r.width > 0), box = err.getBoundingClientRect();
  // Taps go through the line, and the hit test follows taps: for the question "what is on top", it takes them.
  err.style.pointerEvents = 'auto';
  const over = new Set();
  for (const r of lines) for (let i = 0; i <= 20; i++) for (const f of [.2, .5, .8]) {
    const x = r.left + 1 + (r.width - 2) * i / 20, y = r.top + r.height * f;
    const hit = document.elementFromPoint(x, y);
    if (hit !== err) over.add(hit ? hit.tagName + (hit.id ? '#' + hit.id : '') : 'nothing');
  }
  err.style.pointerEvents = '';
  // Its colours as the browser paints them, and any see-through or filter between it and the page.
  const ctx = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
  const rgba = (c) => { ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = c; ctx.fillRect(0, 0, 1, 1);
                        return [...ctx.getImageData(0, 0, 1, 1).data]; };
  const lum = (c) => { const [r, g, b] = c.map((v) => (v /= 255) <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4);
                       return .2126 * r + .7152 * g + .0722 * b; };
  const css = getComputedStyle(err), fg = rgba(css.color), bg = rgba(css.backgroundColor), a = lum(fg), b = lum(bg);
  const dimmed = [];
  for (let el = err; el; el = el.parentElement) {
    const s = getComputedStyle(el);
    if (s.opacity !== '1' || s.filter !== 'none') dimmed.push(el.id || el.tagName);
  }
  return { lines: lines.length, over: [...over], dimmed, solid: bg[3] === 255, px: parseFloat(css.fontSize),
           contrast: (Math.max(a, b) + .05) / (Math.min(a, b) + .05), headBottom: head.bottom, taps: css.pointerEvents,
           box: { left: box.left, right: box.right, top: box.top, bottom: box.bottom }, w: innerWidth, h: innerHeight };
}"""


def problems(m: dict) -> list[str]:
    """What stops him reading it, from one MEASURE. PURE."""
    if not m["lines"]:
        return ["it is not on screen"]
    out, box = [], m["box"]
    if m["over"]:
        out.append(f"covered by {', '.join(m['over'])}")
    if box["top"] < m["headBottom"]:
        out.append(f"starts {m['headBottom'] - box['top']:.0f} px inside the header")
    if box["left"] < 0 or box["right"] > m["w"] or box["bottom"] > m["h"]:
        out.append("runs off the screen")
    if not m["solid"]:
        out.append("what is behind it shows through")
    elif m["contrast"] < 4.5:
        out.append(f"contrast {m['contrast']:.1f}, under 4.5")
    if m["dimmed"]:
        out.append(f"dimmed by {', '.join(m['dimmed'])}")
    if m["px"] < 12:
        out.append(f"{m['px']:.1f} px text, under 12")
    if m["taps"] != "none":
        out.append("takes the taps meant for what is under it")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shots", help="directory for one PNG per case, with the longest message")
    ap.add_argument("--root", default=HERE, help="the checkout whose page is served (default: this one)")
    args = ap.parse_args()
    from playwright.sync_api import sync_playwright
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)
    web = os.path.join(os.path.abspath(args.root), "command_bridge", "web")
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(SplitPages, directory=web))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    bad = cases = 0
    try:
        with sync_playwright() as pw:
            browser = browser_low.launch(pw)
            for theme in ("dark", "light"):
                for size, (w, h) in SIZES.items():
                    for view, setup in VIEWS.items():
                        page = browser.new_page(viewport={"width": w, "height": h}, color_scheme=theme)
                        page.goto(f"http://127.0.0.1:{httpd.server_address[1]}/ui?mock=fleet", wait_until="load")
                        page.evaluate(setup)
                        page.wait_for_timeout(300)
                        for text in MESSAGES:
                            cases += 1
                            found = problems(page.evaluate(MEASURE, text))
                            bad += bool(found)
                            if found:
                                print(f"FAIL {theme} {size} {view} \"{text[:24]}…\": {'; '.join(found)}")
                        if args.shots:
                            page.screenshot(path=os.path.join(args.shots, f"{size}-{view}-{theme}.png"))
                        page.close()
            browser.close()
    finally:
        httpd.shutdown()
    print(f"{cases - bad} of {cases} cases can be read")
    return 1 if bad or not cases else 0


if __name__ == "__main__":
    sys.exit(main())
