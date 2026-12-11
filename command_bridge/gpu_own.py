"""command_bridge.gpu_own — this server's OWN dedicated GPU memory, from Windows' per-process counter, read in process.

Why: nvidia-smi gives the WHOLE GPU (under Windows' driver mode a process's own memory reads N/A), and the recognizer
recycle measured its base and its growth on that. On one boot (read from its timing log) another
program tripped it: 09:56 to 09:57 the whole GPU rose 1,894 MiB while the server's private memory moved 7 (Windows
charges a process's GPU memory to its commit, so ours moves private with it). The recycle reloaded the recognizer,
freed the ~207 MiB its pool had grown, re-measured the base at 6,228 MiB with the other program inside it, and the
server's own step of +775 at 10:19 never reached the next line. The question was why, and what a real release
takes.

Windows keeps `\\GPU Process Memory(pid_<pid>_luid_..._phys_<n>)\\Dedicated Usage` for each process on each adapter.
vmscan reads it through PowerShell's Get-Counter, over a second a call; this reads it through PDH (pdh.dll) by ctypes,
one query kept open, so a tick costs a collect. The instances of this pid are summed (one per adapter and physical
segment). None off Windows or when PDH can't answer, so a caller falls back to nvidia-smi and says so.
"""
from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import Callable, Generator
from typing import Any

COUNTER = r"\GPU Process Memory(*)\Dedicated Usage"
"""The English counter path (PdhAddEnglishCounterW, so a non-English Windows still finds it); `*` = every instance."""

_MIB = 1024 * 1024


def own_mib(items: list[tuple[str, int]], pid: int) -> int:
    """MiB of the instances that are this pid's, from (instance name, bytes) pairs. `pid_12_` must not take `pid_123_`:
    the name is matched up to its next underscore. No instance of ours means nothing on the GPU: 0."""
    prefix = f"pid_{pid}_"
    return round(sum(v for name, v in items if name.startswith(prefix) and v > 0) / _MIB)


_lock = threading.Lock()
_query: tuple | None = None      # (pdh, query handle, counter handle), opened once
_status = "unopened"
"""unopened -> opening -> ready, or unavailable (no counter set, no pdh.dll: never asked again). Read by `status()`."""


def _open():
    import ctypes
    from ctypes import wintypes
    pdh = ctypes.WinDLL("pdh")
    # PDH_STATUS is an unsigned 32-bit code: read as ctypes' default signed int, PDH_MORE_DATA (0x800007D2) came back
    # negative and never matched (the first read on this machine).
    for fn in ("PdhOpenQueryW", "PdhAddEnglishCounterW", "PdhCollectQueryData", "PdhGetFormattedCounterArrayW",
               "PdhCloseQuery"):
        getattr(pdh, fn).restype = ctypes.c_uint32
    hq, hc = wintypes.HANDLE(), wintypes.HANDLE()
    if pdh.PdhOpenQueryW(None, None, ctypes.byref(hq)) != 0:
        raise OSError("PdhOpenQueryW failed")
    if pdh.PdhAddEnglishCounterW(hq, COUNTER, None, ctypes.byref(hc)) != 0:
        pdh.PdhCloseQuery(hq)
        raise OSError("PdhAddEnglishCounterW failed: no GPU Process Memory counter set")
    return pdh, hq, hc


def _items(pdh, hq, hc) -> list[tuple[str, int]]:
    import ctypes
    from ctypes import wintypes

    class _Value(ctypes.Structure):               # PDH_FMT_COUNTERVALUE with the LONGLONG member of its union
        _fields_ = [("CStatus", wintypes.DWORD), ("largeValue", ctypes.c_longlong)]

    class _Item(ctypes.Structure):                # PDH_FMT_COUNTERVALUE_ITEM_W
        _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _Value)]

    PDH_FMT_LARGE, PDH_MORE_DATA = 0x00000400, 0x800007D2
    if pdh.PdhCollectQueryData(hq) != 0:
        raise OSError("PdhCollectQueryData failed")
    size, count = wintypes.DWORD(0), wintypes.DWORD(0)
    rc = pdh.PdhGetFormattedCounterArrayW(hc, PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), None)
    if rc != PDH_MORE_DATA:
        if count.value == 0:
            return []                             # no process holds GPU memory right now
        raise OSError(f"PdhGetFormattedCounterArrayW sizing failed: {rc:#x}")
    buf = (ctypes.c_byte * size.value)()
    rc = pdh.PdhGetFormattedCounterArrayW(hc, PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), buf)
    if rc != 0:
        raise OSError(f"PdhGetFormattedCounterArrayW failed: {rc:#x}")
    arr = ctypes.cast(buf, ctypes.POINTER(_Item))
    return [(arr[i].szName or "", int(arr[i].FmtValue.largeValue)) for i in range(count.value)
            if arr[i].FmtValue.CStatus in (0, 1)]       # PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA


