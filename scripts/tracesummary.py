"""What a Chrome Performance recording shows, by event: names, counts, times and the memory counters, nothing else.

    python scripts/tracesummary.py <Trace-*.json.gz | .json> [--top 25] [--tail 15]

A recording of his real tab carries URLs, his token in them and text from his page inside event arguments, so it is a
CREDENTIAL: this reads it in place and prints only event names (Chrome's own: "FunctionCall", "Paint", ...), how many
and how long on the main thread of each renderer, the UpdateCounters numbers (JS heap, nodes, documents, listeners)
over time, and the names and times of the last events (where a recording that ended in a crash stopped). No argument
of any event is printed except those numeric counters.
"""
import argparse
import collections
import gzip
import json
import os
import re
import sys

SAFE = re.compile(r"^[A-Za-z0-9_:.()\- ]{1,60}$")
COUNTERS = ("jsHeapSizeUsed", "documents", "nodes", "jsEventListeners")
# 🔴 ONLY CHROME'S OWN NAMES PRINT (the reviewer, after a token-shaped name passed heapsummary's character filter): the
# page can name a trace event only through User Timing or the console, so those categories never name anything, and a
# name prints only when it is on these lists or carries V8's own prefix. Anything else is [other].
EVENT_NAMES = set("""
RunTask FunctionCall EvaluateScript CompileScript CompileCode TimerFire TimerInstall TimerRemove EventDispatch
FireAnimationFrame RequestAnimationFrame CancelAnimationFrame Paint PaintImage PrePaint Layout UpdateLayoutTree
RecalculateStyles ParseHTML ParseAuthorStyleSheet ScheduleStyleRecalculation InvalidateLayout UpdateLayerTree Layerize
Commit CompositeLayers RasterTask DecodeImage ResizeImage GPUTask MinorGC MajorGC GCEvent BlinkGC.AtomicPhase
XHRReadyStateChange XHRLoad ResourceSendRequest ResourceReceiveResponse ResourceReceivedData ResourceFinish
WebSocketCreate WebSocketSendHandshakeRequest WebSocketReceiveHandshakeResponse WebSocketDestroy
UpdateCounters TracingStartedInBrowser TracingStartedInPage thread_name process_name HitTest ScrollLayer
BeginFrame BeginMainThreadFrame DrawFrame ActivateLayerTree NeedsBeginFrameChanged RequestMainThreadFrame
PageAnimator::serviceScriptedAnimations LocalFrameView::performLayout WebFrameWidgetImpl::Close
Document::shutdown FrameLoader::Detach LocalFrame::Detach ThreadControllerImpl::RunTask
""".split())
THREAD_NAMES = set("""
CrRendererMain CrGpuMain CrBrowserMain GpuVSyncThread VizCompositorThread Compositor Chrome_ChildIOThread
Chrome_IOThread DedicatedWorker ThreadPoolForegroundWorker ThreadPoolBackgroundWorker ThreadPoolServiceThread
CompositorTileWorker1 CompositorTileWorker2 Media AudioOutputDevice
""".split()) | {"Realtime AudioWorklet thread", "DedicatedWorker thread"}
PAGE_CATEGORIES = ("blink.user_timing", "blink.console", "devtools.timeline.async")


def event_name(e: dict) -> str:
    """The event's name when it is Chrome's own, else [other]."""
    name, cat = e.get("name") or "", e.get("cat") or ""
    if any(c in cat for c in PAGE_CATEGORIES):
        return "[other]"
    if name in EVENT_NAMES or ((name.startswith("V8.") or name.startswith("v8.") or name.startswith("v8::"))
                               and SAFE.match(name)):
        return name
    return "[other]"


def thread_name(name: str) -> str:
    return name if name in THREAD_NAMES else "[other]"


def _events(path: str) -> list:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        doc = json.load(fh)
    return doc["traceEvents"] if isinstance(doc, dict) else doc


FRAME_OF = (("/tni/", "colony"), ("/canvas", "canvas"), ("/ui", "ui"))   # matched inside a URL, never shown


