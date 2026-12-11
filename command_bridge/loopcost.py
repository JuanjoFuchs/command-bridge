"""command_bridge.loopcost — what the server spends its CPU on at rest, by the function that spent it (status `loop_cost`).

Read from outside, the idle server used a median 11.6 pct of one core, 8.4 of it in threads a C runtime starts (the
executor pool or a native pool, indistinguishable from outside) and 3 on the main loop. The server's ~18 background
loops hand their work to the default executor through `loop.run_in_executor` (and `asyncio.to_thread`, which goes
through it). So one wrap, installed on the server's own loop at startup, charges each executor call's thread CPU
(`time.thread_time` inside the call: that call alone, on the thread that ran it) and wall time to the function's
name. A `functools.partial` is named by its function; a `to_thread` call (a partial of `Context.run`) by the function
it runs. Names are code names only, never arguments.

What the wrap can't see is reported, not dropped: `uncharged_cpu_s` is the process's CPU since install minus every
charged call minus the main thread's own CPU, so onnxruntime's pool, CUDA's threads and any thread started directly
show as a remainder. The main thread's CPU is read with `time.thread_time` when the snapshot is taken on that thread.

The server also starts threads of its own that never pass through the executor (the engine warms, the GPU reader, the
companion's readers...), and those would all land in the remainder. So the snapshot also carries each Python thread's
CPU since install, grouped by its name (`threads`): a pool's numbered threads under the pool's name, and an unnamed
thread under the function it runs, with the native ids in the group (`native_ids`), so a read from outside the process
(scripts/threadcpu.py) can tell every other thread is a native library's. A Python thread that ENDS since install
adds its CPU, on its own thread as it ends, to `ended_threads` (grouped the same way), so a one-off thread per job is
not mistaken for a native pool. What is left after every live and ended Python thread, `outside_python_threads_cpu_s`,
is the native libraries' own threads (onnxruntime's pool, CUDA's, OpenBLAS's) and nothing else. Each
thread's CPU is read from the OS by its native id (GetThreadTimes on Windows, the thread's CPU clock elsewhere), about
1 ms for 60 threads, and the table is read again at most every THREADS_EVERY_S, because the status pump builds a
snapshot every second. A process-wide read (psutil's `threads()`) was measured at 185 ms of CPU per read: never that.

On Windows a thread's CPU clock moves in ticks of 15.6 ms, so one short call is charged 0 or a tick: a name's CPU is
right over many calls, not per call, and its `calls` and `wall_s` say how many and how long.

A charged call that does several things can name its PARTS (`with loopcost.part("alert.stall_screen"): ...`): each
part's thread CPU and wall time go to its own row under `parts`, kept apart from `top` because the call that holds it
is charged already, so nothing is counted twice. A part's row also counts the herdr processes started inside it
(`herdr`, from fleet._herdr_run through `note_herdr`), on that thread only.

The wrap's own cost is two clock reads and a dict update under a lock per call (measured in tests/test_loopcost.py).
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import re
import sys
import threading
import time
from collections.abc import Callable, Generator
from typing import Any

TOP = 15
THREADS_EVERY_S = 15.0   # the per-thread table is read again at most this often (each read about 1 ms for 60 threads)
_LOCK = threading.Lock()
STATE: dict[str, Any] = {"installed": False, "since": None, "process0": 0.0, "main0": 0.0, "main_ident": None,
                         "cost": {}, "parts": {}, "thread0": {}, "ended": {}, "threads_at": None, "threads": None}
_PART = threading.local()   # the part this thread is in now, for note_herdr
_EXIT_HOOKED = False        # threading.Thread's bootstrap is wrapped once per process, whatever the loops


def _thread_cpu_windows() -> Callable[[threading.Thread], float | None]:
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenThread.restype = w.HANDLE
    k.OpenThread.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.GetThreadTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
    k.GetThreadTimes.restype = w.BOOL
    k.CloseHandle.argtypes = [w.HANDLE]
    query_limited = 0x0800   # THREAD_QUERY_LIMITED_INFORMATION: read its times, nothing more

    def cpu(t: threading.Thread) -> float | None:
        if not t.native_id:
            return None
        h = k.OpenThread(query_limited, False, t.native_id)
        if not h:
            return None
        try:
            times = [w.FILETIME() for _ in range(4)]
            if not k.GetThreadTimes(h, *[ctypes.byref(x) for x in times]):
                return None
            kernel, user = times[2], times[3]
            return ((kernel.dwHighDateTime << 32 | kernel.dwLowDateTime)
                    + (user.dwHighDateTime << 32 | user.dwLowDateTime)) / 1e7
        finally:
            k.CloseHandle(h)
    return cpu


def _thread_cpu_posix(t: threading.Thread) -> float | None:
    try:
        return time.clock_gettime(time.pthread_getcpuclockid(t.ident))   # type: ignore[attr-defined,arg-type]
    except (AttributeError, OSError, TypeError, ValueError):
        return None


thread_cpu: Callable[[threading.Thread], float | None] = (_thread_cpu_windows() if sys.platform == "win32"
                                                          else _thread_cpu_posix)
"""A live thread's CPU seconds since it started, read from the OS; None when it can't be read (it ended)."""


def group_of(name: str) -> str:
    """The name a thread's CPU is grouped under. PURE. An unnamed thread ("Thread-12 (pump_out)") by the function it
    runs; a pool's numbered thread ("asyncio_3", "ThreadPoolExecutor-0_1") by its pool; any other name as it is."""
    m = re.fullmatch(r"Thread-\d+ \((.+)\)", name)
    if m:
        return m.group(1)
    m = re.fullmatch(r"(.+)_\d+", name)
    return m.group(1) if m else name


