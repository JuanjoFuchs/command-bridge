"""Does TNI's colony page keep growing over time? A soak on simulated time, on made-up data, counting live canvases.

    python scripts/colonysoak.py --tni-web <tni checkout>/web [--minutes 10] [--fixture eleven-in-one-repo]
        [--label-every 5] [--step-ms 1000] [--cpu-gate 85] [--headed]

For the colony's label cache (TNI colony.ts `_texCache`: one canvas per distinct label text, never evicted), and
anything else that grows with the day. TNI's page is opened by itself, from tnitab's SCRATCH TNI (the `Relay` over a
built `web/` and a generated world): no Command Bridge server, no live TNI, none of his data, nothing on 8765. The
scratch `/world` moves every station to a new made-up file name every `--label-every` simulated seconds, as agents
moving from file to file do; a constant world could never grow a cache keyed by label text.

Time: Playwright's clock is installed before the page loads and driven in `--step-ms` steps, each followed by a short
real wait for the page's `/world` fetch, so ten simulated minutes take a few real ones. It compresses JS work only: the
GPU, real rendering and GC run in real time.

Counted without any hook in the page (TNI main has none): an init script registers every canvas that gets a 2D context
in a FinalizationRegistry. Each simulated minute CDP forces a collection, and `live` is made minus collected. The JS heap
and the renderer's private memory are sampled beside it. The slope of `live` after the warm-up is the answer.

ON THE REAL GPU ONLY: Chrome's new headless mode with the GPU asked for (--headed: a window placed off screen, only in
his away slot), and the run refuses before the colony loads unless the page's WebGL names a real adapter, never
SwiftShader or any software GL (a WebGL colony on software rendering pins the machine); Chromium below normal; refuses to start while total CPU is at or over --cpu-gate; a hard stop kills everything it started; every
process it starts dies with it (pageprofile's job object). Prints one JSON report; exits 2 on a refusal, 1 on an error.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tnitab  # noqa: E402  (the scratch TNI: Relay, tni_source)

WORDS = ("amber river quiet lantern copper meadow signal harbor velvet orbit cedar pixel tundra marble echo saffron "
         "glacier ember willow cobalt prairie lattice summit ripple canyon falcon juniper nebula onyx tidal").split()

CANVAS_COUNTER = """(() => {
  if (window.__soakCanvases) return;
  let made = 0, gone = 0;
  const reg = new FinalizationRegistry(() => { gone++; });
  const seen = new WeakSet();
  for (const C of [window.HTMLCanvasElement, window.OffscreenCanvas]) {
    if (!C || !C.prototype.getContext) continue;
    const get = C.prototype.getContext;
    C.prototype.getContext = function (type, ...rest) {
      const ctx = get.call(this, type, ...rest);
      if (ctx && type === "2d" && !seen.has(this)) { seen.add(this); made++; reg.register(this, 0); }
      return ctx;
    };
  }
  window.__soakCanvases = () => ({ made, gone, live: made - gone });
})();"""


# 🔴 NEVER A WebGL COLONY ON SOFTWARE GL: it pins the machine. The soak runs headless in Chrome's new mode with the GPU
# asked for, and refuses to go on unless the page's own WebGL names a real adapter; the fallback is a headed window
# placed off screen (--headed), which the lead allows only while he is away.
GPU_ARGS = ["--use-angle=d3d11", "--enable-gpu", "--ignore-gpu-blocklist"]
OFFSCREEN_ARGS = ["--window-position=-32000,-32000"]
RENDERER_JS = """() => {
  const gl = document.createElement("canvas").getContext("webgl");
  if (!gl) return null;
  const ext = gl.getExtension("WEBGL_debug_renderer_info");
  return ext ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)) : String(gl.getParameter(gl.RENDERER));
}"""
SOFTWARE_GL = ("swiftshader", "software", "llvmpipe", "microsoft basic render", "mesa offscreen")


def real_gpu(renderer: str | None) -> bool:
    """Whether the page's WebGL renderer string names a real adapter; no WebGL at all, or software GL, is not."""
    r = (renderer or "").lower()
    return bool(r) and not any(s in r for s in SOFTWARE_GL)


def launch_options(headed: bool) -> dict:
    """Playwright's launch options: new-mode headless with the GPU asked for, or a headed window placed off screen."""
    return {"headless": not headed, "channel": "chromium", "args": GPU_ARGS + (OFFSCREEN_ARGS if headed else [])}


