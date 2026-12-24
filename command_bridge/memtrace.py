"""WHERE THE SERVER'S MEMORY GROWS, on asking (`command-bridge memory`, `POST /debug/memory`).

The live server's private memory keeps growing after its models load, and nothing logged says what holds it. `proc_memory` says how much; this says where, by the line that allocated it: Python's own tracemalloc, started
only when asked (it costs every allocation a little while it runs), a mark, and an hour later a diff of the top
growers since the mark. Off until `start`, and `stop` frees its bookkeeping. Memory a native library holds (onnxruntime,
CUDA) is not Python's and never shows here: a growth `proc_memory` sees and this does not is native.

Numbers and source locations only: no object's contents leave this module.
"""
from __future__ import annotations

import contextlib
import threading
import time
import tracemalloc
from typing import Any

FRAMES = 8
"""Stack depth kept per allocation: enough to see the caller that keeps it, not only the list that grew."""
TOP = 15

_mark: dict[str, Any] = {}
_cancel = threading.Event()
"""Set when his orb comes on: a mark or a diff under way stops at its next step, and tracing is ended."""


class _Stopped(Exception):
    pass


def _go_on() -> None:
    if _cancel.is_set():
        raise _Stopped


STOPPED = {"error": "his orb came on: tracing stopped so it never holds his voice", "code": "capturing",
           "remedy": "command-bridge memory start once the orb is off"}


def start(frames: int = FRAMES) -> dict[str, Any]:
    """Begin tracing (a no-op when it already runs). A mark is taken at once, so `diff` works without one."""
    _cancel.clear()
    if not tracemalloc.is_tracing():
        tracemalloc.start(frames)
    got = mark()
    return got if "error" in got else {**got, "started": True}


def mark() -> dict[str, Any]:
    """The point a later `diff` measures from. Refused while not tracing."""
    if not tracemalloc.is_tracing():
        return {"error": "not tracing", "code": "not_tracing", "remedy": "command-bridge memory start"}
    try:
        with _low_priority():
            snap = _snap()
    except _Stopped:
        return _why_stopped()
    if _cancel.is_set():
        return dict(STOPPED)
    _mark.update(snapshot=snap, at=time.time())
    return {"marked_at": _mark["at"], **_totals()}


def diff(top: int = TOP) -> dict[str, Any]:
    """The top `top` growers since the mark, by the line that allocated them, with the caller chain."""
    if not tracemalloc.is_tracing() or "snapshot" not in _mark:
        return {"error": "not tracing", "code": "not_tracing", "remedy": "command-bridge memory start"}
    try:
        with _low_priority():
            return _diff(top)
    except _Stopped:
        return _why_stopped()


def _diff(top: int) -> dict[str, Any]:
    then_snap, at = _mark.get("snapshot"), _mark.get("at")
    now = _raw(_snap())
    _go_on()
    if then_snap is None or at is None:
        raise _Stopped
    then = _raw(then_snap)
    # Ranked by the line, not the whole chain: grouping every block by its 8-frame chain took 24.6 s at 100 k blocks,
    # and the chains are read after, only for the blocks the top lines allocated.
    a, b = _group(now, _newest), _group(then, _newest)
    rows = [(line, size - b.get(line, (0, 0))[0], count - b.get(line, (0, 0))[1], size)
            for line, (size, count) in a.items() if line[0] not in _OWN_FILES]
    gone = sum(size for line, (size, _) in b.items() if line not in a and line[0] not in _OWN_FILES)
    grew = sorted((r for r in rows if r[1] > 0), key=lambda r: r[1], reverse=True)[:top]
    lines = {r[0] for r in grew}
    chains = _best_chains(_group(now, lambda f: f if f and f[0] in lines else None),
                          _group(then, lambda f: f if f and f[0] in lines else None))
    return {"since_s": round(time.time() - at, 1), **_totals(),
            "grew_kb": round((sum(r[1] for r in rows) - gone) / 1024, 1),
            "top": [{"where": _where(tracemalloc.Frame(line)),
                     "callers": [_where(tracemalloc.Frame(f)) for f in chains.get(line, ())[1:FRAMES]],
                     "kb": round(d / 1024, 1), "blocks": n, "now_kb": round(size / 1024, 1)}
                    for line, d, n, size in grew]}


def _newest(frames: tuple):
    return frames[0] if frames else None


