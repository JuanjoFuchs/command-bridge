"""The `sunflower ²` tab beside the sunflower, in a real browser on an ISOLATED server, at the same moment.

JJ: "the sunflower but with the new gatherer ... so that I have the two tabs and I can compare."

**What it proves.** On the real page (shell, UI frame, voice socket): picking `sunflower ²` draws the sunflower from
`/fleet/gatherer` and nothing else (its board is the gatherer's, the push's board is untouched and comes back on
`sunflower`); its status line names the gatherer's `seq`; with the gatherer answering 503 the tab says so and keeps
no stale picture; the voice socket stays up. Then the two tabs are opened in two pages of one browser, their boards
read within one tick, and shot: `sunflower-both.png` side by side, plus `sunflower-diff.json`, every difference.

**Real:** a `serve` on port 8799 (scratch COMMAND_BRIDGE_DIR, token `probe`), a COPY of the live fleet registry (the
server may prune a registry it reads; the live one is never touched), the live gatherer on 8792 (only read) and the
live session logs (only read, by fleet.py, as the live server reads them). Never the live server on 8765.

    python scripts/sunflower2.py --registry <fleet registry panes dir> [--python <venv python>] [--shots DIR]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

import browser_low

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT, TOKEN = 8799, "probe"
BASE = f"http://127.0.0.1:{PORT}"
GATHERER = "http://127.0.0.1:8792"

fails: list[str] = []


def check(ok, label: str, detail="") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail != "" else ""), flush=True)
    if not ok:
        fails.append(label)


def painted(ui) -> int:
    return ui.evaluate("""() => { const c = document.getElementById('fleetcanvas');
      const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
      let n = 0; for (let i = 3; i < d.length; i += 4) if (d[i]) n++; return n; }""")


def open_tab(browser, mode):
    ctx = browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme="dark")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
    page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
    ui = next(f for f in page.frames if "/ui" in f.url)
    try:
        ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=60000)
    except Exception:
        print(f"      {mode}: no fleet view; body class {ui.evaluate('() => document.body.className')!r}, errors {errors[:3]}", flush=True)
        raise
    ui.click(f"#repolayout button[data-mode={mode}]")
    return ctx, page, ui, errors


BOARD = """() => { const a = window.__voiceTunnel.fleetActivity(), F = window.__voiceTunnel.fleet;
  return { server_epoch: a.server_epoch, source: a.source || 'lane_activity', gatherer: a.gatherer || null,
           lanes: a.lanes, mode: F.mode,
           drawn: F.nodes.filter(n => n.type === 'file').map(n => n.path).sort() }; }"""


def diff(a: dict, b: dict) -> dict:
    """Per lane: files and commands only in one board, and those in both whose counts differ."""
    out: dict = {}
    for lane in sorted(set(a["lanes"]) | set(b["lanes"])):
        la, lb = a["lanes"].get(lane) or {}, b["lanes"].get(lane) or {}
        fa, fb = la.get("files") or {}, lb.get("files") or {}
        ca, cb = la.get("commands") or {}, lb.get("commands") or {}
        d = {
            "files": [len(fa), len(fb)],
            "files_only_sunflower": sorted(set(fa) - set(fb)),
            "files_only_gatherer": sorted(set(fb) - set(fa)),
            "files_counts_differ": {p: [{k: fa[p].get(k, 0) for k in ("read", "edit", "write")},
                                        {k: fb[p].get(k, 0) for k in ("read", "edit", "write")}]
                                    for p in sorted(set(fa) & set(fb))
                                    if any(fa[p].get(k, 0) != fb[p].get(k, 0) for k in ("read", "edit", "write"))},
            "commands": [len(ca), len(cb)],
            "commands_only_sunflower": sorted(set(ca) - set(cb)),
            "commands_only_gatherer": sorted(set(cb) - set(ca)),
            "commands_n_differ": {k: [ca[k].get("n"), cb[k].get("n")] for k in sorted(set(ca) & set(cb))
                                  if ca[k].get("n") != cb[k].get("n")},
            "subagents": len(lb.get("subagents") or []),
        }
        out[lane] = d
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--shots", default="")
    ap.add_argument("--registry", required=True, help="the fleet registry's panes folder to copy (never written)")
    args = ap.parse_args()
    try:
        urllib.request.urlopen(GATHERER + "/entities", timeout=5).read()
    except Exception as e:  # noqa: BLE001
        print(f"the gatherer isn't on {GATHERER}: {e}")
        return 2

    sdir = tempfile.mkdtemp(prefix="command-bridge-sunflower2-")
    reg = os.path.join(sdir, "registry")
    shutil.copytree(args.registry, reg)
    lanes = sorted({json.load(open(os.path.join(reg, f), encoding="utf-8")).get("lane") or ""
                    for f in os.listdir(reg) if f.endswith(".json")} - {""})
    env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, COMMAND_BRIDGE_TTS="none",
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"),
               COMMAND_BRIDGE_FLEET_REGISTRY=reg, COMMAND_BRIDGE_GATHERER_URL=GATHERER)
    print(f"isolated server on :{PORT}, session dir {sdir}, {len(lanes)} lanes from the registry copy", flush=True)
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
        for name in lanes:
            req = urllib.request.Request(f"{BASE}/lane?token={TOKEN}", data=json.dumps({"action": "add", "name": name}).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10)

        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            # --- the gatherer's tab, alone
            ctx_g, page_g, ui_g, err_g = open_tab(browser, "gatherer")
            ui_g.wait_for_function("() => (window.__voiceTunnel.fleetActivity().gatherer || {}).seq > 0", timeout=20000)
            check(ui_g.get_attribute("#repolayout button[data-mode=gatherer]", "aria-pressed") == "true", "sunflower ²: pressed")
            status = ui_g.inner_text("#gathererstatus")
            check(status.startswith("gatherer · seq "), "sunflower ²: the status names the gatherer's seq", status)
            g = ui_g.evaluate(BOARD)
            check(g["source"] == "gatherer" and all(v.get("source") == "gatherer" for v in g["lanes"].values()),
                  "sunflower ²: every lane it draws came from the gatherer",
                  f"{g['source']}: " + ", ".join(f"{k}={v.get('source')}" for k, v in g["lanes"].items()))
            page_g.wait_for_timeout(2500)
            n = painted(ui_g)
            check(n > 2000 and len(g["drawn"]) > 0, "sunflower ²: the canvas paints its files", f"{n} px, {len(g['drawn'])} file dots")
            pushed = ui_g.evaluate("() => { window.__voiceTunnel.setRepoLayout('sunflower'); return window.__voiceTunnel.fleetActivity(); }")
            check(not pushed.get("source") and not any(v.get("source") for v in (pushed.get("lanes") or {}).values()),
                  "sunflower: back on the push's own board, untouched")
            ui_g.click("#repolayout button[data-mode=gatherer]")
            # --- nobody looking: a hidden page, or the canvas over the repo view, stops the poll
            def polling():
                return ui_g.evaluate("() => window.__voiceTunnel.gathererPolling()")
            check(polling(), "polling while the tab is in view")
            ui_g.evaluate("""() => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
              document.dispatchEvent(new Event('visibilitychange')); }""")
            check(not polling(), "hidden page: the poll stops at once")
            ui_g.evaluate("""() => { delete document.hidden; document.dispatchEvent(new Event('visibilitychange')); }""")
            check(polling(), "visible again: the poll resumes at once")
            ui_g.evaluate("() => document.body.classList.add('canvasopen')")
            check(not polling(), "the canvas over the repo view: the poll stops at once")
            ui_g.evaluate("() => document.body.classList.remove('canvasopen')")
            check(polling(), "the canvas closed: the poll resumes at once")
            # --- the gatherer answering 503: said so, nothing stale drawn
            page_g.route("**/fleet/gatherer*", lambda r: r.fulfill(status=503, content_type="application/json",
                                                                   body=json.dumps({"error": "stub: down", "code": "gatherer_down"})))
            ui_g.wait_for_function("() => document.getElementById('gathererstatus').classList.contains('down')", timeout=10000)
            check("stub: down" in ui_g.inner_text("#gathererstatus"), "down: the tab says why")
            page_g.wait_for_timeout(600)
            check(ui_g.evaluate("() => window.__voiceTunnel.fleet.nodes.filter(n => n.type === 'file').length") == 0,
                  "down: no stale picture is kept")
            check(page_g.evaluate("() => window.cbShell.state.connected"), "down: the voice socket stays up")
            page_g.unroute("**/fleet/gatherer*")
            ui_g.wait_for_function("() => !document.getElementById('gathererstatus').classList.contains('down')", timeout=10000)
            check(True, "recovered by itself when the gatherer answered again")

            # --- both tabs, the same moment
            ctx_s, page_s, ui_s, err_s = open_tab(browser, "sunflower")
            ui_s.wait_for_function("() => Object.keys(window.__voiceTunnel.fleetActivity().lanes || {}).length > 0", timeout=30000)
            page_s.wait_for_timeout(4000)                       # both sims settle; each feed has ticked at least once
            # The push (every 2 s, after fleet.py's pass) and the poll (every 2 s) tick apart: read both until their
            # server times are within one cadence, so the two pictures are of the same moment.
            for _ in range(40):
                t0 = time.time()
                a, b = ui_s.evaluate(BOARD), ui_g.evaluate(BOARD)
                took = time.time() - t0
                if abs((a["server_epoch"] or 0) - (b["server_epoch"] or 0)) < 2.0:
                    break
                page_s.wait_for_timeout(250)
            check(a["mode"] == "sunflower" and b["mode"] == "gatherer", "the two pages show the two tabs")
            check(abs((a["server_epoch"] or 0) - (b["server_epoch"] or 0)) < 2.0,
                  "the two boards are from the same moment", f"server epochs {a['server_epoch']:.1f} / {b['server_epoch']:.1f}, read in {took:.2f}s")
            if args.shots:
                os.makedirs(args.shots, exist_ok=True)
                sa, sb = os.path.join(args.shots, "sunflower-1.png"), os.path.join(args.shots, "sunflower-2.png")
                page_s.screenshot(path=sa)
                page_g.screenshot(path=sb)
                from PIL import Image, ImageDraw
                ia, ib = Image.open(sa), Image.open(sb)
                both = Image.new("RGB", (ia.width + ib.width + 8, max(ia.height, ib.height) + 28), (40, 46, 56))
                both.paste(ia, (0, 28))
                both.paste(ib, (ia.width + 8, 28))
                d = ImageDraw.Draw(both)
                d.text((10, 8), "sunflower (fleet.py's log reading, the lane_activity push)", fill=(230, 234, 241))
                d.text((ia.width + 18, 8), f"sunflower 2 (the gatherer's /entities, seq {(b['gatherer'] or {}).get('seq')})", fill=(230, 234, 241))
                both.save(os.path.join(args.shots, "sunflower-both.png"))
                with open(os.path.join(args.shots, "sunflower-diff.json"), "w", encoding="utf-8") as fh:
                    json.dump({"at": t0, "gatherer": b["gatherer"], "lanes": diff(a, b),
                               "drawn_only_sunflower": sorted(set(a["drawn"]) - set(b["drawn"])),
                               "drawn_only_gatherer": sorted(set(b["drawn"]) - set(a["drawn"])),
                               "boards": {"sunflower": a, "gatherer": b}}, fh, indent=1)
                print(f"      shots + diff in {args.shots}", flush=True)
            dd = diff(a, b)
            for lane, d in dd.items():
                print(f"      {lane:10} files {d['files'][0]:>4} / {d['files'][1]:<4} commands {d['commands'][0]:>3} / {d['commands'][1]:<3}"
                      f" only-1 {len(d['files_only_sunflower']):>3} only-2 {len(d['files_only_gatherer']):>3}"
                      f" counts-differ {len(d['files_counts_differ']):>3} cmd-n-differ {len(d['commands_n_differ']):>3}"
                      f" subagents {d['subagents']}", flush=True)
            check(page_s.evaluate("() => window.cbShell.state.connected") and page_g.evaluate("() => window.cbShell.state.connected"),
                  "voice sockets up on both pages")
            ctx_s.close()
            ctx_g.close()

            # --- a phone: the status line on the toggle's row, off the repo boxes
            ctx_p = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark", has_touch=True, is_mobile=True)
            page_p = ctx_p.new_page()
            page_p.on("pageerror", lambda e: err_g.append(str(e)))
            page_p.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
            page_p.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
            ui_p = next(f for f in page_p.frames if "/ui" in f.url)
            ui_p.wait_for_function("() => document.body.classList.contains('fleet')", timeout=30000)
            ui_p.tap("#repolayout button[data-mode=gatherer]")
            ui_p.wait_for_function("() => (window.__voiceTunnel.fleetActivity().gatherer || {}).seq > 0", timeout=20000)
            page_p.wait_for_timeout(3000)
            geo = ui_p.evaluate("""() => { const s = document.getElementById('gathererstatus').getBoundingClientRect();
              const t = document.getElementById('repolayout').getBoundingClientRect();
              const F = window.__voiceTunnel.fleet, c = F.canvas.getBoundingClientRect();
              let boxBottom = 0;   // the lowest file dot on screen: the repo boxes end around it
              for (const n of F.nodes) if (n.type === 'file') boxBottom = Math.max(boxBottom, c.top + F.view.cy + (n.y + (n.dotR || 4)) * F.view.k);
              boxBottom += 6;   // a box's frame sits a little below its lowest dot
              return { s: [s.left, s.top, s.right, s.bottom], t: [t.left, t.top], boxBottom, vh: innerHeight }; }""")
            s, t = geo["s"], geo["t"]
            check(s[3] <= t[1] + 1 and s[1] >= geo["boxBottom"] and s[0] >= 0 and s[2] <= 390,
                  "phone: the status sits above the toggle and below every repo dot", geo)
            if args.shots:
                page_p.screenshot(path=os.path.join(args.shots, "sunflower-2-phone.png"))
            ctx_p.close()
            check(not err_g and not err_s, "no page errors", (err_g + err_s)[:4])
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()
    print("\n" + (f"{len(fails)} FAILED: {fails}" if fails else "ALL PASS"), flush=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
