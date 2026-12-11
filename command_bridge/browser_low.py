"""command_bridge.browser_low — every Chromium a CB script, test or `shot` launches stays below normal, its GPU process too.

JJ felt the CPU (a headless browser at about 2.7 cores). Starting a run below normal (`start
/belownormal`) is inherited by every process it starts but one: Chrome raises its own GPU process to above normal about
half a second after it appears (measured). vela: "the CB twin of TNI browser-low ... every CB
script and test helper that launches Chromium goes through one launch helper that lowers the whole browser tree to
BelowNormal for its life". This is TNI's scripts/browser_low.py, ported: `launch(pw, **kw)` is `pw.chromium.launch(**kw)`
followed by a watch of up to GPU_WAIT_S that lowers this run's browser processes until Chrome's raise of its GPU process
has been caught, and then a keeper thread that looks again every KEEP_S for the browser's life (a late raise under load,
a restarted GPU process).

Only this process's own descendants are touched: another run's browser, his own Chrome, nothing else. No command_bridge
import, so a script run by the system python reaches it by path (scripts/browser_low.py).
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any

import psutil

BROWSERS = ("chrome", "headless_shell", "chromium", "msedge")
LOW = psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10
GPU_WAIT_S = 2.0     # how long a launch watches for Chrome to raise its GPU process, so it is lowered after that
KEEP_S = 1.0         # then, for the browser's life, how often it looks again


def is_raised(nice: Any) -> bool:
    """A priority above normal: what Chrome sets its GPU process to, ~0.5 s after launch."""
    if os.name == "nt":
        return nice in (psutil.ABOVE_NORMAL_PRIORITY_CLASS, psutil.HIGH_PRIORITY_CLASS, psutil.REALTIME_PRIORITY_CLASS)
    return nice < 0


def is_browser(proc: Any) -> bool:
    try:
        return proc.name().lower().removesuffix(".exe").startswith(BROWSERS)
    except psutil.Error:
        return False


def is_gpu(proc: Any) -> bool:
    try:
        return "--type=gpu-process" in " ".join(proc.cmdline())
    except psutil.Error:
        return False


def lower_browser(root: int | None = None, ps: Any = psutil) -> list[int]:
    """Set every browser process under `root` (this process by default) to below normal; the pids lowered."""
    out = []
    for c in ps.Process(root if root is not None else os.getpid()).children(recursive=True):
        if not is_browser(c):
            continue
        try:
            c.nice(LOW)
            out.append(c.pid)
        except psutil.Error:   # (gone already, or not ours to set)
            pass
    return out


def watch_gpu(ps: Any = psutil, wait_s: float = GPU_WAIT_S, sleep: Any = time.sleep) -> bool:
    """Right after a launch: lower every browser process under this run that isn't low, each tick, until Chrome's raised
    GPU process has been caught and lowered (it then stays low) or `wait_s` passes. Whether the raise was caught."""
    me, end = ps.Process(os.getpid()), time.monotonic() + wait_s
    while True:
        caught = False
        for c in me.children(recursive=True):
            if not is_browser(c):
                continue
            try:
                n = c.nice()
                caught = caught or (is_gpu(c) and is_raised(n))
                if n != LOW:
                    c.nice(LOW)
            except psutil.Error:
                pass
        if caught or time.monotonic() >= end:
            lower_browser(ps=ps)
            return caught
        sleep(0.05)


def keep_low(ps: Any = psutil, every: float = KEEP_S, sleep: Any = time.sleep) -> int:
    """For the browser's life: every `every` seconds, each browser process under this run not below normal is set there.
    Ends when no browser process is left under this run (the browser closed), never by asking Playwright, whose sync
    objects aren't for another thread. The number of processes it lowered."""
    me, n = ps.Process(os.getpid()), 0
    while True:
        sleep(every)
        kids = [c for c in me.children(recursive=True) if is_browser(c)]
        if not kids:
            return n
        for c in kids:
            try:
                if c.nice() != LOW:
                    c.nice(LOW)
                    n += 1
            except psutil.Error:
                pass


def _in_background(fn: Any) -> None:
    threading.Thread(target=fn, name="browser-low", daemon=True).start()   # (daemon: never holds the run's exit)


def launch(pw: Any, *, ps: Any = psutil, wait_s: float = GPU_WAIT_S, sleep: Any = time.sleep,
           background: Any = _in_background, **kw: Any) -> Any:
    """`pw.chromium.launch(**kw)` (Playwright's sync API), its processes kept below normal: watched through Chrome's raise
    of its GPU process, then kept low in the background for the browser's life."""
    b = pw.chromium.launch(**kw)
    watch_gpu(ps=ps, wait_s=wait_s, sleep=sleep)
    background(lambda: keep_low(ps=ps))
    return b


async def launch_async(pw: Any, *, ps: Any = psutil, wait_s: float = GPU_WAIT_S, sleep: Any = time.sleep,
                       background: Any = _in_background, **kw: Any) -> Any:
    """`await pw.chromium.launch(**kw)` (Playwright's async API), the same watch run off the event loop."""
    b = await pw.chromium.launch(**kw)
    await asyncio.to_thread(watch_gpu, ps, wait_s, sleep)
    background(lambda: keep_low(ps=ps))
    return b


def priorities(ps: Any = psutil) -> list[dict]:
    """Every browser process under this run: pid, its --type (browser for the main one) and its priority now."""
    out = []
    for c in ps.Process(os.getpid()).children(recursive=True):
        if not is_browser(c):
            continue
        try:
            kind = next((a.split("=", 1)[1] for a in c.cmdline() if a.startswith("--type=")), "browser")
            out.append({"pid": c.pid, "type": kind, "nice": int(c.nice())})
        except psutil.Error:
            pass
    return out
