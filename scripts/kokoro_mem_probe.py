#!/usr/bin/env python
"""What the voice model costs in host memory, at load and at its first sentence, under one onnxruntime variant.

    python scripts/kokoro_mem_probe.py --variant now|cpu_arena_off|cpu_shrink [--runs N]

Every boot's engine_loaded stamps say the same: kokoro's load adds about 380 MB resident, and its FIRST synthesis adds
about 546 MB more (35 private blocks of 15.8 MB, read with a working-set breakdown). This loads the server's own voice
engine (tts._ResidentKokoro, the real session code) in this process alone, speaks one made-up sentence, then N more,
and prints one JSON object: resident and private MB at each step, the device the session really got, and the variant.
`now` is the server as it is. `cpu_arena_off` builds the session with SessionOptions.enable_cpu_mem_arena = False.
`cpu_shrink` adds cpu:0 to the run option that shrinks the pool after each run. A session that lands on the CPU is
reported (`device`, `fell_back`) and its numbers mean nothing for the question: onnxruntime moves a session whose
CUDA provider refuses an option to the CPU without raising.

`cpu_only` builds the same voice on the CPU (no CUDA at all), the control for who owns what.

THE BLOCK CENSUS (each step): the live server holds 640 MB in exactly 20 private blocks of 32 MB, plain read-write and
almost never touched, beside ~470 MB of write-combined blocks (GPU-driver memory mapped in). Each step counts this
process's own 32 MB read-write blocks and its write-combined blocks, so the step where they appear names their owner:
the CUDA DLLs loading, the session being built, or the first sentence; and `cpu_only` says whether onnxruntime makes them
without CUDA. Only this process's own address space is read.

It loads a model on the GPU: one variant per process, on the lead's go, never next to another GPU load. It never
touches a server; its data directory is a fresh temporary one.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
VARIANTS = ("now", "cpu_arena_off", "cpu_shrink", "cpu_only")
SENTENCE = "The quick brown fox checks the build, finds it green, and goes back to sleep."
MB = 2 ** 20
MEM_COMMIT, MEM_PRIVATE, PAGE_READWRITE, PAGE_WRITECOMBINE = 0x1000, 0x20000, 0x04, 0x400


def block_census(regions: list[tuple[int, int, int, int, int]]) -> dict[str, Any]:
    """From (allocation base, size, protect, type, state) regions: the private committed allocations of 32 MB (31.5 to
    32.5) that are plain read-write, and those that are write-combined (any size), counted and summed. PURE."""
    allocs: dict[int, list] = {}
    for base, size, protect, typ, state in regions:
        if state != MEM_COMMIT or typ != MEM_PRIVATE:
            continue
        a = allocs.setdefault(base, [0, 0])
        a[0] += size
        a[1] |= protect
    rw32 = [s for s, p in allocs.values() if 31.5 * MB <= s <= 32.5 * MB and p == PAGE_READWRITE]
    wc = [s for s, p in allocs.values() if p & PAGE_WRITECOMBINE]
    return {"rw32_blocks": len(rw32), "rw32_mb": round(sum(rw32) / MB), "wc_blocks": len(wc),
            "wc_mb": round(sum(wc) / MB)}


def own_regions() -> list[tuple[int, int, int, int, int]]:
    """This process's own address space, region by region (VirtualQuery on itself; Windows only, else empty)."""
    if os.name != "nt":
        return []
    import ctypes
    import ctypes.wintypes as wt

    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                    ("AllocationProtect", wt.DWORD), ("PartitionId", wt.WORD), ("RegionSize", ctypes.c_size_t),
                    ("State", wt.DWORD), ("Protect", wt.DWORD), ("Type", wt.DWORD)]
    vq = ctypes.WinDLL("kernel32").VirtualQuery
    vq.argtypes = [ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
    vq.restype = ctypes.c_size_t
    out, addr, m = [], 0, MBI()
    while vq(addr, ctypes.byref(m), ctypes.sizeof(m)):
        base = m.BaseAddress or 0
        out.append((m.AllocationBase or 0, m.RegionSize, m.Protect, m.Type, m.State))
        addr = base + m.RegionSize
        if addr >= 1 << 47:
            break
    return out


def census() -> dict[str, Any]:
    return block_census(own_regions())


def apply_variant(variant: str, ort: Any, config: Any) -> None:
    """Set the variant up before the engine builds its session. `now` changes nothing."""
    if variant == "cpu_arena_off":
        real = ort.SessionOptions

        def options() -> Any:
            so = real()
            so.enable_cpu_mem_arena = False
            return so
        ort.SessionOptions = options
    elif variant == "cpu_shrink":
        config.KOKORO_CUDA_SHRINK = "cpu:0;gpu:0"
    elif variant not in ("now", "cpu_only"):          # cpu_only is set by the provider, before config is read
        raise ValueError(f"unknown variant {variant!r}; one of {', '.join(VARIANTS)}")


def run(variant: str, runs: int, engine: Any, sample: Any, voice: str, census: Any = None,
        preload: Any = None) -> dict[str, Any]:
    """Memory (and the block census, when given) at start, after the CUDA DLLs load (`preload`, when given), after the
    session is built, after the first sentence and after `runs` more; the device. PURE but for its arguments."""
    out: dict[str, Any] = {"variant": variant, "steps": {}}

    def step(name: str) -> None:
        out["steps"][name] = {**(sample() or {}), **(census() if census else {})}
    step("start")
    if preload is not None:
        preload()
        step("dlls")
    engine._load()
    step("loaded")
    out["device"], out["fell_back"] = engine.device, getattr(engine, "fell_back", None)
    out["unavailable"] = getattr(engine, "unavailable_reason", None)
    if out["unavailable"]:
        return out
    engine.synthesize(SENTENCE, voice, 1.0, 0.0)
    step("first_sentence")
    for _ in range(runs):
        engine.synthesize(SENTENCE, voice, 1.0, 0.0)
    step(f"after_{runs}_more")
    out["shrink_dropped"] = getattr(engine, "shrink_dropped", None)
    s = out["steps"]

    def grew(a: str, b: str, k: str) -> float | None:
        x, y = (s.get(a) or {}).get(k), (s.get(b) or {}).get(k)
        return None if x is None or y is None else round(y - x, 1)
    out["load_rss_mb"], out["first_rss_mb"] = grew("start", "loaded", "rss_mb"), grew("loaded", "first_sentence", "rss_mb")
    out["first_private_mb"] = grew("loaded", "first_sentence", "private_mb")
    out["later_rss_mb"] = grew("first_sentence", f"after_{runs}_more", "rss_mb")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--variant", choices=VARIANTS, required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--models-dir", default=os.path.join(os.path.dirname(ROOT), "command-bridge", "models"),
                    help="where kokoro-v1.0.onnx and voices-v1.0.bin are (read only; default: the main checkout's)")
    args = ap.parse_args(argv)
    os.environ["COMMAND_BRIDGE_DIR"] = tempfile.mkdtemp(prefix="kokoro-mem-")   # never his sessions
    os.environ["COMMAND_BRIDGE_MODELS_DIR"] = args.models_dir
    cpu = args.variant == "cpu_only"
    os.environ["COMMAND_BRIDGE_TTS_PROVIDER"] = "cpu" if cpu else "cuda"
    if cpu:   # a thread cap makes tts build an explicit CPU-only session; without one the library tries CUDA first
        os.environ["COMMAND_BRIDGE_TTS_THREADS"] = str(max(1, (os.cpu_count() or 2) // 2))
    import onnxruntime as ort

    from command_bridge import config, memstat, tts

    def preload() -> None:                           # the CUDA DLLs alone, before any session: their own step
        config.add_cuda_dll_dirs()
        if hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
    apply_variant(args.variant, ort, config)
    out = run(args.variant, args.runs, tts._ResidentKokoro(), memstat.sample, config.kokoro_voice(), census,
              None if cpu else preload)
    # CUDA's module loading as this process saw it (unset: the driver's default), so a run under LAZY or EAGER says so
    out["cuda_module_loading"] = os.environ.get("CUDA_MODULE_LOADING")
    print(json.dumps(out))
    want = "cpu" if cpu else "gpu"
    return 0 if out.get("device") == want and not out.get("unavailable") else 1


if __name__ == "__main__":
    sys.exit(main())
