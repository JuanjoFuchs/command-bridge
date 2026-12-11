"""What he waits while a stalled decode recovers: the CPU int8 recognizer's load, and its decode of a turn.

The stall watchdog (server._transcribe_turn) moves a hung turn to a fresh recognizer on the CPU int8 model and
decodes it again there (vela: "Measure the CPU int8 decode time on a 10 s turn ... so we know what he waits
during recovery"). This builds that recognizer the way `_recovery_recognizer` does and times it on the model's own
test clip (not his voice), repeated to `--seconds`. Out of process, no server.

    python scripts/asr_recovery_bench.py [--seconds 10] [--runs 3]
    (COMMAND_BRIDGE_MODELS_DIR=<the CB models folder> from a worktree)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import wave

import numpy as np


def clip(seconds: float) -> np.ndarray:
    from command_bridge import config
    path = os.path.join(config.models_dir(), "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8", "test_wavs", "0.wav")
    with wave.open(path, "rb") as w:
        if w.getframerate() != config.TARGET_SR or w.getsampwidth() != 2:
            raise SystemExit(f"{path}: want {config.TARGET_SR} Hz 16-bit")
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    n = int(seconds * config.TARGET_SR)
    return np.tile(x, n // x.size + 1)[:n]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--runs", type=int, default=3)
    args = ap.parse_args()
    from command_bridge import asr, config
    samples = clip(args.seconds)
    rec = asr.Recognizer(engine="parakeet")
    rec._provider_override = "cpu"                       # (as _recovery_recognizer: the CPU int8 model)
    rec._provider_why = "bench"
    t0 = time.perf_counter()
    rec._ensure_parakeet()
    load_s = time.perf_counter() - t0
    decodes, text = [], ""
    for _ in range(args.runs):
        t0 = time.perf_counter()
        text = rec.transcribe(samples)
        decodes.append(round(time.perf_counter() - t0, 2))
    print(json.dumps({"audio_s": args.seconds, "provider": rec.provider_effective, "threads": config.asr_threads(),
                      "load_s": round(load_s, 2), "decode_s": decodes, "words": len(text.split())}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
