#!/usr/bin/env python
"""Time the server's numpy paths under each OpenBLAS thread count, on made-up data, one fresh process per count.

    python scripts/blas_paths_bench.py [--counts default,4,1] [--repeat 200]

Why: command_bridge caps OpenBLAS's threads (BLAS_THREADS) because OpenBLAS reserves a 32 MB buffer per thread when
numpy loads. The cap is chosen as the lowest count with no server path slower by more than a few percent. The paths:
asr.rms and asr.resample_linear on a second of made-up audio, voiceprint.cosine on made-up embeddings, and
vision.dhash on a made-up 1920x1080 frame (its matrix product is the one BLAS call that can use threads). OpenBLAS
reads its thread count once, at numpy's load, so each count runs in its own interpreter with numpy loaded after the
variable is set. Prints one JSON object: per count, each path's median ms, and the 32 MB block count (Windows).

CPU work: run it in a quiet slot, below normal priority, so the times mean something.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = r"""
import json, os, statistics, sys, time
sys.path.insert(0, {root!r}); sys.path.insert(0, {scripts!r})
env_at_load = os.environ.get("OPENBLAS_NUM_THREADS")   # what OpenBLAS sees: read before command_bridge sets its cap
import numpy as np
from command_bridge import asr, voiceprint, vision
import kokoro_mem_probe as k
rng = np.random.default_rng(7)
audio = rng.standard_normal(48000).astype(np.float32) * 0.1          # a made-up second at 48 kHz
emb_a, emb_b = rng.standard_normal(192).astype(np.float32), rng.standard_normal(192).astype(np.float32)
w, h = 1920, 1080
frame = rng.integers(0, 255, w * h * 3, dtype=np.uint8).tobytes()      # a made-up frame
paths = {{"rms": lambda: asr.rms(audio), "resample_48k_16k": lambda: asr.resample_linear(audio, 48000, 16000),
          "voiceprint_cosine": lambda: voiceprint.cosine(emb_a, emb_b), "vision_dhash_1080p": lambda: vision.dhash(frame, (w, h))}}
out = {{}}
for name, fn in paths.items():
    reps = {repeat} if name != "vision_dhash_1080p" else max(5, {repeat} // 20)
    fn()
    ts = []
    for _ in range(reps):
        t = time.perf_counter(); fn(); ts.append((time.perf_counter() - t) * 1000)
    out[name] = round(statistics.median(ts), 4)
print(json.dumps({{"env": env_at_load, "median_ms": out,
                   "rw32_blocks": k.census()["rw32_blocks"]}}))
"""


def run_count(count: str, repeat: int) -> dict:
    """One fresh interpreter with OPENBLAS_NUM_THREADS set ("default": unset) before numpy loads."""
    env = {k: v for k, v in os.environ.items() if k != "OPENBLAS_NUM_THREADS"}
    if count != "default":
        env["OPENBLAS_NUM_THREADS"] = count
    code = CHILD.format(root=ROOT, scripts=os.path.join(ROOT, "scripts"), repeat=repeat)
    flags = 0x00004000 if os.name == "nt" else 0          # BELOW_NORMAL_PRIORITY_CLASS
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, creationflags=flags)
    if r.returncode != 0:
        return {"error": r.stderr.strip()[-300:]}
    return json.loads(r.stdout)


def slower_pct(base: dict, other: dict) -> dict:
    """Each path's change in median ms against the default count, in percent. PURE."""
    b, o = base.get("median_ms") or {}, other.get("median_ms") or {}
    return {k: round(100 * (o[k] - b[k]) / b[k], 1) for k in b if k in o and b[k]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--counts", default="default,4,1")
    ap.add_argument("--repeat", type=int, default=200)
    a = ap.parse_args(argv)
    runs = {c: run_count(c, a.repeat) for c in a.counts.split(",")}
    base = runs.get("default") or {}
    print(json.dumps({"runs": runs, "slower_pct_vs_default": {c: slower_pct(base, r) for c, r in runs.items()
                                                               if c != "default"}}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