def name_of(fn: Any) -> str:
    """The name an executor call is charged to: its function's module-qualified name, a partial's function, and for
    `to_thread` (a partial of Context.run) the function it runs. The package prefix is dropped. PURE."""
    seen = 0
    while isinstance(fn, functools.partial) and seen < 5:
        inner = fn.func
        # asyncio.to_thread hands over partial(ctx.run, func, ...): a bound Context.run, so the function is its first arg
        if fn.args and (inner is contextvars.Context.run or (getattr(inner, "__name__", "") == "run"
                                                             and isinstance(getattr(inner, "__self__", None),
                                                                            contextvars.Context))):
            fn = fn.args[0]
        else:
            fn = inner
        seen += 1
    mod = getattr(fn, "__module__", None) or "?"
    qn = getattr(fn, "__qualname__", None) or getattr(fn, "__name__", None) or type(fn).__name__
    full = f"{mod}.{qn}"
    return full[len("command_bridge."):] if full.startswith("command_bridge.") else full


def charged(fn: Callable[..., Any]) -> Callable[..., Any]:
    """`fn`, timed: its thread CPU and wall time added to its name's row, whatever it returns or raises."""
    name = name_of(fn)

    def run(*args: Any, **kwargs: Any) -> Any:
        c0, w0 = time.thread_time(), time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            dc, dw = time.thread_time() - c0, time.perf_counter() - w0
            with _LOCK:
                row = STATE["cost"].get(name)
                if row is None:
                    row = STATE["cost"][name] = [0, 0.0, 0.0]
                row[0] += 1
                row[1] += dc
                row[2] += dw
    return run


@contextlib.contextmanager
def part(name: str) -> Generator[None, None, None]:
    """Charge what runs inside to `name`'s row under `parts`: thread CPU, wall, and the herdr processes it starts.
    Counted from install, as the calls are. A part inside a part charges its time to both, its herdr processes to the
    inner one."""
    outer = getattr(_PART, "name", None)
    _PART.name = name
    c0, w0 = time.thread_time(), time.perf_counter()
    try:
        yield
    finally:
        dc, dw = time.thread_time() - c0, time.perf_counter() - w0
        _PART.name = outer
        with _LOCK:
            row = STATE["parts"].get(name)
            if row is None:
                row = STATE["parts"][name] = [0, 0.0, 0.0, 0]
            row[0] += 1
            row[1] += dc
            row[2] += dw


def note_herdr() -> None:
    """One herdr process started on this thread: counted to the part it runs in, if any (fleet._herdr_run calls it)."""
    name = getattr(_PART, "name", None)
    if name is None:
        return
    with _LOCK:
        row = STATE["parts"].get(name)
        if row is None:
            row = STATE["parts"][name] = [0, 0.0, 0.0, 0]
        row[3] += 1


def _since_install(t: threading.Thread, cpu: float) -> float:
    """A thread's CPU since install: its CPU at install taken off for a thread that was alive then. A smaller reading
    than that base is a new thread that reused the native id, counted from its start."""
    base = STATE["thread0"].get(t.native_id, 0.0)
    return cpu - base if cpu >= base else cpu


def _note_ended(t: threading.Thread) -> None:
    """Called ON the ending thread, after its run: its own CPU since install goes to `ended` under its group, and its
    install-time base is dropped, so a later thread that reuses its native id is counted from its own start."""
    if not STATE["installed"]:
        return
    used = _since_install(t, time.thread_time())
    with _LOCK:
        row = STATE["ended"].setdefault(group_of(t.name), [0, 0.0])
        row[0] += 1
        row[1] += used
        STATE["thread0"].pop(t.native_id, None)


def _hook_thread_exit() -> None:
    """Wrap threading.Thread's bootstrap so every Python thread reports its CPU as it ends (`_note_ended`). Python has no
    public thread-exit hook, and a subclass's run() can't be wrapped from outside, so the private `_bootstrap_inner`,
    which every thread runs once, is the one place. Once per process. A thread already running when the hook goes in
    is inside the old bootstrap and is not reported when it ends: its CPU stays outside (the server installs at startup,
    so that is only the threads its startup began)."""
    global _EXIT_HOOKED
    if _EXIT_HOOKED:
        return
    # A PRIVATE METHOD, SO IT MAY NOT BE THERE (another Python, a later version). This runs at server startup, so a
    # missing one must cost only the ended-thread numbers, never the server: no hook, `ended` stays empty.
    orig = getattr(threading.Thread, "_bootstrap_inner", None)
    if not callable(orig):
        return

    def _bootstrap_inner(self: threading.Thread) -> None:
        try:
            orig(self)
        finally:
            try:
                _note_ended(self)
            except Exception:
                pass   # a report about a thread never breaks the thread's ending
    threading.Thread._bootstrap_inner = _bootstrap_inner   # type: ignore[attr-defined]
    _EXIT_HOOKED = True


