"""The second pass's worker (second_pass.py): Cohere Transcribe Nano in a process of its own.

Run by path with a Python that has torch and transformers, so it imports nothing from this package. One JSON line when
the model is up ({"ready": true, ...}), then for each {"id", "wav"} line on stdin one {"id", "text", "decode_s"} or
{"id", "error"} line on stdout. When stdin closes the server is gone, however it went, and this process ends at once,
in the middle of a load or a decode (`jobs`). Local only: the weights load offline and nothing is sent anywhere.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
import time
import wave

SR = 16000
MODEL = "CohereLabs/cohere-transcribe-2.0-nano"
MODELS = {"nano": MODEL, "2b": "CohereLabs/cohere-transcribe-2.0"}
"""`--model`: nano for the second pass (the default), 2b for the final (final_asr.py, COMMAND_BRIDGE_FINAL_ASR)."""


def read_wav(path: str):
    import numpy as np
    with wave.open(path, "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, SR):
            raise ValueError("not 16 kHz mono 16-bit")
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0


def read_pcm(b64: str):
    """A job's audio sent on stdin (final_asr.pcm_b64): 16-bit little-endian PCM at 16 kHz, base64. The final's
    turns come this way, so his voice is never written to disk for 2B."""
    import base64

    import numpy as np
    return np.frombuffer(base64.b64decode(b64), dtype="<i2").astype(np.float32) / 32768.0


def load(device: str, threads: int, model_id: str = MODEL, quant: str = "none", language: str | None = "en"):
    """`quant` nf4: 4-bit on the GPU through bitsandbytes (2B beside Kokoro on an 8 GB card: about 2.0 GB at its
    peak, its text nearly always the same as at full precision). `language` None: the model detects it."""
    os.environ["HF_HUB_OFFLINE"] = "1"
    t0 = time.monotonic()
    import torch  # type: ignore[import-not-found]  # the worker's own environment only
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor  # type: ignore[import-not-found]
    torch.set_num_threads(threads)
    imports_s = time.monotonic() - t0
    proc = AutoProcessor.from_pretrained(model_id)
    t1 = time.monotonic()
    if quant == "nf4":
        from transformers import BitsAndBytesConfig  # type: ignore[import-not-found]
        model = AutoModelForSpeechSeq2Seq.from_pretrained(
            model_id, device_map="cuda:0", use_kernels=False, dtype=torch.bfloat16,   # no hub kernels: offline
            quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                   bnb_4bit_compute_dtype=torch.bfloat16)).eval()
        device = "cuda"
    else:
        model = AutoModelForSpeechSeq2Seq.from_pretrained(
            model_id, dtype=torch.bfloat16 if device == "cuda" else torch.float32).to(device).eval()

    def decode(x) -> str:
        inputs = proc.apply_transcription_request(x, language=language).to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            out = model.generate(**inputs)
        return proc.decode(out, skip_special_tokens=True, audio_chunk_index=inputs.get("audio_chunk_index"))[0]
    # Where a slow start went, said in the ready line: the libraries' import, or the weights read and placed.
    decode.phases = {"imports_s": round(imports_s, 1), "weights_s": round(time.monotonic() - t1, 1)}  # type: ignore[attr-defined]
    return decode


def jobs() -> queue.SimpleQueue:
    """The jobs on stdin, read by a thread of their own that ends this process the moment stdin closes: a killed
    server says nothing else, and the main thread is busy for seconds at a time with a model in memory.

    The pipe is moved to a private descriptor first and stdin left empty. On Windows a thread waiting in a read of
    stdin holds that handle, and a native library loaded meanwhile (numpy, torch) asks about it and would hang."""
    pipe = os.fdopen(os.dup(0), encoding="utf-8")
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    waiting: queue.SimpleQueue = queue.SimpleQueue()

    def read() -> None:
        try:
            for line in pipe:
                waiting.put(line)
        finally:
            os._exit(0)
    threading.Thread(target=read, name="second-pass-stdin", daemon=True).start()
    return waiting


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--model", default="nano", choices=tuple(MODELS))
    ap.add_argument("--quant", default="none", choices=("none", "nf4"))
    ap.add_argument("--language", default="en", choices=("en", "auto"))
    ap.add_argument("--nice", type=int, default=0, help="lower this process's CPU priority by this much (POSIX)")
    a = ap.parse_args()
    if a.nice > 0 and hasattr(os, "nice"):
        os.nice(a.nice)          # the Nano final shares the CPU with his live preview and voice
    out, sys.stdout = sys.stdout, sys.stderr      # a library's own prints never reach the server's line reader

    def say(row: dict) -> None:
        out.write(json.dumps(row) + "\n")
        out.flush()

    waiting = jobs()
    t0 = time.monotonic()
    try:
        decode = load(a.device, a.threads, MODELS[a.model], a.quant, None if a.language == "auto" else "en")
    except Exception as exc:  # noqa: BLE001 — said to the server, which turns the shadow off
        say({"error": f"the model would not load: {type(exc).__name__}: {exc}"[:300]})
        return 1
    load_s = time.monotonic() - t0
    # One decode of a second of silence before ready: the first decode after a load is cold (kernels built, memory
    # placed) and can run past a short turn's 4 s limit, which would send the first turn to parakeet.
    import numpy as np
    t1 = time.monotonic()
    try:
        decode(np.zeros(16000, dtype=np.float32))
    except Exception as exc:  # noqa: BLE001 — a model that cannot decode silence is not ready
        say({"error": f"the model would not decode: {type(exc).__name__}: {exc}"[:300]})
        return 1
    say({"ready": True, "load_s": round(load_s, 1), **getattr(decode, "phases", {}),
         "warm_s": round(time.monotonic() - t1, 2),
         "device": "cuda" if a.quant == "nf4" else a.device, "model": a.model, "quant": a.quant})
    while True:
        job = json.loads(waiting.get())
        t0 = time.monotonic()
        try:
            text = (decode(read_pcm(job["pcm"]) if "pcm" in job else read_wav(job["wav"])) or "").strip()
            say({"id": job["id"], "text": text, "decode_s": round(time.monotonic() - t0, 2)})
        except Exception as exc:  # noqa: BLE001 — one bad turn is logged, never the end of the run
            say({"id": job["id"], "error": f"{type(exc).__name__}: {exc}"[:300]})


if __name__ == "__main__":
    sys.exit(main())
