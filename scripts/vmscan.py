#!/usr/bin/env python
"""What a live process's committed memory is made of, read without pausing it: a VMMap-style scan.

    python scripts/vmscan.py <pid> [--top 20]
    python scripts/vmscan.py --server [--top 20]       the running server (`command-bridge status --debug`'s pid)

Walks the address space with VirtualQueryEx under PROCESS_QUERY_INFORMATION only: no memory is read, nothing is
attached, the process never stops. Sums committed MEM_PRIVATE memory per allocation (its base, committed MiB, span,
regions), and counts image (DLL) and mapped (file) memory apart, since they sit outside the private commit. Adds the
process's GPU memory from Windows' `GPU Process Memory` counters: on a WDDM driver nvidia-smi gives no per-process
number, and every MiB a process holds on the GPU is charged to its commit as well.

Why it exists: JJ asked why Command Bridge took so much. This scan found 8,930 MiB of private
commit with 970 MiB resident, 7,061 MiB of it in ~110 untouched 64 MiB blocks, against 6,011 MiB of the server's GPU:
the ONNX GPU pools, mirrored into commit. Kept here so the next memory question starts from a tool (vela).
Windows only. Prints one JSON object; all sizes are MiB.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable
from typing import Any

MiB = 1024 * 1024
MEM_COMMIT, MEM_RESERVE = 0x1000, 0x2000
MEM_PRIVATE, MEM_MAPPED, MEM_IMAGE = 0x20000, 0x40000, 0x1000000
BUCKETS = (("<1", 1), ("1-16", 16), ("16-256", 256), (">=256", float("inf")))
"""Private commit by the size of the allocation it sits in, MiB. Heaps and small buffers fill the first two; the
GPU pools' mirrors and big arrays the last two."""


def regions(pid: int) -> Iterable[dict]:
    """Every region of the process: {base, alloc_base, size, state, type}. Read-only (VirtualQueryEx)."""
    import ctypes
    import ctypes.wintypes as wt

    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                    ("AllocationProtect", wt.DWORD), ("PartitionId", wt.WORD), ("RegionSize", ctypes.c_size_t),
                    ("State", wt.DWORD), ("Protect", wt.DWORD), ("Type", wt.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    h = k32.OpenProcess(0x0400, False, pid)              # PROCESS_QUERY_INFORMATION, nothing more
    if not h:
        raise OSError(f"OpenProcess({pid}) failed: {ctypes.get_last_error()}")
    try:
        addr, mbi = 0, MBI()
        while addr < 0x7FFFFFFFFFFF and k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                                           ctypes.sizeof(mbi)):
            yield {"base": mbi.BaseAddress or 0, "alloc_base": mbi.AllocationBase or 0, "size": mbi.RegionSize,
                   "state": mbi.State, "type": mbi.Type}
            addr = (mbi.BaseAddress or 0) + mbi.RegionSize
    finally:
        k32.CloseHandle(h)


def summarize(rows: Iterable[dict], top: int = 20) -> dict[str, Any]:
    """The scan's answer from its regions. PURE, so a test feeds it made-up regions."""
    totals = {"private_commit": 0, "image_commit": 0, "mapped_commit": 0, "private_reserved_only": 0}
    allocs: dict[int, dict] = {}
    for r in rows:
        size, state, kind = r["size"], r["state"], r["type"]
        if state == MEM_COMMIT:
            key = {MEM_PRIVATE: "private_commit", MEM_IMAGE: "image_commit", MEM_MAPPED: "mapped_commit"}.get(kind)
            if key:
                totals[key] += size
        elif state == MEM_RESERVE and kind == MEM_PRIVATE:
            totals["private_reserved_only"] += size
        if kind == MEM_PRIVATE and state in (MEM_COMMIT, MEM_RESERVE):
            a = allocs.setdefault(r["alloc_base"], {"commit": 0, "span": 0, "regions": 0})
            a["span"] += size
            if state == MEM_COMMIT:
                a["commit"] += size
                a["regions"] += 1
    buckets = {name: 0 for name, _ in BUCKETS}
    for a in allocs.values():
        if a["commit"]:
            mib = a["commit"] / MiB
            buckets[next(name for name, hi in BUCKETS if mib < hi)] += a["commit"]
    ranked = sorted(((b, a) for b, a in allocs.items() if a["commit"]), key=lambda ba: -ba[1]["commit"])
    sizes: dict[float, int] = {}
    for _, a in ranked:
        k = round(a["commit"] / MiB, 1)
        sizes[k] = sizes.get(k, 0) + 1
    return {
        "totals_mib": {k: round(v / MiB) for k, v in totals.items()},
        "private_commit_by_allocation_mib": {k: round(v / MiB) for k, v in buckets.items()},
        "allocations": len(ranked),
        # the most common allocation sizes: a pool that grows in fixed blocks shows as one size many times
        "common_sizes_mib": [{"mib": k, "count": n} for k, n in sorted(sizes.items(), key=lambda kv: -kv[1])[:5]],
        "top": [{"base": hex(b), "commit_mib": round(a["commit"] / MiB, 1), "span_mib": round(a["span"] / MiB, 1),
                 "regions": a["regions"]} for b, a in ranked[:top]],
    }


def gpu_counter_paths(pid: int) -> list[str]:
    """The two `GPU Process Memory` counters of `pid`. An instance is named `pid_<pid>_luid_..._phys_<n>`, so the
    pattern ends the pid with its underscore: `pid_1220*` would also take pid 12200's and 1220x's instances and add
    their memory to this one's. PURE."""
    return [f"\\GPU Process Memory(pid_{pid}_*)\\{c}" for c in ("Dedicated Usage", "Shared Usage")]


def gpu_mib(pid: int) -> dict[str, int] | None:
    """The process's GPU memory from Windows' counters (dedicated, shared), MiB; None when they can't be read."""
    paths = ",".join(f"'{p}'" for p in gpu_counter_paths(pid))
    q = (f"(Get-Counter {paths} -ErrorAction SilentlyContinue).CounterSamples | "
         "ForEach-Object { $_.Path.Split('\\')[-1] + '=' + [int64]$_.CookedValue }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", q], capture_output=True, text=True,
                             timeout=30, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    got: dict[str, int] = {}
    for line in out.splitlines():
        name, _, v = line.strip().partition("=")
        if v.lstrip("-").isdigit():
            key = "dedicated" if "dedicated" in name else "shared" if "shared" in name else None
            if key:
                got[key] = got.get(key, 0) + int(v) // MiB
    return got or None


def server_pid() -> int:
    out = subprocess.run(["command-bridge", "status", "--debug"], capture_output=True, text=True, timeout=60,
                         check=False, shell=sys.platform == "win32").stdout
    pid = json.loads(out).get("pid")
    if not isinstance(pid, int):
        raise SystemExit("no server pid in `command-bridge status --debug`")
    return pid


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("pid", nargs="?", type=int)
    ap.add_argument("--server", action="store_true", help="scan the running Command Bridge server")
    ap.add_argument("--top", type=int, default=20)
    args = ap.parse_args(argv)
    if sys.platform != "win32":
        raise SystemExit("vmscan reads Windows' address space; run it on Windows")
    if (args.pid is None) == (not args.server):
        ap.error("give a pid or --server")
    pid = args.pid if args.pid is not None else server_pid()
    out = {"pid": pid, **summarize(regions(pid), args.top), "gpu_mib": gpu_mib(pid)}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