def _group(raw, key) -> dict:
    """`{key: (bytes, blocks)}` over every block, `key(frames)` None to leave a block out. Tracing is on while this
    runs, so every object made per block is itself traced, about 7 us each: a dict sum over 100 k blocks took a second.
    Here the blocks are only looked up (keys and sizes that already exist) and numpy adds them up: 50 ms."""
    import numpy as np
    idx: dict = {}
    for start in range(0, len(raw), 8192):     # (in steps, so his orb coming on stops it within one)
        _go_on()
        for t in raw[start:start + 8192]:
            k = key(t[2])
            if k is not None and k not in idx:
                idx[k] = len(idx)
    if not idx:
        return {}
    _go_on()
    ix = np.fromiter((idx.get(key(t[2]), -1) for t in raw), dtype=np.int64, count=len(raw))
    _go_on()
    sz = np.fromiter((t[1] for t in raw), dtype=np.int64, count=len(raw))
    keep = ix >= 0
    sizes = np.bincount(ix[keep], weights=sz[keep], minlength=len(idx))
    counts = np.bincount(ix[keep], minlength=len(idx))
    return {k: (int(sizes[i]), int(counts[i])) for k, i in idx.items()}


def _best_chains(now: dict, then: dict) -> dict:
    """For each line, the caller chain (most recent frame first) that grew the most there."""
    best: dict = {}
    for frames, (size, _) in now.items():
        d = size - then.get(frames, (0, 0))[0]
        if d > 0 and d > best.get(frames[0], (0, ()))[0]:
            best[frames[0]] = (d, frames)
    return {line: frames for line, (_, frames) in best.items()}


def _raw(snap: tracemalloc.Snapshot):
    """Each block as the standard library keeps it, (domain, size, frames most recent first, total frames): the same
    tuples `compare_to` groups. Built through the public Trace objects only where that store is missing."""
    raw = getattr(snap.traces, "_traces", None)
    if raw is not None:
        return raw
    return [(t.domain, t.size, tuple((f.filename, f.lineno) for f in reversed(t.traceback)), len(t.traceback))
            for t in snap.traces]


def abort() -> dict[str, Any]:
    """His orb came on: a mark or diff under way stops at its next step, and tracing ends (the server calls this off
    its loop). A diff begun with the orb off would otherwise run on beside his voice."""
    _cancel.set()
    return {**stop(), "why": "capturing"}


def stop() -> dict[str, Any]:
    """End tracing and drop the mark; its own memory goes with it."""
    _mark.clear()
    if tracemalloc.is_tracing():
        tracemalloc.stop()
    return {"stopped": True}


def _snap() -> tracemalloc.Snapshot:
    # Raw: filter_traces matches every filter against every trace in Python (fnmatch), 3.3 s for 20 k traces, minutes
    # of a core over an hour of his server, beside his voice. Its own lines are dropped in `diff` instead (`_OWN_FILES`).
    # (tracing can end between a caller's is_tracing check and this: his orb coming on, from the server's own thread)
    try:
        return tracemalloc.take_snapshot()
    except RuntimeError:
        raise _Stopped from None


def _why_stopped() -> dict[str, Any]:
    """A mark or diff that tracing ended under: his orb coming on, or a stop."""
    if _cancel.is_set():
        return dict(STOPPED)
    return {"error": "not tracing", "code": "not_tracing", "remedy": "command-bridge memory start"}


@contextlib.contextmanager
def _low_priority():
    """The work inside at below-normal thread priority, on Windows: a snapshot and its diff walk every traced block,
    and his voice must never wait behind them. A no-op where the
    call is missing; the thread's own priority comes back after."""
    k = h = was = None
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.windll.kernel32                       # type: ignore[attr-defined]
        # A HANDLE is pointer-sized: with ctypes' default int the pseudo-handle is cut to 32 bits, every call fails
        # (GetThreadPriority answers THREAD_PRIORITY_ERROR_RETURN) and the priority never drops.
        k.GetCurrentThread.restype = wintypes.HANDLE
        k.GetThreadPriority.argtypes = [wintypes.HANDLE]
        k.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        h = k.GetCurrentThread()
        was = k.GetThreadPriority(h)
        k.SetThreadPriority(h, -1)                       # THREAD_PRIORITY_BELOW_NORMAL
    except Exception:  # noqa: BLE001 — not Windows, or no ctypes: run as is
        k = None
    try:
        yield
    finally:
        if k is not None:
            k.SetThreadPriority(h, was)


_OWN_FILES = (tracemalloc.__file__, __file__)
"""A line in these is measuring itself, never a leak: `diff` leaves it out of the ranking and the total."""


def _totals() -> dict[str, Any]:
    now, peak = tracemalloc.get_traced_memory()
    return {"traced_kb": round(now / 1024, 1), "peak_kb": round(peak / 1024, 1),
            "overhead_kb": round(tracemalloc.get_tracemalloc_memory() / 1024, 1)}


def _where(frame: tracemalloc.Frame) -> str:
    """`package/module.py:line`, the path cut to what follows the last site-packages or command_bridge."""
    path = frame.filename.replace("\\", "/")
    for cut in ("/site-packages/", "/command_bridge/"):
        if cut in path:
            path = ("" if cut == "/site-packages/" else "command_bridge/") + path.split(cut)[-1]
            break
    return f"{path}:{frame.lineno}"
