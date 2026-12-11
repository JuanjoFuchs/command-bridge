"""Which threads of a running process burn its CPU, named by the module each thread started in. Read-only.

The server's own `loop_cost` names Python's threads (`threads`) and charges Python's parts, but CPU spent in threads
Python never started (an onnxruntime pool, CUDA's workers, a DLL's timer) shows only as `outside_python_threads_cpu_s`.
This reads them from outside: each thread's CPU over a window (psutil, twice), and the module its start address lies
in (Windows: NtQueryInformationThread's Win32 start address, against the process's loaded modules). It never pauses,
suspends or injects into the process: a thread handle with query rights and a module list are all it opens, so it is
safe on his live server while he talks.

    <venv python> scripts/threadcpu.py --pid <pid> [--seconds 60] [--top 15] [--out FILE] [--cb <command-bridge CLI>]
                                       [--step S [--burst-s 0.5]]

With --step, it reads every S seconds instead of only at the window's two ends: a thread that started and ended inside
the window (two reads never see it) is counted up to its last read, its start module is read while it lives, and
`bursts` lists each step in which one thread used at least --burst-s CPU seconds, with when (`at_s`), its module, and
with --cb whether it is Python's and the function it runs (`name`, from loop_cost). That is how a short burst on an
idle server is named. With --cb it reads `status --debug` at the first and last step and every --cb-every seconds
(60) between, never every step: the server works to answer each read, so frequent reads could look like the burst
itself; each burst says `near_status_read` when a read fell within a second of its step.
Each thread is known by its id and its creation time, because Windows hands a dead thread's id to a new one: a reused
id is a new thread, counted from 0, with its own start module.

With --cb on Command Bridge's own server, the live Python threads' native ids come from its `status --debug`
(loop_cost.python_native_ids), so `python_vs_native` splits the window's CPU into Python's threads and every other
thread, a native library's, and each of the busiest threads says which it is.

Prints JSON: the window, the process's CPU in it, CPU by start module (with thread counts), and the busiest threads.
A Python thread starts in the C runtime (ucrtbase.dll's thread start) like any other thread made through it, so
`ucrtbase.dll` is mostly Python's own threads; onnxruntime.dll, nvcuda64.dll and the like are their libraries' pools.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time
from collections.abc import Iterable
from ctypes import wintypes

import psutil

THREAD_QUERY_INFORMATION = 0x0040
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
THREAD_QUERY_SET_WIN32_START_ADDRESS = 9
LIST_MODULES_ALL = 0x03


def thread_times(pid: int) -> dict[int, float]:
    """{thread id: user + system CPU seconds so far}."""
    return {t.id: t.user_time + t.system_time for t in psutil.Process(pid).threads()}


def cpu_deltas(before: dict[int, float], after: dict[int, float]) -> dict[int, float]:
    """CPU each thread used between the two reads. A thread that started inside the window counts from 0; one that
    ended inside it is gone from `after` and is not counted (its last part is unknowable from outside). PURE."""
    return {tid: max(0.0, t - before.get(tid, 0.0)) for tid, t in after.items()}


def module_of(addr: int | None, modules: Iterable[tuple[int, int, str]]) -> str:
    """The module whose image holds `addr`, from (base, size, name) rows; 'unknown' when none does or no address."""
    if not addr:
        return "unknown"
    for base, size, name in modules:
        if base <= addr < base + size:
            return name
    return "unknown"


def by_module(deltas: dict[int, float], starts: dict[int, int | None],
              modules: list[tuple[int, int, str]]) -> list[dict]:
    """CPU summed by start module, busiest first: [{module, cpu_s, threads, busy_threads}]. PURE."""
    rows: dict[str, dict] = {}
    for tid, cpu in deltas.items():
        m = module_of(starts.get(tid), modules)
        r = rows.setdefault(m, {"module": m, "cpu_s": 0.0, "threads": 0, "busy_threads": 0})
        r["cpu_s"] += cpu
        r["threads"] += 1
        r["busy_threads"] += 1 if cpu >= 0.05 else 0
    out = sorted(rows.values(), key=lambda r: -r["cpu_s"])
    for r in out:
        r["cpu_s"] = round(r["cpu_s"], 2)
    return out


# ---- Windows reads (query rights only: nothing here pauses or writes to the process) ----------------------------

def _win() -> tuple:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    k32.OpenThread.restype = wintypes.HANDLE
    k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtQueryInformationThread.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                               ctypes.c_void_p]
    psapi.EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE), wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    psapi.GetModuleBaseNameW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    psapi.GetModuleInformation.argtypes = [wintypes.HANDLE, wintypes.HMODULE, ctypes.c_void_p, wintypes.DWORD]
    return k32, ntdll, psapi


class _ModInfo(ctypes.Structure):
    _fields_ = [("lpBaseOfDll", ctypes.c_void_p), ("SizeOfImage", wintypes.DWORD), ("EntryPoint", ctypes.c_void_p)]


def start_addresses(tids: Iterable[int]) -> dict[int, int | None]:
    """{thread id: its Win32 start address}, None where the thread can't be opened (gone, or denied)."""
    k32, ntdll, _ = _win()
    out: dict[int, int | None] = {}
    for tid in tids:
        h = k32.OpenThread(THREAD_QUERY_INFORMATION, False, tid)
        if not h:
            out[tid] = None
            continue
        try:
            addr = ctypes.c_void_p()
            st = ntdll.NtQueryInformationThread(h, THREAD_QUERY_SET_WIN32_START_ADDRESS, ctypes.byref(addr),
                                                ctypes.sizeof(addr), None)
            out[tid] = addr.value if st == 0 else None
        finally:
            k32.CloseHandle(h)
    return out


