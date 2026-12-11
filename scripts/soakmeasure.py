"""What a rig measures beyond CPU: what grew (two heap snapshots, diffed by name), how fast the JS heap climbs, how long
the page's frames take, and how all of that compares with the last accepted run (Lyra's perf checks 2 and 3).

Used by pageprofile.py (the isolated Command Bridge server) and colonysoak.py (TNI on its scratch relay). Every number
here comes from a rig's made-up data; the baseline file holds rig numbers only, never a reading of his page.

- heap_snapshot(cdp, path): one snapshot through CDP to a file; heapsummary.diff reads two of them.
- FRAME_TIMES: an init script that keeps the page's requestAnimationFrame gaps (the last 4096); frame_stats reads p50/p95.
- slope(samples): MB per minute, least squares, from (minute, MB) pairs.
- compare / update_baseline: the drift of each number against the baseline for its rig and scenario, printed with the
  machine's CPU load during the run so a noisy run reads as noisy. Never a failure: drift is a fact to read.
"""
from __future__ import annotations

import json
import os
from typing import Any

BASELINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "perf_baseline.json")

# THE PAGE'S OWN FRAMES, NEVER ONE OF OURS: a loop of this script's would make the browser draw every frame and change
# the CPU the rig is measuring. So the page's requestAnimationFrame is wrapped (installed before any page script) and
# each frame its callbacks run in is noted once by its timestamp; the gap to the previous one is a frame time. A page at
# rest asks for no frames and reads as none.
FRAME_TIMES = """(() => {
  if (window.__soakFrames) return;
  const gaps = window.__soakFrames = []; let last = 0;
  const raf = window.requestAnimationFrame;
  window.requestAnimationFrame = function (cb) {
    return raf.call(window, (t) => {
      if (t !== last) { if (last) { gaps.push(t - last); if (gaps.length > 4096) gaps.shift(); } last = t; }
      return cb(t);
    });
  };
})();"""


def heap_snapshot(cdp: Any, path: str) -> int:
    """Write one heap snapshot of the page behind `cdp` to `path` (after a collection); its size in bytes."""
    cdp.send("HeapProfiler.enable")
    cdp.send("HeapProfiler.collectGarbage")
    with open(path, "w", encoding="utf-8") as f:
        def chunk(p: dict) -> None:
            f.write(p["chunk"])
        cdp.on("HeapProfiler.addHeapSnapshotChunk", chunk)
        try:
            cdp.send("HeapProfiler.takeHeapSnapshot", {"reportProgress": False})
        finally:
            cdp.remove_listener("HeapProfiler.addHeapSnapshotChunk", chunk)
    return os.path.getsize(path)


def percentile(xs: list[float], q: float) -> float | None:
    """The q-th percentile (0-100) by nearest rank. PURE."""
    if not xs:
        return None
    import math
    s = sorted(xs)
    return s[max(0, min(len(s) - 1, math.ceil(q / 100 * len(s)) - 1))]


def frame_stats(gaps: list[float] | None) -> dict[str, Any]:
    """{frames, p50_ms, p95_ms, max_ms} of the page's frame gaps. PURE."""
    g = [float(x) for x in (gaps or []) if isinstance(x, (int, float))]
    r = lambda v: None if v is None else round(v, 1)  # noqa: E731
    return {"frames": len(g), "p50_ms": r(percentile(g, 50)), "p95_ms": r(percentile(g, 95)),
            "max_ms": r(max(g) if g else None)}


READ_GAPS = ("() => { const g = (window.__soakFrames || []).slice(); "
             "if (window.__soakFrames) window.__soakFrames.length = 0; return g; }")


def frame_label(url: str) -> str:
    """A frame named by its URL's path alone, never its query (the token rides there). PURE."""
    bare = url.split("?")[0].split("#")[0]
    if "://" not in bare:
        return bare or "/"                               # about:blank and the like
    rest = bare.split("://", 1)[1]
    return rest[rest.find("/"):] if "/" in rest else "/"


def read_frames(page: Any) -> dict[str, Any]:
    """The frame stats since the last read, from EVERY frame on the page, and the gaps cleared, so each read covers its
    own window. Command Bridge's UI is an iframe (/ui) inside a shell that asks for no frames, so the top window alone
    read 0 (the first run on the real page, 726d09d). The headline numbers are the busiest frame's; `by_frame` has each,
    named by its URL path only."""
    by: dict[str, dict] = {}
    for f in getattr(page, "frames", None) or [page]:
        try:
            gaps = f.evaluate(READ_GAPS)
        except Exception:  # noqa: BLE001 — a frame mid-navigation: none read from it
            gaps = []
        label = frame_label(getattr(f, "url", "") or "")
        while label in by:
            label += "+"
        by[label] = frame_stats(gaps)
    top = max(by.items(), key=lambda kv: kv[1]["frames"], default=("", frame_stats([])))
    return {**top[1], "frame": top[0], "by_frame": by}


def slope(samples: list[tuple[float, float]]) -> float | None:
    """MB per minute by least squares over (minute, MB) pairs; None with fewer than two. PURE."""
    pts = [(float(x), float(y)) for x, y in samples if x is not None and y is not None]
    if len(pts) < 2:
        return None
    n = len(pts)
    mx, my = sum(x for x, _ in pts) / n, sum(y for _, y in pts) / n
    den = sum((x - mx) ** 2 for x, _ in pts)
    return None if den == 0 else round(sum((x - mx) * (y - my) for x, y in pts) / den, 3)


def load_baseline(path: str = BASELINE) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def compare(numbers: dict[str, float | None], rig: str, scenario: str, machine_cpu_pct: float | None,
            baseline: dict) -> dict[str, Any]:
    """Each number next to its baseline and its drift in percent, with the scenario and the machine's CPU during this
    run and the baseline's run. No baseline yet: the numbers alone. Never a verdict. PURE."""
    base = ((baseline.get(rig) or {}).get(scenario)) or {}
    bnum = base.get("numbers") or {}
    rows = {}
    for k, v in numbers.items():
        b = bnum.get(k)
        drift = None if v is None or not isinstance(b, (int, float)) or b == 0 else round(100 * (v - b) / abs(b), 1)
        rows[k] = {"now": v, "baseline": b, "drift_pct": drift}
    return {"rig": rig, "scenario": scenario, "machine_cpu_pct": machine_cpu_pct,
            "baseline_machine_cpu_pct": base.get("machine_cpu_pct"), "baseline_at": base.get("at"), "numbers": rows}


def update_baseline(numbers: dict[str, float | None], rig: str, scenario: str, machine_cpu_pct: float | None,
                    at: str, path: str = BASELINE) -> None:
    """Accept this run's numbers as the baseline for its rig and scenario (only on the rig's explicit flag)."""
    data = load_baseline(path)
    data.setdefault(rig, {})[scenario] = {"numbers": numbers, "machine_cpu_pct": machine_cpu_pct, "at": at}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
