"""The view under glass, in a real browser on the mock (never the live server): shots, the refresh, and the phone's cost.

JJ: the view fills the page and the top bar, the transcript and the agent cards' full-height
strip are glass over it; the speaking bubble sits under the top bar. The review of
025c1dd asked for (b) the phone's cost of the blur and (d) the glass refreshing on a fold and a resize. This serves
command_bridge/web statically (no server, no model) and opens `?mock=fleet`:

  shots    desktop 1849x1103 and phone 411x860, transcript folded and open, plus an agent's speaking bubble folded;
  refresh  after a fold, an unfold and a window resize, --glass-top/--glass-right/--glass-bottom match the bars;
  cost     at 390x844 with the CPU slowed 4x, frame intervals p50/p95 over 4 s, glass vs the same page with every
           backdrop-filter off. The colony can't be measured here: a mock has no TNI behind it.

    python scripts/glassprobe.py <out-dir>        # one JSON line of findings; exits 1 on a refresh mismatch
"""
from __future__ import annotations

import functools
import http.server
import json
import pathlib
import statistics
import sys
import threading

import browser_low

WEB = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"
NO_BLUR = "*, *::before, *::after { -webkit-backdrop-filter: none !important; backdrop-filter: none !important; }"

READ_GLASS = """() => {
  const s = document.body.style, px = (k) => Math.round(parseFloat(s.getPropertyValue(k)) || 0);
  const head = document.getElementById('head').getBoundingClientRect();
  const log = document.getElementById('log'), lr = log.getBoundingClientRect(), open = !log.hidden && lr.width > 0;
  const phone = matchMedia('(max-width:759.98px) and (orientation: portrait), (max-width:559.98px)').matches;
  return { vars: { top: px('--glass-top'), right: px('--glass-right'), bottom: px('--glass-bottom') },
           want: { top: Math.round(head.bottom),
                   right: open && !phone ? Math.round(innerWidth - lr.left) : 0,
                   bottom: open && phone ? Math.round(innerHeight - lr.top) : 0 },
           open, phone };
}"""

FRAMES = """() => new Promise((done) => {
  const t = []; let last = performance.now(); const end = last + 4000;
  const step = (now) => { t.push(now - last); last = now; if (now < end) requestAnimationFrame(step); else done(t); };
  requestAnimationFrame(step);
})"""

FOLD = """(want) => { const c = document.getElementById('collapse');
  const open = c && c.getAttribute('aria-expanded') !== 'false'; if (c && open !== want) c.click(); }"""


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)


def main(out: str) -> int:
    from playwright.sync_api import sync_playwright

    pathlib.Path(out).mkdir(parents=True, exist_ok=True)
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 — the base class's own parameter name
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(WEB)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/index.html?mock=fleet"
    found: dict = {"shots": [], "refresh": [], "cost": {}}
    bad = []
    try:
        with sync_playwright() as p:
            b = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])

            def opened(w: int, h_: int):
                pg = b.new_page(viewport={"width": w, "height": h_}, color_scheme="dark")
                pg.goto(url)
                pg.wait_for_function("() => document.body.classList.contains('fleet') && "
                                     "document.querySelectorAll('#orbs .laneorb').length > 0", timeout=30000)
                # the tree tab: the mock's sunflower ² has no gatherer behind it, so it draws nothing to see glass over
                pg.evaluate("() => { const t = [...document.querySelectorAll('#repolayout button')]"
                            ".find((x) => /tree/i.test(x.textContent)); if (t) t.click(); }")
                pg.wait_for_timeout(2500)
                return pg

            for label, (w, h_) in (("desktop", (1849, 1103)), ("phone", (411, 860))):
                pg = opened(w, h_)
                for state, want_open in (("open", True), ("folded", False)):
                    pg.evaluate(FOLD, want_open)
                    pg.wait_for_timeout(600)
                    shot = f"{out}/glass-{label}-{state}.png"
                    pg.screenshot(path=shot)
                    found["shots"].append(shot)
                    g = pg.evaluate(READ_GLASS)
                    found["refresh"].append({"case": f"{label} {state}", **g})
                    if g["vars"] != g["want"]:
                        bad.append(f"{label} {state}: glass vars {g['vars']} != bars {g['want']}")
                # the speaking bubble, transcript folded: under the top bar, right of the card strip
                pg.evaluate("() => window.__voiceTunnel.addRow('magnus', 'The layout is live: the view fills the "
                            "page, and the bars are glass over it.', 'claude', 9002, 'magnus')")
                pg.wait_for_timeout(500)
                shot = f"{out}/glass-{label}-bubble.png"
                pg.screenshot(path=shot)
                found["shots"].append(shot)
                # the glass top is the bar, plus a phone's dot row (glassInsets.top): the bubble sits 8 px under it
                bub = pg.evaluate("() => { const r = document.getElementById('saidbubble').getBoundingClientRect();"
                                  " return { top: Math.round(r.top), left: Math.round(r.left), w: Math.round(r.width),"
                                  " glassTop: window.__voiceTunnel.glassNow().top }; }")
                found.setdefault("bubble", {})[label] = bub
                if not bub["w"] or abs(bub["top"] - (bub["glassTop"] + 8)) > 1:
                    bad.append(f"{label}: the speaking bubble's top {bub['top']} is not 8 px under the glass "
                               f"({bub['glassTop']})")
                # a resize: the glass follows without a render of the graph
                pg.set_viewport_size({"width": w - 200 if w > 600 else w, "height": h_ - 120})
                pg.wait_for_timeout(500)
                g = pg.evaluate(READ_GLASS)
                found["refresh"].append({"case": f"{label} resized", **g})
                if g["vars"] != g["want"]:
                    bad.append(f"{label} resized: glass vars {g['vars']} != bars {g['want']}")
                pg.close()

            # the phone's cost of the blur, sunflower view, CPU slowed 4x (the colony needs a TNI the mock lacks)
            for mode in ("glass", "no-blur"):
                pg = opened(390, 844)
                if mode == "no-blur":
                    pg.add_style_tag(content=NO_BLUR)
                cdp = pg.context.new_cdp_session(pg)
                cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
                pg.wait_for_timeout(500)
                t = pg.evaluate(FRAMES)[5:]
                found["cost"][mode] = {"frames": len(t), "p50_ms": _pct(t, 0.5), "p95_ms": _pct(t, 0.95),
                                       "mean_ms": round(statistics.fmean(t), 1)}
                pg.close()
            b.close()
    finally:
        srv.shutdown()
    found["problems"] = bad
    print(json.dumps(found))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "glassprobe-out"))