class _FileTime(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


def _ticks(ft: _FileTime) -> int:
    return ft.hi << 32 | ft.lo


def thread_reads(pid: int) -> dict[int, tuple[int, float, int | None]]:
    """{thread id: (creation time in FILETIME ticks, CPU seconds so far, Win32 start address)} for every thread of
    `pid`, all three read through ONE handle to the thread: Windows reuses a thread id once its thread has ended, so
    the creation time, the CPU and the start read through separate opens could belong to two threads. A thread that
    can't be opened or read (it ended after the listing) is left out of this read."""
    k32, ntdll, _ = _win()
    k32.GetThreadTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_FileTime)] * 4
    out: dict[int, tuple[int, float, int | None]] = {}
    for tid in [t.id for t in psutil.Process(pid).threads()]:
        h = k32.OpenThread(THREAD_QUERY_INFORMATION, False, tid)
        if not h:
            continue
        try:
            c, e, kt, ut = _FileTime(), _FileTime(), _FileTime(), _FileTime()
            if not k32.GetThreadTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
                continue
            addr = ctypes.c_void_p()
            st = ntdll.NtQueryInformationThread(h, THREAD_QUERY_SET_WIN32_START_ADDRESS, ctypes.byref(addr),
                                                ctypes.sizeof(addr), None)
            out[tid] = (_ticks(c), (_ticks(kt) + _ticks(ut)) / 1e7, addr.value if st == 0 else None)
        finally:
            k32.CloseHandle(h)
    return out


