"""What draws, layer by layer, while the canvas is open on a frame: for a flicker he sees, before any theory of it.

On the phone app, with the canvas open on a live frame over the colony tab, he still saw the frames flicker after the
sunflower stopped drawing under the canvas. A flicker is something redrawing that should not, and the page has several
layers that each draw on their own: the repo view (`diag.viewDraws`, `diag.fleetFrames`), the colony frame (TNI), the
canvas page and, inside it, a live frame's own sandboxed page. This counts, per second and per layer, the animation
frames each document runs, the DOM changes it makes and the times it is (re)loaded, so the layer that flickers names
itself.

A `serve` of its own on `--port` (8810 to 8819 only, refused when busy), a scratch COMMAND_BRIDGE_DIR and token `probe`,
every COMMAND_BRIDGE_* of the shell dropped (colonyswitch.scratch_env), the scratch TNI behind `/tni/` (tnitab's relay
over a built TNI `web/`). The frame folder given is COPIED into the lane's canvas; nothing of his live session is read
or written. A headless page at `--width`x`--height` (the phone by default) keeps `--layout` picked, opens the canvas on
that frame the way an agent's `canvas open` does, and counts for `--seconds`.

Run: python scripts/layerrate.py --frame <lane canvas>/<frame folder or file> --tni-web <TNI checkout>/web
       [--layout colony|tree|gatherer] [--seconds 10] [--port 8811] [--width 390 --height 844] [--shots DIR]
Prints one JSON line: per layer, per second, {raf, mutations, loads}, and the totals.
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser_low  # noqa: E402
import colonyswitch  # noqa: E402
import tnitab  # noqa: E402

LANE = "magnus"
# every document counts its own animation frames and DOM changes; sandboxed and cross-document frames included, since
# an init script runs in every frame of the context
COUNTERS = """(() => {
  const w = window; if (w.__lr) return; w.__lr = { raf: 0, mut: 0, where: {} };
  const raf = w.requestAnimationFrame.bind(w);
  w.requestAnimationFrame = (cb) => raf((t) => { w.__lr.raf++; cb(t); });
  // (what changed: the nearest element with an id, and the attribute or "children")
  const tag = (m) => { let e = m.target.nodeType === 1 ? m.target : m.target.parentElement;
    while (e && !e.id && e.parentElement) e = e.parentElement;
    return (e ? '#' + (e.id || e.tagName) : '?') + ' ' + (m.attributeName || m.type); };
  const watch = () => { try { new MutationObserver((ms) => { w.__lr.mut += ms.length;
      for (const m of ms) { const k = tag(m); w.__lr.where[k] = (w.__lr.where[k] || 0) + 1; } })
    .observe(document, { subtree: true, childList: true, attributes: true, characterData: true }); } catch (_) {} };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch); else watch();
})();"""


def layer_of(url: str) -> str:
    """Which layer a frame's document is, by its address."""
    for part, name in (("/live/", "live frame"), ("/tni/", "colony"), ("/canvas", "canvas"), ("/ui", "ui")):
        if part in url:
            return name
    return "shell" if url.startswith("http") else url[:60]


def step_of(prev: dict, cur: dict, loaded: list[str]) -> dict:
    """One second: each layer's counts minus the second before's (a layer new this second counts from 0), its number of
    documents as it is now, and the layers whose documents (re)loaded in it."""
    step: dict = {}
    for k, r in cur.items():
        p0 = prev.get(k, {})
        step[k] = {m: r[m] - p0.get(m, 0) for m in r if m != "docs"}
        if "docs" in r:
            step[k]["docs"] = r["docs"]
    step["loads"] = [layer_of(u) for u in loaded]
    return step