def _frame_labels(ev: list) -> dict:
    """{frame id: colony | canvas | ui | shell | other}, from the frames the trace names with their URLs."""
    out: dict = {}
    for e in ev:
        d = (e.get("args") or {}).get("data") or {}
        for f in (d.get("frames") or []) + ([d] if d.get("frame") and d.get("url") else []):
            fid, url = f.get("frame"), f.get("url") or ""
            if not fid:
                continue
            lab = next((lab for part, lab in FRAME_OF if part in url), None)
            out[fid] = lab or ("shell" if url.startswith("http") else "other")
    return out


def by_thread_and_frame(ev: list) -> dict:
    """Busy ms of top-level tasks per thread name, and animation frames fired per frame label."""
    names = {(e.get("pid"), e.get("tid")): (e.get("args") or {}).get("name", "")
             for e in ev if e.get("ph") == "M" and e.get("name") == "thread_name"}
    labels = _frame_labels(ev)
    busy: dict = collections.Counter()
    raf: dict = collections.Counter()
    for e in ev:
        if e.get("name") == "RunTask" and e.get("ph") == "X" and isinstance(e.get("dur"), (int, float)):
            tn = names.get((e.get("pid"), e.get("tid")), "")
            busy[(thread_name(tn or ""), e.get("pid"))] += e["dur"]
        if e.get("name") == "FireAnimationFrame":
            fid = ((e.get("args") or {}).get("data") or {}).get("frame")
            raf[labels.get(fid, "unknown")] += 1
    return {"busy_ms_by_thread": [{"thread": t, "pid": p, "ms": round(d / 1000, 1)} for (t, p), d in busy.most_common(8)],
            "animation_frames_by_frame": dict(raf.most_common())}


def summarize(path: str, top: int = 25, tail: int = 15) -> dict:
    ev = [e for e in _events(path) if isinstance(e, dict)]
    split = by_thread_and_frame(ev)
    ts = [e["ts"] for e in ev if isinstance(e.get("ts"), (int, float)) and e.get("ts", 0) > 0]
    t0 = min(ts) if ts else 0
    busy: dict = collections.Counter()
    count: dict = collections.Counter()
    counters = []
    for e in ev:
        name = event_name(e)                          # Chrome's own name, or [other]: counted, never named
        count[name] += 1
        if e.get("ph") == "X" and isinstance(e.get("dur"), (int, float)):
            busy[name] += e["dur"]
        if name == "UpdateCounters":
            d = ((e.get("args") or {}).get("data") or {})
            counters.append({"t_s": round((e.get("ts", t0) - t0) / 1e6, 2),
                             **{k: d[k] for k in COUNTERS if isinstance(d.get(k), (int, float))}})
    counters.sort(key=lambda c: c["t_s"])
    last = sorted((e for e in ev if isinstance(e.get("ts"), (int, float)) and e.get("ts", 0) > 0),
                  key=lambda e: e["ts"])[-tail:]
    mb = lambda b: round(b / 2**20, 1)   # noqa: E731
    heap = [c["jsHeapSizeUsed"] for c in counters if "jsHeapSizeUsed" in c]
    return {
        "file_mb": mb(os.path.getsize(path)), "events": len(ev),
        "span_s": round((max(ts) - t0) / 1e6, 2) if ts else 0, **split,
        "top_by_time_ms": [{"name": n, "ms": round(d / 1000, 1), "count": count[n]} for n, d in busy.most_common(top)],
        "counters": {"samples": len(counters), "first": counters[0] if counters else None,
                     "last": counters[-1] if counters else None,
                     "js_heap_mb_min_max": [mb(min(heap)), mb(max(heap))] if heap else None},
        "last_events": [{"t_s": round((e["ts"] - t0) / 1e6, 3), "name": event_name(e), "ph": e.get("ph")} for e in last],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("trace")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--tail", type=int, default=15)
    a = ap.parse_args()
    try:
        import psutil
        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
    except Exception:  # noqa: BLE001
        pass
    print(json.dumps(summarize(a.trace, a.top, a.tail), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
