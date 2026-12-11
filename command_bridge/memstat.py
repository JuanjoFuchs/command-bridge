"""command_bridge.memstat — this server's own memory, for the timing log (vela).

JJ: "And if I have a sixty four gig RAM, why are we paging so much? And why did restarting Command
Bridge release memory? Do we have a memory leak?" The review of the voiceprint window found nothing had recorded
the server's memory, so the question had no data either way. One psutil read of this process: resident (rss), private
bytes (Windows: what it holds that no one else shares, the number that pages), and the peak working set. psutil is in
the venv; without it, or on any failure, None, never an error: a stamp must not stop the server.
"""
from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

MB = 1024 * 1024


def _process() -> Any:
    import psutil
    return psutil.Process()


def sample(proc: Any = None) -> dict[str, float | None] | None:
    """{"rss_mb", "private_mb", "peak_mb"} of `proc` (default: this process), one decimal; a field the platform
    doesn't report is None. None when it can't be read."""
    try:
        info = (proc or _process()).memory_info()
    except Exception:  # noqa: BLE001 — no psutil, access denied, anything: can't tell
        return None

    def mb(name: str) -> float | None:
        v = getattr(info, name, None)
        return round(v / MB, 1) if isinstance(v, (int, float)) else None

    return {"rss_mb": mb("rss"), "private_mb": mb("private"), "peak_mb": mb("peak_wset")}


def rss_mb() -> float | None:
    """This process's resident memory in MB, or None."""
    s = sample()
    return s["rss_mb"] if s else None


# -- WHICH ENGINE OWNS THE STEP (procyon's memory review; magnus OK) ---------------------------------------
# The runs showed no growth per turn but one big step at his first speech, about 4.2 GB, and nothing said
# which engine it belonged to: the recognizer, the voiceprint extractor, the turn and voice checks and the voice all
# load lazily, several on the same first turn. So each load is measured where it happens: this process's memory just
# before and just after, how long it took, and whether another load ran at the same time (two loads in parallel share
# one before/after, so neither delta is its own; `overlapped` says so instead of misnaming the owner).
#
# AND THE GPU'S MEMORY (vela: "the 4 GB step at first speech moved with GPU memory (1 to 6-7 GB) and naming that
# owner is the whole point"). A GPU reading is an nvidia-smi call (~0.1 s). The one before a load is paid on the load's
# path; the one after is taken on a thread of its own, and the record goes to the sink from there, so a turn waiting
# on a load never waits on the reading too. The RAM after-read stays exact, at the load's very end.
#
# The server sets the sink (`set_load_sink`) to stamp `engine_loaded` in the timing log. With no sink (a CLI command, a
# test) a load is not measured at all. A failed read or a sink that raises never reaches the load it measures.

_load_sink: Callable[[dict[str, Any]], None] | None = None
_load_gpu: Callable[[], int | None] | None = None
_load_lock = threading.Lock()
_loads_running = 0
_loads_started = 0


def set_load_sink(sink: Callable[[dict[str, Any]], None] | None, gpu: Callable[[], int | None] | None = None) -> None:
    """Where each engine load's record goes (the server: an `engine_loaded` stamp), and how to read the GPU's used
    MiB (the server: nvidia-smi; None: no GPU fields). A None sink stops measuring."""
    global _load_sink, _load_gpu
    _load_sink, _load_gpu = sink, gpu


_gpu_seen: tuple[float, int] | None = None    # (monotonic s, MiB): the last GPU reading anyone took


def note_gpu(mib: int | None) -> None:
    """A GPU reading taken elsewhere (the server's 10-minute proc_memory row), kept as the last one seen."""
    global _gpu_seen
    if mib is not None:
        _gpu_seen = (time.monotonic(), mib)


