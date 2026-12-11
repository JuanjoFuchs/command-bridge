#!/usr/bin/env python
"""Does onnxruntime take the voice model's pool-shrink run option on this GPU? One tiny CUDA session, then gone.

    python scripts/kokoro_shrink_probe.py [--model PATH]

Builds a session with the voice's own CUDA options (config.KOKORO_CUDA_OPTIONS), runs it once plain and once with the
run option memory.enable_memory_arena_shrinkage = config.KOKORO_CUDA_SHRINK, frees the session, and prints one JSON
object: `verdict` accepted | refused | cpu_only | inconclusive, the provider the session really got, and the error.
`refused` is mizar's launch risk on 7c3ffc5 (a session with no GPU arena raises INVALID_ARGUMENT on every run):
tts._run_once drops the option then and speaks anyway, so `refused` means no shrink, not no voice. `inconclusive`:
the plain run failed too (the made-up inputs didn't fit the model), so the option was never what failed.

The model is the 8 MiB turn model by default (what the real check of KOKORO_CUDA_OPTIONS used), not the
300 MiB voice: the run option is per session, not per model. It loads on the GPU, so it is a model load: run it in a
quiet moment on the lead's go. It never touches a server.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import sys
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SHRINK_KEY = "memory.enable_memory_arena_shrinkage"
_DTYPES = {"tensor(float)": "float32", "tensor(float16)": "float16", "tensor(double)": "float64",
           "tensor(int64)": "int64", "tensor(int32)": "int32", "tensor(bool)": "bool"}


def feeds_for(inputs: list) -> dict[str, Any]:
    """Zeros for each input, every dynamic dimension 1, its own type."""
    import numpy as np
    out = {}
    for i in inputs:
        shape = [d if isinstance(d, int) and d > 0 else 1 for d in (i.shape or [])]
        out[i.name] = np.zeros(shape, dtype=_DTYPES.get(i.type, "float32"))
    return out


def probe(ort: Any, model: str, cuda_options: dict, shrink: str) -> dict[str, Any]:
    """The verdict. `ort` is onnxruntime (a test passes a fake)."""
    res: dict[str, Any] = {"model": os.path.basename(model), "cuda_options": cuda_options, "shrink": shrink,
                           "verdict": None, "provider": None, "error": None}
    sess = None
    try:
        sess = ort.InferenceSession(model, providers=[("CUDAExecutionProvider", dict(cuda_options)),
                                                      "CPUExecutionProvider"])
        res["provider"] = sess.get_providers()[0]
        if res["provider"] != "CUDAExecutionProvider":
            # ON THE CPU, THE OPTION IS NEVER TRIED (found on 7d428d6, reproduced on onnxruntime 1.24.4): a CPU session
            # has no GPU arena, so gpu:0 is refused there, and with the GPU near full a CUDA load that fell back would
            # read as the option refused. The GPU never got the session: that is the finding.
            res["verdict"] = "cpu_only"
            return res
        feeds = feeds_for(sess.get_inputs())
        try:
            sess.run(None, feeds)
        except Exception as exc:                 # noqa: BLE001 — the inputs, not the option
            res.update(verdict="inconclusive", error=f"plain run failed: {type(exc).__name__}: {str(exc)[:300]}")
            return res
        ro = ort.RunOptions()
        ro.add_run_config_entry(SHRINK_KEY, shrink)
        try:
            sess.run(None, feeds, ro)
        except Exception as exc:                 # noqa: BLE001 — what the voice would meet on its first run
            res.update(verdict="refused", error=f"{type(exc).__name__}: {str(exc)[:300]}")
            return res
        res["verdict"] = "accepted"
        return res
    except Exception as exc:                     # noqa: BLE001 — no session at all
        res.update(verdict="inconclusive", error=f"no session: {type(exc).__name__}: {str(exc)[:300]}")
        return res
    finally:
        del sess
        gc.collect()                             # the session's GPU memory goes back before we print


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--model", default=None)
    args = ap.parse_args(argv)
    from command_bridge import config
    config.add_cuda_dll_dirs()
    import onnxruntime as ort
    if hasattr(ort, "preload_dlls"):
        ort.preload_dlls()
    model = args.model or os.path.join(config.models_dir(), "smart-turn-v3.2-cpu.onnx")
    out = probe(ort, model, config.KOKORO_CUDA_OPTIONS, config.KOKORO_CUDA_SHRINK)
    print(json.dumps(out))
    return 0 if out["verdict"] in ("accepted", "refused", "cpu_only") else 1


if __name__ == "__main__":
    sys.exit(main())
