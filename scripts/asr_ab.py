#!/usr/bin/env python
"""Compare speech recognizer builds on his own recorded turns: word error and latency side by side, all local.

    python scripts/asr_ab.py compare --engines parakeet-fp32,parakeet-fp16 [--provider cuda] [--set DIR]
                                     [--ref FILE] [--out-dir DIR] [--limit N]
    python scripts/asr_ab.py score --ref FILE HYP.jsonl [HYP.jsonl ...]
    python scripts/asr_ab.py ref --set DIR [--out FILE] [--device cuda]       reference transcripts, Whisper turbo

HIS EVERYDAY TURNS: `--set <sessions>/<session>.turn-audio` reads the kept turn WAVs in place (each a regular clip by
turn id). Its references and results default to `<sessions>/<session>.asr-ab/`, and the tool refuses any output path
outside the session folder: magnus, "read in place, local only, nothing copied or sent anywhere,
no transcripts written outside CB own session folder". The reference model is read from the local cache only.

A set is a folder with `manifest.jsonl` ({id, set: regular|hard, dur}) and `audio/<id>.wav` (16 kHz mono 16-bit):
by default the 86 rehearsal clips (`scratch/asr-ab`, built by its build_set.py from single-run session
WAVs), with Whisper large-v3-turbo transcripts as the reference (`ref_turbo.jsonl`). An engine `parakeet-<prec>`
loads `<models>/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-<prec>/` exactly as command_bridge.asr does (sherpa-onnx
OfflineRecognizer, nemo_transducer, greedy, 4 threads) and decodes each whole clip after a warm-up, so its latency is
its decode time.

Per engine: word error (corpus-level: edits over reference words, after Whisper's English normalizer when
`transformers` imports, else lowercase and no punctuation; the output names which), on all, regular and hard clips,
how many hard clips came back empty, decode latency p50 / p90 / max in ms, real-time factor, load time, and the
GPU's used MiB before and after (nvidia-smi reads the whole GPU under WDDM, so the delta is the engine's only with
Command Bridge's GPU lent). Prints one JSON object; nothing leaves the machine.

Why: the server held 6,011 MiB of GPU, ~3,200 MiB of it the fp32 recognizer; the fp16 build would
halve its weights, and it ships only after this check on his turns goes to magnus (vela, from the call).
Promoted from scratch/asr-ab/bench.py and score.py, so the next model question starts from a tool.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
import wave
from collections.abc import Callable, Iterable
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = os.path.join(os.path.dirname(ROOT), "command-bridge")          # the checkout whose sessions and models these are
DEFAULT_SET = os.path.join(LIVE, "scratch", "asr-ab")
SR = 16000
THREADS = 4

Decode = Callable[[Any], str]


# ---- scoring (pure) ------------------------------------------------------------------------------------------------

def normalizer() -> tuple[Callable[[str], str], str]:
    """Whisper's English normalizer when it imports (the scores used it), else a plain one; and its name."""
    try:
        import logging
        logging.getLogger("transformers").setLevel(logging.ERROR)
        from transformers.models.whisper.english_normalizer import EnglishTextNormalizer
        n = EnglishTextNormalizer({})
        return n, "whisper_english"
    except Exception:                                   # noqa: BLE001 — any import failure falls back
        return (lambda s: re.sub(r"[^a-z0-9' ]", " ", s.lower())), "lowercase_no_punctuation"


def edits(a: list[str], b: list[str]) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, y in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y))
        prev = cur
    return prev[-1]


