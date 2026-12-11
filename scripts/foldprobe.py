"""The agents' tree column folds and unfolds, in a real browser on the mock (never the live server).

JJ: "I would like um to be able to collapse the agent card's sidebar." vela:
"Leave the collapsed view plain with just the chevron for now." This serves command_bridge/web statically (no server,
no model), opens `?mock=fleet` on the tree tab and checks, on a desktop:

  open      the strip is the tree's (--wv-left 226), every card shows, the handle overlaps no card;
  folded    a click on the handle: the strip is the 36 px rail with every agent as a dot (JJ), the handle on
            none of them, the glass left inset is the rail's,
            the handle says it is collapsed, and the choice is in localStorage;
  reload    a reload keeps it folded;
  unfolded  a second click brings the tree back as it was;
  bubble    folded, an agent's speaking bubble does not sit on the handle;
and on a phone, that there is no handle at all (the dot row has no column to fold).

    python scripts/foldprobe.py <out-dir>        # one JSON line of findings; exits 1 on any problem
"""
from __future__ import annotations

import functools
import http.server
import json
import pathlib
import sys
import threading

import browser_low

WEB = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"

READ = """() => {
  const b = document.body, btn = document.getElementById('treefold');
  const cards = [...document.querySelectorAll('#orbs .laneorb')];
  const shown = cards.filter((c) => getComputedStyle(c).display !== 'none' && c.getBoundingClientRect().width > 0);
  const h = btn.getBoundingClientRect(), hv = getComputedStyle(btn).display !== 'none' && h.width > 0;
  const hits = (r) => !(r.right <= h.left || r.left >= h.right || r.bottom <= h.top || r.top >= h.bottom);
  let stored = null; try { stored = localStorage.getItem('command-bridge.tree.folded'); } catch (_) {}
  return { strip: Math.round(parseFloat(b.style.getPropertyValue('--wv-left')) || 0),
           glassLeft: window.__voiceTunnel.glassNow().left, folded: b.classList.contains('wvfold'),
           cards: cards.length, shown: shown.length, handle: hv, expanded: btn.getAttribute('aria-expanded'),
           handleBox: [Math.round(h.left), Math.round(h.top), Math.round(h.width)],
           onCard: hv ? shown.filter((c) => hits(c.getBoundingClientRect())).map((c) => c.dataset.lane) : [],
           stored };
}"""