def _gpu_read(gpu: Callable[[], int | None] | None) -> int | None:
    if gpu is None:
        return None
    try:
        v = gpu()
    except Exception:  # noqa: BLE001 — no nvidia-smi, a timeout, anything: can't tell
        return None
    note_gpu(v)
    return v


def _off_path(fn: Callable[[], None]) -> None:
    """Run `fn` on a thread of its own: the GPU after-read and the record's delivery, off the load's path."""
    threading.Thread(target=fn, name="engine-load-stamp", daemon=True).start()


@contextlib.contextmanager
def loading(engine: str, phase: str = "load") -> Iterator[dict[str, Any]]:
    """Measure one engine load (or, `phase="first_use"`, its first inference: `first_use`) around the `with` body.
    Yields a dict the caller may add facts to (the provider it landed on). The record: `engine`, `phase`, `ok` (the
    body returned rather than raised), `load_s`, `rss_mb_before/after`, `private_mb_before/after`,
    `gpu_used_mib_before/after` with `gpu_before_age_s`, `overlapped`, and those facts. It reaches the sink a moment
    after the body ends, from the thread that reads the GPU (`_off_path`). The body's own exception passes through
    untouched.

    The GPU before a LOAD is read here, on the load's path (~0.1 s against seconds of load; vela). Before a FIRST
    USE it is the last reading seen, its age in `gpu_before_age_s`: a first use is his first turn, which never waits
    on nvidia-smi (vela)."""
    global _loads_running, _loads_started
    sink, gpu = _load_sink, _load_gpu
    facts: dict[str, Any] = {}
    if sink is None:
        yield facts
        return
    with _load_lock:
        others = _loads_running
        _loads_running += 1
        _loads_started += 1
        started_at = _loads_started
    if phase == "load":
        gpu_before, gpu_age = _gpu_read(gpu), (0.0 if gpu is not None else None)
    else:
        seen = _gpu_seen if gpu is not None else None
        gpu_before, gpu_age = (seen[1], round(time.monotonic() - seen[0], 1)) if seen else (None, None)
    before, t0, ok = sample(), time.monotonic(), False
    try:
        yield facts
        ok = True
    finally:
        load_s, after = round(time.monotonic() - t0, 3), sample()
        with _load_lock:
            _loads_running -= 1
            overlapped = others > 0 or _loads_started > started_at
        record = {"engine": engine, "phase": phase, "ok": ok, "load_s": load_s,
                  "rss_mb_before": (before or {}).get("rss_mb"), "rss_mb_after": (after or {}).get("rss_mb"),
                  "private_mb_before": (before or {}).get("private_mb"),
                  "private_mb_after": (after or {}).get("private_mb"),
                  "gpu_used_mib_before": gpu_before, "gpu_before_age_s": gpu_age, "overlapped": overlapped, **facts}

        def deliver() -> None:
            record["gpu_used_mib_after"] = _gpu_read(gpu)
            try:
                sink(record)
            except Exception:  # noqa: BLE001 — the stamp must never break the load it measured
                pass
        try:
            _off_path(deliver)
        except Exception:  # noqa: BLE001 — no thread to be had: the record is lost, never the load
            pass


@contextlib.contextmanager
def first_use(owner: Any, engine: str) -> Iterator[dict[str, Any]]:
    """Measure `owner`'s FIRST inference, once (the pre-read, vela: the 4 GB step came at his first speech,
    not at the load, since a server that never heard him took only the 1 GB warm step; so likely the first run's
    CUDA or onnxruntime arena). The same record as a load, `phase="first_use"`. Marked on the owner as it starts, so two
    threads' first calls measure one; with no sink set, nothing is marked, and a later first call with one is measured."""
    if _load_sink is None or getattr(owner, "_memstat_first_used", False):
        yield {}
        return
    try:
        owner._memstat_first_used = True
    except Exception:  # noqa: BLE001 — an owner that takes no attribute: not measured, never broken
        yield {}
        return
    with loading(engine, phase="first_use") as facts:
        yield facts