def wer(ref: dict, hyp: dict, ids: Iterable[str], norm: Callable[[str], str]) -> tuple[float | None, int]:
    """Corpus word error in percent over `ids`, and the reference word count. None when nothing to score."""
    e = n = 0
    for i in ids:
        r = norm(ref[i]["text"]).split()
        h = norm((hyp.get(i) or {}).get("text") or "").split()
        e += edits(r, h)
        n += len(r)
    return (round(100 * e / n, 2) if n else None), n


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def score(manifest: dict, ref: dict, hyp: dict, norm: Callable[[str], str]) -> dict[str, Any]:
    ids = [i for i in manifest if i in ref]
    reg = [i for i in ids if manifest[i].get("set") == "regular"]
    hard = [i for i in ids if manifest[i].get("set") == "hard"]
    out: dict[str, Any] = {}
    for name, part in (("all", ids), ("regular", reg), ("hard", hard)):
        w, n = wer(ref, hyp, part, norm)
        out[f"wer_{name}"] = w
        out[f"ref_words_{name}"] = n
    out["hard_empty"] = sum(1 for i in hard if not norm((hyp.get(i) or {}).get("text") or "").strip())
    out["hard_clips"] = len(hard)
    lat = [hyp[i]["latency_s"] for i in ids if i in hyp and "latency_s" in hyp[i]]
    if lat:
        audio = sum(manifest[i].get("dur") or 0 for i in ids if i in hyp)
        p50, p90 = pct(lat, .5) or 0.0, pct(lat, .9) or 0.0
        out.update({"latency_ms_p50": round(p50 * 1000), "latency_ms_p90": round(p90 * 1000),
                    "latency_ms_max": round(max(lat) * 1000), "rtf": round(sum(lat) / audio, 4) if audio else None})
    return out


# ---- decoding -------------------------------------------------------------------------------------------------------

def read_wav(path: str):
    import numpy as np
    with wave.open(path) as w:
        if w.getframerate() != SR or w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError(f"{path}: want {SR} Hz 16-bit mono")
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768.0


def is_turn_audio(set_dir: str) -> bool:
    """A session's kept turn audio (`<sessions>/<session>.turn-audio/<turn id>.wav`), read in place."""
    return os.path.basename(os.path.normpath(set_dir)).endswith(".turn-audio")


def work_dir(set_dir: str) -> str:
    """Where a turn-audio set's references and results go: `<sessions>/<session>.asr-ab/`, beside it in the session
    folder (magnus: "no transcripts written outside CB own session folder")."""
    d = os.path.normpath(set_dir)
    return d[: -len(".turn-audio")] + ".asr-ab"


def check_inside(set_dir: str, *paths: str | None) -> None:
    """Refuse to write anything derived from his turns outside the session folder that holds them."""
    if not is_turn_audio(set_dir):
        return
    root = os.path.normcase(os.path.abspath(os.path.dirname(os.path.normpath(set_dir))))
    for p in paths:
        if p and not os.path.normcase(os.path.abspath(p)).startswith(root + os.sep):
            raise SystemExit(f"{p} is outside {root}: results from his turns stay in the session folder")


