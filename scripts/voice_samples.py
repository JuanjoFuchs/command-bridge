#!/usr/bin/env python
"""The same sentence in several voices, as WAVs to pick one by ear, each heard back by a recognizer.

    python scripts/voice_samples.py --out <dir> [--voices em_alex,ef_dora,em_santa] [--lang es] [--text "..."]
                                    [--speed 1.0] [--asr parakeet-v3-int8 | --no-asr]

Kokoro on the CPU (never the GPU, which holds his live voice), each voice through tts.synthesize exactly as a `say`
in that voice would be, so the language follows the voice and the Spanish reading is the one he would hear. Each WAV
goes to --out as <voice>.wav; then the recognizer (asr_ab's engines, CPU) hears each one back, so a sample whose words
do not come back is flagged before he listens. One JSON line per voice: the file, its length, the synthesis time, the
text handed to the engine and what was heard. A model load: it takes a slot.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_TEXT = "Hola, soy tu agente. En el jardín hay 12 macetas, y a las 8 riego las tomateras."
DEFAULT_VOICES = ("em_alex", "ef_dora", "em_santa")
SR_ASR = 16000


def to_16k(pcm: bytes, rate: int):
    """16-bit PCM at `rate` as float32 samples at 16 kHz, the recognizers' rate (linear interpolation)."""
    import numpy as np
    x = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768.0
    if rate == SR_ASR or x.size == 0:
        return x
    n = int(round(x.size * SR_ASR / rate))
    return np.interp(np.linspace(0, x.size - 1, n), np.arange(x.size), x).astype(np.float32)


def samples(voices: list[str], text: str, out: str, speed: float,
            synth: Callable[[str, str, float], tuple[bytes, int]], write: Callable[[str, bytes, int], Any],
            hear: Callable[[Any], str] | None, spoken: Callable[[str, str], str]) -> list[dict[str, Any]]:
    """One row per voice; synthesis, writing and hearing are handed in, so this runs with stand-ins in a test."""
    os.makedirs(out, exist_ok=True)
    rows = []
    for v in voices:
        t0 = time.perf_counter()
        pcm, rate = synth(text, v, speed)
        took = round(time.perf_counter() - t0, 2)
        path = os.path.join(out, f"{v}.wav")
        write(path, pcm, rate)
        row = {"voice": v, "wav": path, "seconds": round(len(pcm) / 2 / rate, 2), "synth_s": took,
               "handed": spoken(text, v)}
        if hear is not None:
            row["heard"] = " ".join((hear(to_16k(pcm, rate)) or "").split())
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--voices", default=",".join(DEFAULT_VOICES))
    ap.add_argument("--text", default=DEFAULT_TEXT)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--asr", default="parakeet-v3-int8", help="an asr_ab engine, on the CPU")
    ap.add_argument("--no-asr", action="store_true")
    a = ap.parse_args(argv)
    os.environ["COMMAND_BRIDGE_TTS"] = "kokoro"
    os.environ["COMMAND_BRIDGE_TTS_PROVIDER"] = "cpu"         # never the GPU: it holds his live voice
    # and a thread cap, so the voice gets an explicit CPU session even on a build where provider cpu with no cap let
    # kokoro_onnx pick TensorRT and CUDA itself (a samples run once went to the GPU that way)
    if int(os.environ.get("COMMAND_BRIDGE_TTS_THREADS") or 0) <= 0:
        os.environ["COMMAND_BRIDGE_TTS_THREADS"] = "4"
    sys.path.insert(0, ROOT)
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    from command_bridge import config, speech, tts
    hear = None
    if not a.no_asr:
        import asr_ab
        if a.asr not in asr_ab.ENGINES:
            raise SystemExit(f"unknown engine {a.asr}: one of {', '.join(asr_ab.ENGINES)}")
        hear = asr_ab.ENGINES[a.asr]("cpu")
    rows = samples([v.strip() for v in a.voices.split(",") if v.strip()], a.text, a.out, a.speed,
                   lambda t, v, s: tts.synthesize(t, voice=v, speed=s, backend="kokoro"),
                   tts.write_wav, hear, lambda t, v: speech.normalize_for_speech(t, config.speech_lang(v)))
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