def modules(pid: int) -> list[tuple[int, int, str]]:
    """The process's loaded modules as (base, size, name)."""
    k32, _, psapi = _win()
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return []
    try:
        need = wintypes.DWORD()
        arr = (wintypes.HMODULE * 4096)()
        if not psapi.EnumProcessModulesEx(h, arr, ctypes.sizeof(arr), ctypes.byref(need), LIST_MODULES_ALL):
            return []
        out = []
        for hm in arr[:min(4096, need.value // ctypes.sizeof(wintypes.HMODULE))]:
            info = _ModInfo()
            name = ctypes.create_unicode_buffer(260)
            if psapi.GetModuleInformation(h, hm, ctypes.byref(info), ctypes.sizeof(info)) and \
                    psapi.GetModuleBaseNameW(h, hm, name, 260):
                out.append((int(info.lpBaseOfDll or 0), int(info.SizeOfImage), name.value))
        return out
    finally:
        k32.CloseHandle(h)


def step_gains(samples: list[tuple[float, dict[int, float]]]) -> list[tuple[float, dict[int, float]]]:
    """Each step's CPU per thread, from reads taken every few seconds: [(the step's end time, {tid: CPU in that step})].
    A thread first seen after the first read counts from 0; one gone at a read has its CPU up to its last read and none
    after (what two reads at the window's ends cannot do: a thread that lived only inside the window is still counted).
    Each thread is measured against the LAST READ THAT SAW IT, not only the read before: a read can miss a live thread
    (it couldn't be opened that moment), and measured from 0 when it came back its whole lifetime's CPU would read as one
    step's burst. PURE."""
    out = []
    seen: dict = dict(samples[0][1]) if samples else {}
    for t, cur in samples[1:]:
        out.append((t, {tid: max(0.0, c - seen.get(tid, 0.0)) for tid, c in cur.items()}))
        seen.update(cur)
    return out


Key = tuple  # (thread id, creation time): one thread, even when Windows reuses its id


def key_threads(reads: dict[int, tuple[int, float, int | None]]) -> tuple[dict[Key, float], dict[Key, int | None]]:
    """One read keyed by (id, creation time), so a reused id is a new thread counted from 0: ({key: CPU so far},
    {key: start address}), both from the same read of the same thread. PURE."""
    cpu: dict[Key, float] = {}
    start: dict[Key, int | None] = {}
    for tid, (made, c, addr) in reads.items():
        cpu[(tid, made)] = c
        start[(tid, made)] = addr
    return cpu, start


def run_steps(seconds: float, step: float, read_threads, read_loop_cost=None,
              clock=time.monotonic, sleep=time.sleep, lc_every: float = 60.0) -> dict:
    """The --step reading: every `step` seconds each thread's CPU and start address, keyed by (id, creation time), all
    from one read of the thread (`read_threads`, `thread_reads`); the start is kept from the first read that saw the
    thread, since it may be gone by the end. With `read_loop_cost`, which threads are Python's and the
    function each runs, as that read lists them (a thread that ended was Python's if a read saw it listed; an id reused by
    a native thread after it is not) -- read at the first step, then at most every `lc_every` seconds, and at the last:
    the read is a `status --debug` that the server answers with work of its own, so read every step it could BE the burst
    being hunted. Its times are returned (`lc_at`) so a burst near one is marked. The readers are passed in so the loop
    runs on made-up threads in a test. Returns {samples, starts, python (set of keys, or None without loop_cost), names,
    lc_at}."""
    samples: list[tuple[float, dict[Key, float]]] = []
    starts: dict[Key, int | None] = {}
    names: dict[Key, str] = {}
    py: set[Key] | None = None
    lc_at: list[float] = []
    end = clock() + seconds
    while True:
        now = clock()
        last = now >= end
        cur, start = key_threads(read_threads())
        samples.append((now, cur))
        starts.update({k: a for k, a in start.items() if k not in starts})
        if read_loop_cost is not None and (not lc_at or last or now - lc_at[-1] >= lc_every):
            lc_at.append(clock())
            lc = read_loop_cost()
            ids = (lc or {}).get("python_native_ids")
            if isinstance(ids, list):
                ids_now = {int(i) for i in ids}
                py = (py or set()) | {k for k in cur if k[0] in ids_now}
            by_id = python_names(lc)
            names.update({k: by_id[k[0]] for k in cur if k[0] in by_id})
        if last:
            break
        sleep(min(step, max(0.0, end - clock())))
    return {"samples": samples, "starts": starts, "python": py, "names": names, "lc_at": lc_at}


def series_totals(samples: list[tuple[float, dict[int, float]]]) -> dict[int, float]:
    """Each thread's CPU over the whole window, summed step by step (so short-lived threads are in it). PURE."""
    tot: dict[int, float] = {}
    for _, g in step_gains(samples):
        for tid, c in g.items():
            tot[tid] = tot.get(tid, 0.0) + c
    return tot


def bursts(samples: list[tuple[float, dict[int, float]]], min_s: float) -> list[dict]:
    """Every step in which one thread used at least `min_s` CPU seconds, in time order (busiest first within a step):
    when a burst happened (the step from `from_s` to `at_s`) and which thread ran it, measured from the first read's
    time. PURE."""
    if not samples:
        return []
    t0, rows = samples[0][0], []
    for (t_prev, _), (t, g) in zip(samples, step_gains(samples), strict=False):
        for tid, c in sorted(g.items(), key=lambda kv: -kv[1]):
            if c >= min_s:
                rows.append({"from_s": round(t_prev - t0, 1), "at_s": round(t - t0, 1), "tid": tid, "cpu_s": round(c, 2)})
    return rows


def near_any(lo: float, hi: float, times: list[float], slack: float = 1.0) -> bool:
    """Whether any of `times` falls in [lo - slack, hi + slack]. PURE."""
    return any(lo - slack <= x <= hi + slack for x in times)


def split_python(deltas: dict[int, float], python_ids: set[int] | None) -> dict | None:
    """CPU of the threads Python runs (their native ids, from the server's loop_cost) against every other thread, a
    native library's. None when the ids aren't known. PURE."""
    if python_ids is None:
        return None
    py = sum(c for tid, c in deltas.items() if tid in python_ids)
    return {"python_cpu_s": round(py, 2), "native_cpu_s": round(sum(deltas.values()) - py, 2),
            "native_threads": sum(1 for tid in deltas if tid not in python_ids)}


def _loop_cost(cli: str) -> dict | None:
    import subprocess
    try:
        out = subprocess.run([cli, "status", "--debug"], capture_output=True, text=True, timeout=30).stdout
        lc = json.loads(out).get("loop_cost")
    except Exception:
        return None
    return lc if isinstance(lc, dict) else None


def python_ids_from_status(cli: str) -> set[int] | None:
    """The live Python threads' native ids from Command Bridge's own `status --debug` (loop_cost.python_native_ids);
    None when the server or the field isn't there. Read after the window, so threads that started in it are in it."""
    ids = (_loop_cost(cli) or {}).get("python_native_ids")
    return {int(i) for i in ids} if isinstance(ids, list) else None


def python_names(loop_cost: dict | None) -> dict[int, str]:
    """{native id: the function a Python thread runs}, from loop_cost's thread groups. PURE."""
    names: dict[int, str] = {}
    for g in (loop_cost or {}).get("threads") or []:
        for nid in g.get("native_ids") or []:
            names[int(nid)] = str(g.get("name"))
    return names


def thread_report(deltas: dict, starts: dict, mods: list[tuple[int, int, str]], window: float, py_ids: set | None,
                  names: dict, top: int, samples: list | None = None, burst_s: float = 0.5,
                  lc_at: list[float] | None = None) -> dict:
    """The report's thread part, from threads keyed by id (two reads) or by (id, creation time) (--step): the totals,
    Python against native, CPU by start module, the busiest threads and, given the step reads, the bursts, each thread
    tagged with its start module, whether it is Python's and its loop_cost name. PURE."""
    def tid_of(k) -> int:
        return k[0] if isinstance(k, tuple) else k

    def tag(k) -> dict:
        return {"tid": tid_of(k), "module": module_of(starts.get(k), mods),
                **({"python": k in py_ids} if py_ids is not None else {}), **({"name": names[k]} if k in names else {})}
    out = {"window_s": round(window, 1), "threads_cpu_s": round(sum(deltas.values()), 2), "threads": len(deltas),
           "python_vs_native": split_python(deltas, py_ids), "by_module": by_module(deltas, starts, mods),
           "busiest": [{**tag(k), "cpu_s": round(c, 2), "pct_core": round(100 * c / window, 1) if window else 0.0}
                       for k, c in sorted(deltas.items(), key=lambda kv: -kv[1])[:top]]}
    if samples is not None:
        # (a burst whose step holds a loop_cost read, within a second, may be the server answering that read)
        t0 = samples[0][0] if samples else 0.0
        out["bursts"] = [{**b, **tag(b["tid"]),
                          **({"near_status_read": near_any(t0 + b["from_s"], t0 + b["at_s"], lc_at)}
                             if lc_at is not None else {})}
                         for b in bursts(samples, burst_s)]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, required=True)
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--out", help="also write the JSON here")
    ap.add_argument("--cb", help="the command-bridge CLI: tag the threads Python runs from its status --debug, so the "
                                 "rest are known to be native libraries' (Command Bridge's server only)")
    ap.add_argument("--step", type=float, default=0.0,
                    help="read every STEP seconds instead of only at the window's ends: threads that live only inside "
                         "the window are counted, and `bursts` says when each busy step happened and on which thread")
    ap.add_argument("--burst-s", type=float, default=0.5, help="with --step: a step where one thread used this much CPU "
                                                               "is a burst")
    ap.add_argument("--cb-every", type=float, default=60.0,
                    help="with --step and --cb: read loop_cost at the first and last step and at most this often "
                         "between (each read is a status --debug the server does work to answer); each burst says "
                         "`near_status_read` when one fell within a second of its step")
    a = ap.parse_args()
    if os.name != "nt":
        raise SystemExit("Windows only: the start-address read is a Windows call")
    proc = psutil.Process(a.pid)
    cpu0, t0 = proc.cpu_times(), time.monotonic()
    if a.step > 0:
        run = run_steps(a.seconds, a.step, lambda: thread_reads(a.pid),
                        (lambda: _loop_cost(a.cb)) if a.cb else None, lc_every=a.cb_every)
        deltas, starts, py_ids, names = series_totals(run["samples"]), run["starts"], run["python"], run["names"]
    else:
        before = thread_times(a.pid)
        time.sleep(a.seconds)
        after = thread_times(a.pid)
        deltas = cpu_deltas(before, after)
        starts = start_addresses(deltas)
        py_ids, names, run = (python_ids_from_status(a.cb) if a.cb else None), {}, None
    cpu1, t1 = proc.cpu_times(), time.monotonic()
    report = {"pid": a.pid,
              "process_cpu_s": round((cpu1.user + cpu1.system) - (cpu0.user + cpu0.system), 2),
              **thread_report(deltas, starts, modules(a.pid), t1 - t0, py_ids, names, a.top,
                              run["samples"] if run else None, a.burst_s,
                              (run["lc_at"] if a.cb else None) if run else None)}
    if a.step > 0:
        report["step_s"] = a.step
    text = json.dumps(report, indent=1)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