def load_set(set_dir: str, limit: int = 0) -> tuple[dict, dict]:
    """{id: manifest row}, {id: samples}. A turn-audio folder is read in place, each WAV a regular clip by turn id."""
    if is_turn_audio(set_dir):
        names = sorted((f for f in os.listdir(set_dir) if f.endswith(".wav")),
                       key=lambda f: (int(f[:-4]) if f[:-4].isdigit() else 0, f))
        names = names[:limit] if limit else names
        audio = {f[:-4]: read_wav(os.path.join(set_dir, f)) for f in names}
        return {i: {"id": i, "set": "regular", "dur": round(x.size / SR, 2)} for i, x in audio.items()}, audio
    with open(os.path.join(set_dir, "manifest.jsonl"), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    rows = rows[:limit] if limit else rows
    return ({r["id"]: r for r in rows},
            {r["id"]: read_wav(os.path.join(set_dir, "audio", r["id"] + ".wav")) for r in rows})


REF_MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
"""The reference recognizer, as (scratch/asr-ab/ref.py): faster-whisper, beam 5, no VAD so soft
speech is not dropped, from the local Hugging Face cache only."""


def whisper(model: str, device: str) -> Decode:
    os.environ["HF_HUB_OFFLINE"] = "1"                 # local only: never fetch a model for his audio
    if device == "cuda":
        for b in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
            os.add_dll_directory(b)
            os.environ["PATH"] = b + os.pathsep + os.environ["PATH"]
    from faster_whisper import WhisperModel
    m = WhisperModel(model, device=device, compute_type="float16" if device == "cuda" else "int8", cpu_threads=THREADS)

    def decode(x) -> str:
        segs, _ = m.transcribe(x, language="en", beam_size=5, temperature=0.0, vad_filter=False,
                               condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segs)
    return decode


def build_ref(audio: dict, out: str, decode: Decode) -> dict[str, int]:
    """Reference text per clip, one flushed line each; ids already in `out` are skipped, so a stop resumes."""
    done: set[str] = set()
    if os.path.exists(out):
        with open(out, encoding="utf-8") as f:
            done = {json.loads(line)["id"] for line in f if line.strip()}
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    wrote = 0
    with open(out, "a", encoding="utf-8") as f:
        for i, x in audio.items():
            if i in done:
                continue
            f.write(json.dumps({"id": i, "text": " ".join((decode(x) or "").split())}) + "\n")
            f.flush()
            wrote += 1
    return {"written": wrote, "skipped": len(done & set(audio))}


def run(manifest: dict, audio: dict, decode: Decode) -> dict[str, dict]:
    """Decode every clip after one unscored warm-up; {id: {text, latency_s, dur}}."""
    if not audio:
        return {}
    decode(next(iter(audio.values())))
    out = {}
    for i, x in audio.items():
        t0 = time.perf_counter()
        text = decode(x)
        out[i] = {"text": " ".join((text or "").split()), "latency_s": round(time.perf_counter() - t0, 4),
                  "dur": manifest[i].get("dur")}
    return out


def models_dir() -> str:
    return os.environ.get("COMMAND_BRIDGE_MODELS_DIR") or os.path.join(LIVE, "models")


def parakeet(prec: str, provider: str) -> Decode:
    """parakeet-tdt-0.6b-v2 at a precision, loaded as command_bridge.asr loads it."""
    import sherpa_onnx
    if provider == "cuda":
        for b in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
            os.add_dll_directory(b)
            os.environ["PATH"] = b + os.pathsep + os.environ["PATH"]
    d = os.path.join(models_dir(), f"sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-{prec}")
    enc, dec, join = (os.path.join(d, f"{k}.{prec}.onnx") for k in ("encoder", "decoder", "joiner"))
    tokens = os.path.join(d, "tokens.txt")
    missing = [p for p in (enc, dec, join, tokens) if not os.path.exists(p)]
    if missing:
        raise SystemExit(f"parakeet-{prec}: missing {missing[0]} (not downloaded)")
    rec = sherpa_onnx.OfflineRecognizer.from_transducer(encoder=enc, decoder=dec, joiner=join, tokens=tokens,
                                                        num_threads=THREADS, model_type="nemo_transducer",
                                                        provider=provider)

    def decode(x) -> str:
        s = rec.create_stream()
        s.accept_waveform(SR, x)
        rec.decode_stream(s)
        return s.result.text
    return decode


ENGINES: dict[str, Callable[[str], Decode]] = {
    f"parakeet-{p}": (lambda prov, p=p: parakeet(p, prov)) for p in ("fp32", "fp16", "int8")}


def gpu_used_mib() -> int | None:
    try:
        q = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10, check=False).stdout
        return int(q.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def compare(engines: list[str], set_dir: str, ref_path: str, out_dir: str | None, provider: str, limit: int,
            make: dict[str, Callable[[str], Decode]] | None = None, gpu: Callable[[], int | None] = gpu_used_mib,
            ) -> dict[str, Any]:
    make = make or ENGINES
    unknown = [e for e in engines if e not in make]
    if unknown:
        raise SystemExit(f"unknown engine {unknown[0]}: one of {', '.join(make)}")
    check_inside(set_dir, out_dir)
    manifest, audio = load_set(set_dir, limit)
    with open(ref_path, encoding="utf-8") as f:
        ref = {r["id"]: r for r in (json.loads(line) for line in f if line.strip())}
    norm, norm_name = normalizer()
    rows = []
    for e in engines:                      # one at a time, each loaded after the last is let go
        g0, t0 = gpu(), time.perf_counter()
        dec = make[e](provider)
        load_s = time.perf_counter() - t0
        hyp = run(manifest, audio, dec)
        g1 = gpu()
        del dec
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            with open(os.path.join(out_dir, f"{e}.{provider}.jsonl"), "w", encoding="utf-8") as f:
                for i, h in hyp.items():
                    f.write(json.dumps({"id": i, **h}) + "\n")
        rows.append({"engine": e, "provider": provider, "load_s": round(load_s, 2), "clips": len(hyp),
                     "gpu_used_mib_before": g0, "gpu_used_mib_after": g1,
                     "gpu_delta_mib": g1 - g0 if g0 is not None and g1 is not None else None,
                     **score(manifest, ref, hyp, norm)})
    return {"set": set_dir, "reference": os.path.basename(ref_path), "normalizer": norm_name, "engines": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("--engines", required=True, help="comma-separated: " + ", ".join(ENGINES))
    c.add_argument("--provider", default="cpu", choices=("cpu", "cuda"))
    c.add_argument("--set", default=DEFAULT_SET, help="a set folder, or <sessions>/<session>.turn-audio read in place")
    c.add_argument("--ref", default=None, help="default: <set>/ref_turbo.jsonl, or <session>.asr-ab/ref_turbo.jsonl")
    c.add_argument("--out-dir", default=None, help="write each engine's per-clip text and latency here "
                                                    "(a turn-audio set: default <session>.asr-ab/, never outside)")
    c.add_argument("--limit", type=int, default=0, help="the first N clips only (a smoke run)")
    r = sub.add_parser("ref", help="write reference transcripts (Whisper turbo) for a set")
    r.add_argument("--set", required=True)
    r.add_argument("--out", default=None, help="default: <set>/ref_turbo.jsonl, or <session>.asr-ab/ref_turbo.jsonl")
    r.add_argument("--device", default="cuda", choices=("cpu", "cuda"))
    r.add_argument("--model", default=REF_MODEL)
    s = sub.add_parser("score")
    s.add_argument("--ref", required=True)
    s.add_argument("--set", default=DEFAULT_SET)
    s.add_argument("hyps", nargs="+")
    args = ap.parse_args(argv)
    turns = is_turn_audio(args.set)
    default_ref = os.path.join(work_dir(args.set) if turns else args.set, "ref_turbo.jsonl")
    if args.cmd == "ref":
        out_path = args.out or default_ref
        check_inside(args.set, out_path)
        _, audio = load_set(args.set)
        out = {"ref": out_path, **build_ref(audio, out_path, whisper(args.model, args.device))}
    elif args.cmd == "compare":
        out_dir = args.out_dir or (work_dir(args.set) if turns else None)
        out = compare([e.strip() for e in args.engines.split(",") if e.strip()], args.set,
                      args.ref or default_ref, out_dir, args.provider, args.limit)
    else:
        manifest, _ = load_set(args.set)
        with open(args.ref, encoding="utf-8") as f:
            ref = {r["id"]: r for r in (json.loads(line) for line in f if line.strip())}
        norm, norm_name = normalizer()
        rows = []
        for p in args.hyps:
            with open(p, encoding="utf-8") as f:
                hyp = {r["id"]: r for r in (json.loads(line) for line in f if line.strip())}
            rows.append({"file": os.path.basename(p), **score(manifest, ref, hyp, norm)})
        out = {"normalizer": norm_name, "files": rows}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