def totals_of(per_s: list[dict]) -> dict:
    """The run's totals per layer and count (documents left out: they are a count of now, not of the second), and every
    load in order."""
    totals: dict = {}
    for step in per_s:
        for k, r in step.items():
            if k == "loads":
                totals.setdefault("loads", []).extend(r)
                continue
            t = totals.setdefault(k, {})
            for m, v in r.items():
                if m != "docs":
                    t[m] = t.get(m, 0) + v
    return totals


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--frame", required=True, help="a frame folder or file to copy into the scratch lane's canvas")
    ap.add_argument("--tni-web", required=True)
    ap.add_argument("--layout", default="colony", choices=["colony", "tree", "gatherer"])
    ap.add_argument("--seconds", type=int, default=10)
    ap.add_argument("--port", type=int, default=8811)
    ap.add_argument("--width", type=int, default=390)
    ap.add_argument("--height", type=int, default=844)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--shots", default=None)
    ap.add_argument("--churn-s", type=float, default=0,
                    help="every N s, write another frame and the lane's _status.md, as a lead working in that lane does")
    a = ap.parse_args()
    why = colonyswitch.refusal(a.port, None)
    if why:
        print(json.dumps({"error": why}))
        return 2
    relay = tnitab.Relay(tnitab.tni_source(a.tni_web, "eleven-in-one-repo", None))
    relay.start()
    sdir = tempfile.mkdtemp(prefix="command-bridge-layerrate-")
    lane_dir = os.path.join(sdir, "main.canvas", LANE)
    os.makedirs(lane_dir)
    src = os.path.abspath(a.frame)
    name = os.path.basename(src.rstrip("/\\"))
    (shutil.copytree if os.path.isdir(src) else shutil.copy2)(src, os.path.join(lane_dir, name))
    env = colonyswitch.scratch_env(dict(os.environ), sdir, relay.port)
    log = open(os.path.join(sdir, "serve.log"), "wb")
    server = subprocess.Popen([a.python, "-m", "command_bridge", "serve", "--port", str(a.port), "--token", tnitab.TOKEN],
                              cwd=tnitab.ROOT, stdout=log, stderr=subprocess.STDOUT, env=env,
                              creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    base = f"http://127.0.0.1:{a.port}"
    out: dict = {"frame": name, "layout": a.layout, "viewport": [a.width, a.height], "session_dir": sdir}
    try:
        colonyswitch.wait_up(base, server, a.port)
        urllib.request.urlopen(urllib.request.Request(f"{base}/lane?token={tnitab.TOKEN}",
                                                      data=json.dumps({"action": "add", "name": LANE}).encode(),
                                                      headers={"Content-Type": "application/json"}), timeout=10)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            ctx = browser.new_context(viewport={"width": a.width, "height": a.height}, color_scheme="dark")
            ctx.add_init_script(f"try {{ localStorage.setItem({json.dumps(colonyswitch.LAYOUT_KEY)}, {json.dumps(a.layout)}); }} catch (_) {{}}")
            ctx.add_init_script(COUNTERS)
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            loads: list[tuple[float, str]] = []
            page.on("framenavigated", lambda f: loads.append((time.monotonic(), f.url)))
            page.goto(f"{base}/?token={tnitab.TOKEN}", wait_until="load")
            page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
            ui = next(f for f in page.frames if "/ui" in f.url)
            ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=30000)
            page.wait_for_timeout(4000)   # the colony's boot and the lane's frames
            # (an agent's `canvas open` acts only on the lane he is on: be on it first, as his tap on its card does)
            ui.evaluate("""(l) => { const b = document.querySelector(`button[data-lane="${l}"]`); if (b) b.click();
                window.dispatchEvent(new CustomEvent('cb-canvas-show', { detail: { lane: l, action: 'open' } })); }""", LANE)
            page.wait_for_timeout(3000)
            out["canvas_open"] = ui.evaluate("() => document.body.classList.contains('canvasopen')")

            def snap():
                rows = {}
                for f in page.frames:
                    try:
                        c = f.evaluate("() => window.__lr || null")
                    except Exception:  # noqa: BLE001 — a frame gone mid-read
                        c = None
                    if c is None:
                        continue
                    k = layer_of(f.url)
                    r = rows.setdefault(k, {"raf": 0, "mutations": 0, "docs": 0})
                    r["raf"] += c["raf"]
                    r["mutations"] += c["mut"]
                    r["docs"] += 1
                d = ui.evaluate("() => ({ draws: Object.assign({}, window.__voiceTunnel.viewDraws || {}), "
                                "frames: window.__voiceTunnel.fleetFrames || 0 })")
                rows["repo view"] = {"draws": sum(d["draws"].values()), "fleet_frames": d["frames"]}
                return rows

            per_s = []
            prev = snap()
            n_loads = len(loads)
            next_churn = time.monotonic() + a.churn_s if a.churn_s else None
            churned = 0
            for s in range(a.seconds):
                page.wait_for_timeout(1000)
                if next_churn and time.monotonic() >= next_churn:
                    churned += 1
                    with open(os.path.join(lane_dir, "_status.md"), "w", encoding="utf-8") as fh:
                        fh.write(f"Now: step {churned}\nWaiting on: nothing\n")
                    with open(os.path.join(lane_dir, f"note-{churned % 3}.md"), "w", encoding="utf-8") as fh:
                        fh.write(f"# Note {churned}\n\nA line that changed at step {churned}.\n")
                    next_churn += a.churn_s
                cur = snap()
                per_s.append(step_of(prev, cur, [u for _, u in loads[n_loads:]]))
                n_loads = len(loads)
                prev = cur
                if a.shots and s < 3:
                    os.makedirs(a.shots, exist_ok=True)
                    page.screenshot(path=os.path.join(a.shots, f"layerrate-{a.layout}-{s + 1:02d}s.png"))
            out["per_second"] = per_s
            out["totals"] = totals_of(per_s)
            # what each layer's DOM changes were, most first (over the whole run, from the page's load)
            out["changed"] = {}
            for f in page.frames:
                try:
                    where = f.evaluate("() => window.__lr ? window.__lr.where : null")
                except Exception:  # noqa: BLE001
                    where = None
                if where:
                    out["changed"][layer_of(f.url)] = sorted(where.items(), key=lambda kv: -kv[1])[:8]
            out["page_errors"] = errors[:5]
            browser.close()
    finally:
        left = colonyswitch.stop_tree(server.pid)
        relay.stop()
        log.close()
        out["outlived_stop"] = left
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