def main(out: str) -> int:
    from playwright.sync_api import sync_playwright

    pathlib.Path(out).mkdir(parents=True, exist_ok=True)

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 — the base class's own parameter name
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(WEB)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/index.html?mock=fleet"
    found: dict = {"shots": [], "states": {}}
    bad: list[str] = []

    def expect(cond: bool, msg: str) -> None:
        if not cond:
            bad.append(msg)

    try:
        with sync_playwright() as p:
            b = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            ctx = b.new_context(viewport={"width": 1849, "height": 1103}, color_scheme="dark")
            pg = ctx.new_page()

            def ready() -> None:
                pg.wait_for_function("() => document.body.classList.contains('fleet') && "
                                     "document.querySelectorAll('#orbs .laneorb').length > 0", timeout=30000)
                pg.evaluate("() => { const t = [...document.querySelectorAll('#repolayout button')]"
                            ".find((x) => /tree/i.test(x.textContent)); if (t) t.click(); }")
                pg.wait_for_timeout(2000)

            def snap(name: str) -> dict:
                s = pg.evaluate(READ)
                found["states"][name] = s
                shot = f"{out}/fold-{name}.png"
                pg.screenshot(path=shot)
                found["shots"].append(shot)
                return s

            pg.goto(url)
            pg.evaluate("() => { try { localStorage.removeItem('command-bridge.tree.folded'); } catch (_) {} }")
            pg.reload()
            ready()
            s = snap("open")
            expect(s["strip"] == 226 and s["glassLeft"] == 226, f"open: strip {s['strip']}, glass {s['glassLeft']}")
            expect(s["cards"] > 0 and s["shown"] == s["cards"], f"open: {s['shown']} of {s['cards']} cards show")
            expect(s["handle"] and s["expanded"] == "true", f"open: handle {s['handle']}, expanded {s['expanded']}")
            expect(not s["onCard"], f"open: the handle sits on {s['onCard']}")

            pg.click("#treefold")
            pg.wait_for_timeout(800)
            s = snap("folded")
            expect(s["folded"] and s["strip"] == 36 and s["glassLeft"] == 36,
                   f"folded: class {s['folded']}, strip {s['strip']}, glass {s['glassLeft']}")
            # JJ: folded, every agent is a dot down the rail
            expect(s["shown"] == s["cards"], f"folded: {s['shown']} of {s['cards']} dots show")
            expect(not s["onCard"], f"folded: the handle sits on {s['onCard']}")
            expect(s["handle"] and s["expanded"] == "false", f"folded: handle {s['handle']}, expanded {s['expanded']}")
            expect(s["stored"] == "1", f"folded: stored {s['stored']}")

            # the bubble shows only while the transcript is folded
            pg.evaluate("() => { const c = document.getElementById('collapse');"
                        " if (c && c.getAttribute('aria-expanded') !== 'false') c.click(); }")
            pg.wait_for_timeout(500)
            pg.evaluate("() => window.__voiceTunnel.addRow('magnus','The column is folded, and the views take the "
                        "width it gave back.', 'claude', 9002, 'magnus')")
            pg.wait_for_timeout(500)
            bub = pg.evaluate("() => { const r = document.getElementById('saidbubble').getBoundingClientRect(),"
                              " h = document.getElementById('treefold').getBoundingClientRect();"
                              " return { w: Math.round(r.width), over: r.width > 0 && !(r.right <= h.left ||"
                              " r.left >= h.right || r.bottom <= h.top || r.top >= h.bottom),"
                              " left: Math.round(r.left), handleRight: Math.round(h.right) }; }")
            found["bubble"] = bub
            shot = f"{out}/fold-folded-bubble.png"
            pg.screenshot(path=shot)
            found["shots"].append(shot)
            expect(bub["w"] > 0, f"folded: no speaking bubble to measure {bub}")
            expect(not bub["over"], f"folded: the speaking bubble sits on the handle {bub}")
            pg.evaluate("() => { const c = document.getElementById('collapse');"
                        " if (c && c.getAttribute('aria-expanded') === 'false') c.click(); }")

            pg.reload()
            ready()
            s = snap("reloaded")
            expect(s["folded"] and s["strip"] == 36 and s["shown"] == s["cards"],
                   f"reload: folded {s['folded']}, strip {s['strip']}, {s['shown']} dots show")

            pg.click("#treefold")
            pg.wait_for_timeout(800)
            s = snap("unfolded")
            expect(not s["folded"] and s["strip"] == 226 and s["shown"] == s["cards"],
                   f"unfolded: folded {s['folded']}, strip {s['strip']}, {s['shown']} of {s['cards']} cards")
            expect(s["stored"] == "0", f"unfolded: stored {s['stored']}")

            # WITH AN AGENT CANVAS OPEN (mizar: the canvas iframe took every click on the handle). The handle
            # must be the topmost element at its own centre, and a real click must fold and unfold it.
            pg.evaluate("() => document.body.classList.add('canvasopen')")
            pg.wait_for_timeout(500)
            top = """() => { const b = document.getElementById('treefold'), r = b.getBoundingClientRect();
              const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
              return el === b || b.contains(el); }"""
            for name in ("canvas-open", "canvas-open-folded"):
                on_top = pg.evaluate(top)
                found["states"][name + "-on-top"] = on_top
                expect(on_top, f"{name}: the handle is under something at its own centre")
                try:
                    pg.click("#treefold", timeout=3000)
                except Exception as exc:  # noqa: BLE001 — a covered handle times out; that is the finding
                    bad.append(f"{name}: a real click on the handle failed: {str(exc)[:160]}")
                pg.wait_for_timeout(800)
                snap(name)
            s = found["states"]["canvas-open"]
            expect(s["folded"] and s["strip"] == 36, f"canvas open: the click did not fold ({s['strip']})")
            s = found["states"]["canvas-open-folded"]
            expect(not s["folded"] and s["strip"] == 226, f"canvas open: the click did not unfold ({s['strip']})")
            pg.evaluate("() => document.body.classList.remove('canvasopen')")
            ctx.close()

            ctx = b.new_context(viewport={"width": 411, "height": 860}, color_scheme="dark")
            pg = ctx.new_page()
            pg.goto(url)
            ready()
            s = snap("phone")
            expect(not s["handle"], "phone: a handle shows, with no column to fold")
            ctx.close()
            b.close()
    finally:
        srv.shutdown()
    found["problems"] = bad
    print(json.dumps(found))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "foldprobe-out"))