def install(loop: Any) -> None:
    """Wrap `loop.run_in_executor` so every call through it is charged, and every Python thread's ending; mark the
    start. Once per loop."""
    if getattr(loop, "_loopcost_installed", False):
        return
    orig = loop.run_in_executor

    def run_in_executor(executor: Any, func: Callable[..., Any], *args: Any) -> Any:
        return orig(executor, charged(func), *args)
    loop.run_in_executor = run_in_executor
    loop._loopcost_installed = True
    STATE.update(installed=True, since=time.time(), process0=time.process_time(), main0=time.thread_time(),
                 main_ident=threading.get_ident(), cost={}, parts={}, ended={}, threads_at=None, threads=None,
                 thread0={t.native_id: c for t in threading.enumerate() if (c := thread_cpu(t)) is not None})
    _hook_thread_exit()


def threads_table() -> dict[str, Any]:
    """Each live Python thread's CPU since install (its CPU at install taken off), grouped by `group_of` its name and
    costliest first, with the group's native ids; the Python threads that ended since install, the same way; and the
    process's CPU outside both: the native libraries' own threads."""
    process = time.process_time() - STATE["process0"]
    groups: dict[str, list[Any]] = {}
    for t in threading.enumerate():
        c = thread_cpu(t)
        if c is None:
            continue
        row = groups.setdefault(group_of(t.name), [0, 0.0, []])
        row[0] += 1
        row[1] += _since_install(t, c)
        row[2].append(t.native_id)
    with _LOCK:
        ended = {n: list(r) for n, r in STATE["ended"].items()}
    python_s = sum(r[1] for r in groups.values())
    ended_s = sum(r[1] for r in ended.values())
    rows = sorted(groups.items(), key=lambda kv: -kv[1][1])
    gone = sorted(ended.items(), key=lambda kv: -kv[1][1])
    return {"threads": [{"name": n, "n": r[0], "cpu_s": round(r[1], 3), "native_ids": sorted(r[2])}
                        for n, r in rows[:TOP]],
            "python_native_ids": sorted(i for r in groups.values() for i in r[2]),
            "ended_threads": {"n": sum(r[0] for r in ended.values()), "cpu_s": round(ended_s, 3),
                              "by_name": [{"name": n, "n": r[0], "cpu_s": round(r[1], 3)} for n, r in gone[:TOP]]},
            "outside_python_threads_cpu_s": round(max(0.0, process - python_s - ended_s), 2)}


def snapshot() -> dict[str, Any] | None:
    """{since, process_cpu_s, main_thread_cpu_s, charged_cpu_s, uncharged_cpu_s, top: [{name, calls, cpu_s,
    wall_s}], threads: [{name, n, cpu_s}], outside_python_threads_cpu_s, threads_read_at} since install; None before.
    main_thread_cpu_s (and so uncharged) is None when read off the main thread. The thread table is the one read at
    `threads_read_at`, read again only when THREADS_EVERY_S has passed."""
    if not STATE["installed"]:
        return None
    mono = time.monotonic()
    if STATE["threads_at"] is None or mono - STATE["threads_at"][0] >= THREADS_EVERY_S:
        STATE["threads"] = threads_table()
        STATE["threads_at"] = (mono, time.time())
    process = time.process_time() - STATE["process0"]
    main = time.thread_time() - STATE["main0"] if threading.get_ident() == STATE["main_ident"] else None
    with _LOCK:
        rows = [(n, r[0], r[1], r[2]) for n, r in STATE["cost"].items()]
        parts = sorted(((n, *r) for n, r in STATE["parts"].items()), key=lambda r: -r[2])
    charged_s = sum(r[2] for r in rows)
    rows.sort(key=lambda r: -r[2])
    return {"since": STATE["since"], "process_cpu_s": round(process, 2),
            "main_thread_cpu_s": None if main is None else round(main, 2), "charged_cpu_s": round(charged_s, 2),
            "uncharged_cpu_s": None if main is None else round(max(0.0, process - charged_s - main), 2),
            "top": [{"name": n, "calls": c, "cpu_s": round(cpu, 3), "wall_s": round(w, 3)}
                    for n, c, cpu, w in rows[:TOP]],
            # (the top by CPU, and every board.* part whatever its rank: a part that mostly waits on a child process,
            # git, costs the server thread no CPU and would fall out of the top with its wall time, which is what it
            # tells; the board's parts are what a build's cost is split into, so all of them are read together)
            "parts": [{"name": n, "calls": c, "cpu_s": round(cpu, 3), "wall_s": round(w, 3), "herdr": h}
                      for i, (n, c, cpu, w, h) in enumerate(parts) if i < TOP or n.startswith("board.")],
            **STATE["threads"], "threads_read_at": STATE["threads_at"][1]}
