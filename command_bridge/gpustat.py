"""command_bridge.gpustat — who else is on his GPU, and how much of it is left.

another program's upscale took his GPU to 100% and 7,876 of 8,192 MiB, and one of his speech recognizer's
decodes hung for nine minutes. Nothing in `doctor` or `status` could have said a stranger was on the GPU. This reads
nvidia-smi twice (the GPU's use and memory; its processes, each with its TYPE), and says three things: the GPU is LOW
(free memory under `config.gpu_headroom_mib()`), BUSY (in use at BUSY_PCT or more), and which COMPUTE processes aren't
this server. Only type "C" counts as a stranger: on his Windows desktop every window process (the shell, Terminal,
Chrome, some 20 of them) holds a "C+G" context and always will, so counting those made doctor degraded on an
idle GPU (procyon's first cut); they are a count, `desktop`. A job that drives the GPU through graphics
(a Vulkan upscaler is C+G) still shows, as BUSY and LOW, the two things that hung him. On WDDM a process's own memory
reads N/A, so the free total is the number to trust.

`read` asks nvidia-smi (~0.1 s each call): `doctor` calls it. The server's `status` never waits on it: it shows the
last reading with its age (`cached`), refreshed on a thread of its own at most once a `max_age`.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

GPU_QUERY = ["nvidia-smi", "--query-gpu=utilization.gpu,memory.total,memory.used,memory.free",
             "--format=csv,noheader,nounits"]
# (the full process list with each one's Type: --query-compute-apps has no type column)
APPS_QUERY = ["nvidia-smi", "-q", "-d", "PIDS"]
BUSY_PCT = 90
"""GPU use at or over which it is BUSY: his own decodes reach it only for a fraction of a second, an upscale holds it."""


def _int(v: str) -> int | None:
    v = v.strip()
    try:
        return int(float(v))
    except ValueError:        # "[N/A]", "[Not Supported]"
        return None


def parse_gpu(text: str) -> dict[str, int | None]:
    """The first GPU's {util_pct, total_mib, used_mib, free_mib} from GPU_QUERY's output (this machine has one)."""
    for line in text.splitlines():
        parts = line.split(",")
        if len(parts) >= 4:
            util, total, used, free = (_int(p) for p in parts[:4])
            return {"util_pct": util, "total_mib": total, "used_mib": used, "free_mib": free}
    return {"util_pct": None, "total_mib": None, "used_mib": None, "free_mib": None}


def parse_apps(text: str) -> list[dict[str, Any]]:
    """Each process in APPS_QUERY's report (`nvidia-smi -q -d PIDS`): {pid, type ("C", "G", "C+G"), name (the file
    name; "" when Windows won't say), used_mib or None (always None under WDDM)}."""
    apps: list[dict[str, Any]] = []
    for raw in text.splitlines():
        key, sep, val = raw.partition(":")
        if not sep:
            continue
        key, val = key.strip(), val.strip()
        if key == "Process ID" and _int(val) is not None:
            apps.append({"pid": _int(val), "type": None, "name": "", "used_mib": None})
        elif apps and key == "Type":
            apps[-1]["type"] = val
        elif apps and key == "Name":
            apps[-1]["name"] = os.path.basename(val.replace("\\", "/")) or val
        elif apps and key == "Used GPU Memory":
            apps[-1]["used_mib"] = _int(val.split()[0]) if val and val[0].isdigit() else None
    return apps


def read(run: Callable[..., Any] | None = None) -> dict[str, Any]:
    """One reading: the GPU's memory and its compute processes, with `at` (epoch s); `error` when nvidia-smi can't
    be asked (no NVIDIA driver, a timeout), never an exception."""
    run = run or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        g = run(GPU_QUERY, capture_output=True, text=True, timeout=10, creationflags=flags)
        a = run(APPS_QUERY, capture_output=True, text=True, timeout=10, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"nvidia-smi unavailable: {exc}", "at": time.time(), "apps": []}
    if getattr(g, "returncode", 0) != 0:
        return {"error": f"nvidia-smi said: {(g.stderr or g.stdout or '').strip()[:200]}", "at": time.time(), "apps": []}
    return {**parse_gpu(g.stdout), "apps": parse_apps(a.stdout), "error": None, "at": time.time()}


def report(snap: dict[str, Any] | None, ours: set[int], headroom_mib: int, now: float | None = None) -> dict[str, Any]:
    """What `doctor` and `status` say: free and total MiB and the GPU's use; `low` (free under `headroom_mib`) and
    `busy` (use at BUSY_PCT or more); `others`, every COMPUTE-only process ("C") that isn't one of `ours`; `desktop`,
    how many others hold a graphics context; and the reading's age. None in, an empty report saying so."""
    if not snap:
        return {"read": False, "error": "not read yet", "others": [], "low": False, "busy": False, "desktop": 0}
    now = time.time() if now is None else now
    free, util = snap.get("free_mib"), snap.get("util_pct")
    strangers = [a for a in snap.get("apps", []) if a.get("pid") not in ours]
    return {"read": not snap.get("error"), "error": snap.get("error"),
            "free_mib": free, "total_mib": snap.get("total_mib"), "util_pct": util, "headroom_mib": headroom_mib,
            "low": free is not None and free < headroom_mib,
            "busy": util is not None and util >= BUSY_PCT,
            "others": [a for a in strangers if a.get("type") == "C"],
            "desktop": sum(1 for a in strangers if a.get("type") != "C"),
            "age_s": round(now - float(snap.get("at", now)), 1)}


_cache: dict[str, Any] = {"snap": None, "refreshing": False}
_cache_lock = threading.Lock()


def cached(max_age_s: float, reader: Callable[[], dict[str, Any]] | None = None,
           start: Callable[[Callable[[], None]], None] | None = None) -> dict[str, Any] | None:
    """The last reading, never waited on. Older than `max_age_s` (or none yet): one refresh is started on a thread
    of its own (`start`, a test can run it in place), and this call still returns what it had."""
    reader = reader or read
    start = start or (lambda fn: threading.Thread(target=fn, name="gpustat", daemon=True).start())
    with _cache_lock:
        snap = _cache["snap"]
        stale = snap is None or time.time() - float(snap.get("at", 0)) > max_age_s
        go = stale and not _cache["refreshing"]
        if go:
            _cache["refreshing"] = True

    def refresh() -> None:
        try:
            fresh = reader()
        except Exception as exc:  # noqa: BLE001 — a reading must never break status
            fresh = {"error": str(exc)[:200], "at": time.time(), "apps": []}
        with _cache_lock:
            _cache["snap"], _cache["refreshing"] = fresh, False
    if go:
        start(refresh)
    with _cache_lock:
        return _cache["snap"]


def reset() -> None:
    with _cache_lock:
        _cache["snap"], _cache["refreshing"] = None, False