def status() -> str:
    """Whether `read` can answer: "ready", "opening" (the query is being opened, on its own thread), "unopened",
    "unavailable" (this machine has no such counter), or "off" (not Windows)."""
    return "off" if os.name != "nt" else _status


def warm() -> None:
    """Open the query on a thread of its own, once. The server calls it at boot.

    🔴 NEVER ON A DECODE'S PATH: PDH's first open enumerates every GPU instance
    and took ~4 s on his machine. Opened inside `read`, under its lock, the first decode or clip after a start waited
    on it; now a read while the open is in flight returns no reading at once, and `status()` says why."""
    global _status
    if os.name != "nt":
        return
    with _lock:
        if _status != "unopened":
            return
        _status = "opening"

    def open_now() -> None:
        global _query, _status
        try:
            q = _open()
        except Exception:  # noqa: BLE001 — no counter set, no pdh.dll: this machine can't say, and won't be asked again
            with _lock:
                _status = "unavailable"
            return
        with _lock:
            _query, _status = q, "ready"

    threading.Thread(target=open_now, name="gpu-own-open", daemon=True).start()


def read(pid: int | None = None) -> int | None:
    """This process's dedicated GPU memory in MiB (or `pid`'s), or None when it can't be read now: not Windows, no
    such counter, or the query still opening (`status()`). Never waits on the open; a first call starts it (`warm`)."""
    if os.name != "nt":
        return None
    if _status == "unopened":
        warm()
    with _lock:
        if _status != "ready" or _query is None:
            return None
        try:
            return own_mib(_items(*_query), os.getpid() if pid is None else pid)
        except Exception:  # noqa: BLE001 — a failed collect on an open query: no reading this time, the next asks again
            return None


# ---- which engine's pool grows: a step stamped around each decode and each synthesis --------------------------------
# Lead 3 of the GPU recycle card: on the boot measured, the one real step of our own (+775 MiB at
# 10:19) fell between an 8 s decode and a 7 s clip, and nothing said which engine's pool grew. The recycle reloads only
# the recognizer, so a step that is kokoro's needs another release. Each decode and each synthesis reads our own GPU
# before and after; a move of STEP_MIB or more reaches the sink as one record. Our own GPU is the whole process, so two
# engines running at once are flagged `overlapped` rather than credited to one.

STEP_MIB = 100
"""The smallest move recorded: below it a decode's own working set comes and goes on every run."""

_step_sink: Callable[[dict], None] | None = None
_step_lock = threading.Lock()
_steps_running = 0
_steps_started = 0


def set_step_sink(sink: Callable[[dict], None] | None) -> None:
    """Where step records go (the server stamps `gpu_step`). None, the default: nothing is read and nothing measured,
    so a test, the CLI and `pronounce` pay nothing."""
    global _step_sink
    _step_sink = sink


@contextlib.contextmanager
def step(engine: str, **facts: Any) -> Generator[None]:
    """Read our own GPU around the `with` body; on a move of STEP_MIB or more, send `{engine, before_mib, after_mib,
    delta_mib, s, overlapped, **facts}` to the sink. The body's own exception passes through untouched."""
    global _steps_running, _steps_started
    sink = _step_sink
    before = read() if sink is not None else None
    if sink is None or before is None:
        if sink is not None and status() == "opening":
            # UNREAD, AND SAID: a decode in the seconds the counter is still opening is not measured,
            # and its record says so rather than leaving a silence that reads as "no step".
            try:
                sink({"engine": engine, "unread": "counter_opening", **facts})
            except Exception:  # noqa: BLE001 — never break what it measured
                pass
        yield
        return
    with _step_lock:
        others = _steps_running
        _steps_running += 1
        _steps_started += 1
        started_at = _steps_started
    t0 = time.monotonic()
    try:
        yield
    finally:
        with _step_lock:
            _steps_running -= 1
            overlapped = others > 0 or _steps_started > started_at
        after = read()
        if after is not None and abs(after - before) >= STEP_MIB:
            try:
                sink({"engine": engine, "before_mib": before, "after_mib": after, "delta_mib": after - before,
                      "s": round(time.monotonic() - t0, 2), "overlapped": overlapped, **facts})
            except Exception:  # noqa: BLE001 — the stamp must never break the decode or the clip it measured
                pass