def moving_world(doc: dict, sim_s: float, every_s: float) -> dict:
    """The fixture's world at simulated second `sim_s`: every station on a made-up file that changes every `every_s`
    seconds (each station its own), the world's clock moved on by `sim_s`. Made-up names only."""
    w = copy.deepcopy(doc)
    step = int(sim_s // every_s)
    w["t"] = (doc.get("t") or 0) + int(sim_s)
    i = 0
    for floor in w.get("floors") or []:
        for st in floor.get("stations") or []:
            name = f"{WORDS[(step + i) % len(WORDS)]}-{step + i}.ts"
            st["label"] = name
            if "touching" in st:
                st["touching"] = name
            i += 1
    return w


def gpu_private_mb(browser_pids: list[int], ps=None) -> float | None:
    """Private memory of the browser's GPU process, MB: a GPU-accelerated canvas keeps its pixels there, not in the
    renderer. None when it can't be found."""
    if ps is None:
        import psutil as ps
    total, seen = 0, False
    for bp in browser_pids:
        try:
            kids = ps.Process(bp).children(recursive=True)
        except ps.Error:
            continue
        for k in kids:
            try:
                if "--type=gpu-process" in " ".join(k.cmdline()):
                    total += getattr(k.memory_info(), "private", 0) or k.memory_info().rss
                    seen = True
            except ps.Error:
                pass
    return round(total / 2**20, 1) if seen else None


def slope(points: list[tuple[float, float]]) -> float | None:
    """Least-squares slope of y over x; None for fewer than two points."""
    if len(points) < 2:
        return None
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    den = sum((x - mx) ** 2 for x, _ in points)
    return None if den == 0 else sum((x - mx) * (y - my) for x, y in points) / den


HOLDS_JS = "() => { try { return window.__tni && window.__tni.holds ? window.__tni.holds() : null; } catch (e) { return null; } }"


def holds_fields(raw: object) -> dict:
    """TNI's holds() (web/src/tex-cache.ts Holds: {liveCanvases, labelCache: {size, cap}, labelsInUse}) as flat numbers;
    a field it doesn't report is None. PURE."""
    r = raw if isinstance(raw, dict) else {}
    lc = r.get("labelCache") if isinstance(r.get("labelCache"), dict) else {}
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
    return {"tni_live_canvases": num(r.get("liveCanvases")), "label_size": num(lc.get("size")),
            "label_cap": num(lc.get("cap")), "labels_in_use": num(r.get("labelsInUse"))}


def holds_breaks(samples: list[dict]) -> list[dict]:
    """The samples where the label cache breaks its own promise (regulus, for 661d62a): its size never above
    max(cap, labels in use), and the labels in use never above its size. PURE."""
    out = []
    for s in samples:
        size, cap, used = s.get("label_size"), s.get("label_cap"), s.get("labels_in_use")
        if size is None or cap is None or used is None:
            continue
        why = []
        if size > max(cap, used):
            why.append("size over max(cap, in use)")
        if used > size:
            why.append("in use over size")
        if why:
            out.append({"sim_min": s.get("sim_min"), "size": size, "cap": cap, "in_use": used, "why": why})
    return out


class SoakRelay(tnitab.Relay):
    """tnitab's scratch TNI, whose /world moves with the soak's simulated time (`sim_s`, set by the run)."""

    def __init__(self, source: dict, every_s: float) -> None:
        if "live" in source:
            raise SystemExit("refused: the soak runs on the scratch TNI only, never a live one")
        super().__init__(source)
        self.sim_s = 0.0
        self.every_s = every_s

    def scratch(self, path: str):
        if path.split("?")[0] == "/world":
            doc = moving_world(self.source["world"], self.sim_s, self.every_s)
            return 200, "application/json", "no-store", json.dumps(doc).encode(), {"X-TNI-Now": str(doc["t"])}
        return super().scratch(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tni-web", required=True, help="a TNI checkout's built web/ (read only)")
    ap.add_argument("--fixture", default="eleven-in-one-repo")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--label-every", type=float, default=5, help="simulated seconds between a station's file changes")
    ap.add_argument("--step-ms", type=int, default=1000)
    ap.add_argument("--real-wait-ms", type=int, default=60, help="real wait after each step, for the /world fetch")
    ap.add_argument("--warmup-min", type=float, default=2)
    ap.add_argument("--cpu-gate", type=float, default=85)
    ap.add_argument("--headed", action="store_true", help="a headed window placed off screen (only in his away slot), "
                    "when new-mode headless can't reach the real GPU")
    a = ap.parse_args()

    import psutil
    if a.cpu_gate and psutil.cpu_percent(interval=3) >= a.cpu_gate:
        print(json.dumps({"error": f"refused: total CPU at or over the {a.cpu_gate:g} pct gate"}))
        return 2
    source = tnitab.tni_source(a.tni_web, a.fixture, None)
    import pageprofile
    bound = pageprofile.bind_children_to_me()
    import browser_low
    from playwright.sync_api import sync_playwright

    relay = SoakRelay(source, a.label_every)
    relay.start()
    report: dict = {"tni_web": os.path.basename(os.path.dirname(os.path.abspath(a.tni_web))), "minutes": a.minutes,
                    "label_every_s": a.label_every, "headed": a.headed, "children_die_with_run": bound,
                    "samples": []}
    stop = threading.Event()
    hard_s = a.minutes * 60 + 600

    def hard_stop() -> None:
        if not stop.wait(hard_s):
            print(json.dumps({"error": "hard stop: killed the run"}), flush=True)
            os._exit(3)
    threading.Thread(target=hard_stop, daemon=True).start()
    try:
        with sync_playwright() as p:
            b = browser_low.launch(p, **launch_options(a.headed))
            ctx = b.new_context(viewport={"width": 1440, "height": 900})
            ctx.add_init_script(CANVAS_COUNTER)
            page = ctx.new_page()
            # THE GPU FIRST, on a blank page, before the colony can draw a frame on software GL
            page.goto("about:blank")
            renderer = page.evaluate(RENDERER_JS)
            report["gpu"] = "real" if real_gpu(renderer) else "software or none"
            if not real_gpu(renderer):
                b.close()
                report["error"] = ("refused: WebGL here is not a real GPU (software GL or none); "
                                   + ("" if a.headed else "try --headed, in his away slot only"))
                print(json.dumps(report, indent=1))
                return 2
            page.clock.install()
            page.goto(f"http://127.0.0.1:{relay.port}/", wait_until="load")
            cdp = ctx.new_cdp_session(page)
            cdp.send("HeapProfiler.enable")
            cdp.send("Performance.enable")              # getMetrics answers nothing until the domain is on
            steps_per_min = max(1, round(60_000 / a.step_ms))
            total = int(a.minutes * steps_per_min)
            t_real = time.monotonic()
            for i in range(total + 1):
                if i % steps_per_min == 0:
                    for _ in range(2):
                        cdp.send("HeapProfiler.collectGarbage")
                    page.wait_for_timeout(150)               # the registry's callbacks run as tasks after a collection
                    c = page.evaluate("() => window.__soakCanvases ? window.__soakCanvases() : null") or {}
                    m = {x["name"]: x["value"] for x in cdp.send("Performance.getMetrics")["metrics"]}
                    floors = page.evaluate("""() => { const s = window.__tni && window.__tni.snapshot && window.__tni.snapshot();
                      return s ? s.order.length : 0; }""")
                    held = holds_fields(page.evaluate(HOLDS_JS))   # TNI's own counts, when its build has holds()
                    report["samples"].append({"sim_min": round(i / steps_per_min, 2), **c, "floors": floors, **held,
                                              "js_heap_mb": round(m.get("JSHeapUsedSize", 0) / 2**20, 1),
                                              "renderer_mb": pageprofile.renderer_private_mb(
                                                  [r["pid"] for r in browser_low.priorities() if r["type"] == "browser"]),
                                              "gpu_process_mb": gpu_private_mb(
                                                  [r["pid"] for r in browser_low.priorities() if r["type"] == "browser"]),
                                              "real_s": round(time.monotonic() - t_real, 1)})
                if i == total:
                    break
                relay.sim_s = (i + 1) * a.step_ms / 1000
                page.clock.run_for(a.step_ms)
                page.wait_for_timeout(a.real_wait_ms)
            b.close()
    except Exception as exc:  # noqa: BLE001 — the report says what broke
        report["error"] = str(exc)[:300]
    finally:
        stop.set()
        relay.stop()
    after = [(s["sim_min"], s["live"]) for s in report["samples"] if "live" in s and s["sim_min"] >= a.warmup_min]
    heap = [(s["sim_min"], s["js_heap_mb"]) for s in report["samples"] if s["sim_min"] >= a.warmup_min]
    s_live, s_heap = slope(after), slope(heap)
    report["live_canvases_per_sim_min"] = None if s_live is None else round(s_live, 2)
    report["js_heap_mb_per_sim_min"] = None if s_heap is None else round(s_heap, 3)
    gpu = [(s["sim_min"], s["gpu_process_mb"]) for s in report["samples"]
           if s["sim_min"] >= a.warmup_min and s.get("gpu_process_mb") is not None]
    s_gpu = slope(gpu)
    report["gpu_process_mb_per_sim_min"] = None if s_gpu is None else round(s_gpu, 2)
    report["label_changes"] = int(a.minutes * 60 // a.label_every)
    report["holds_breaks"] = holds_breaks(report["samples"])
    print(json.dumps(report, indent=1))
    return 1 if report.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
