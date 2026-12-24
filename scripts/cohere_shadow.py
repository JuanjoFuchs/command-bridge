"""Shadow his live turns through Cohere Transcribe Nano, after the fact, without touching the server.

    <cohere venv>/python scripts/cohere_shadow.py [--since 07:00 | 2026-01-01T07:00] [--lane <lane>]
        [--device auto|cpu|cuda] [--out <jsonl>] [--limit 60] [--once]

The question: would Cohere have caught the words parakeet gets wrong, seen live, without integrating it into the
server. So this is a READ-ONLY side process: it polls `command-bridge turns`, and for each new turn of his reads that
turn's own kept audio (`sessions/<session>.turn-audio/<turn id>.wav`, the samples parakeet itself decoded, which the
server keeps for each of his turns), runs Cohere Nano on it, and appends {turn, wall, parakeet, cohere, diff} to
`sessions/cohere-shadow.jsonl`. It never writes to the server, its config or its logs. Everything stays on this machine
(weights load offline). The server drops its rows as they pass the days his audio is kept (second_pass.prune), by the
file's name, so `--out` takes only a `cohere-shadow*.jsonl` in the sessions folder.

WHY THE KEPT AUDIO, NOT THE SESSION WAV. The first version cut each turn out of `sessions/<session>.wav` by its
segmenter-clock span, after finding the WAV's start on that clock by aligning energy envelopes, with 0.15 s of air each
side. Some of the differences were that cut's own doing: Cohere heard the first words of his
next turn when it started close behind, or missed a first word when the estimate ran late. The kept file is exactly the
audio parakeet heard, so both models now decode the same samples and a difference is the models'. A turn with no kept
file (turn audio off, a guest's turn, older than its 14 days) is logged as `no_kept_audio`, never cut from elsewhere.

Runs at below-normal priority, one clip at a time. `--device auto` uses the GPU only if nvidia-smi reports enough free
memory; the live voice (parakeet, kokoro) shares that 8 GB card and must never lose an allocation to this. A rescore
over past days: `--since 2026-01-01T07:00 --limit 2000 --out cohere-shadow-2.jsonl --once`.
Stop it: `Stop-Process -Id (Get-Content sessions/cohere-shadow.pid)`.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as _dt
import difflib
import json
import os
import re
import subprocess
import sys
import time
import wave
from typing import Any

import numpy as np

CB_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CB_ROOT)
from command_bridge import config as cb_config  # noqa: E402

SESSIONS = cb_config.session_dir()
"""The configured sessions folder (COMMAND_BRIDGE_DIR, else the one the server uses)."""
SR = 16000
MODEL = "CohereLabs/cohere-transcribe-2.0-nano"
GPU_FREE_MIB_NEEDED = 3000    # Nano is ~1.2 GB; leave the live voice its headroom


# ---------------------------------------------------------------- pure
def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower().replace("’", "'"))


def word_diff(parakeet: str, cohere: str) -> list[dict[str, str]]:
    """PURE. The word-level differences, each {op, parakeet, cohere}; equal runs are left out."""
    p, c = words(parakeet), words(cohere)
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=p, b=c, autojunk=False).get_opcodes():
        if op != "equal":
            out.append({"op": op, "parakeet": " ".join(p[i1:i2]), "cohere": " ".join(c[j1:j2])})
    return out


def similarity(a: str, b: str) -> float:
    return round(difflib.SequenceMatcher(a=words(a), b=words(b), autojunk=False).ratio(), 3)


def is_spoken(t: dict[str, Any]) -> bool:
    """A typed turn carries epoch seconds as t_start and no audio."""
    ts, te = t.get("t_start"), t.get("t_end")
    return (isinstance(ts, (int, float)) and isinstance(te, (int, float)) and te - ts >= 0.3 and ts < 1e8
            and t.get("reason") != "typed")


def parse_since(text: str | None, now: _dt.datetime) -> _dt.datetime:
    """PURE. `HH:MM` is today; `YYYY-MM-DDTHH:MM` a given moment (a rescore over past days); None is now."""
    if not text:
        return now
    if "T" in text or "-" in text:
        moment = _dt.datetime.fromisoformat(text)
        return moment if moment.tzinfo else moment.astimezone()
    return _dt.datetime.combine(now.date(), _dt.time.fromisoformat(text)).astimezone()


# ---------------------------------------------------------------- the kept audio (read-only)
def kept_audio_path(sessions: str, session: str, turn_id: int) -> str:
    return os.path.join(sessions, f"{session}.turn-audio", f"{turn_id}.wav")


def kept_audio(sessions: str, session: str, turn_id: int) -> np.ndarray | None:
    """The samples parakeet decoded for this turn, from the server's kept turn audio, as float32 in [-1, 1]. None when
    there is no such file, or it is not the 16 kHz mono 16-bit the server writes."""
    path = kept_audio_path(sessions, session, turn_id)
    try:
        with wave.open(path, "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != SR:
                return None
            raw = w.readframes(w.getnframes())
    except (OSError, wave.Error, EOFError):
        return None
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


# ---------------------------------------------------------------- the CLI (read-only)
def turns(args: list[str]) -> list[dict[str, Any]]:
    py = os.path.join(CB_ROOT, "venv", "Scripts", "python.exe")
    cmd = ([py, os.path.join(CB_ROOT, "bin", "command-bridge-run.py"), "turns", *args] if os.name == "nt"
           else ["command-bridge", "turns", *args])     # off Windows, the installed CLI on PATH
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise RuntimeError(f"turns exited {r.returncode}: {r.stderr[:300]}")
    return json.loads(r.stdout).get("turns", [])


# ---------------------------------------------------------------- the model
def below_normal() -> None:
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)   # BELOW_NORMAL_PRIORITY_CLASS
    else:
        os.nice(10)             # his live parakeet shares this CPU


def gpu_free_mib() -> int:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return int(r.stdout.strip().splitlines()[0])
    except Exception:
        return 0


def load_cohere(device: str, threads: int):
    """asr_ab.py's `cohere()` loader, weights from the local cache only."""
    os.environ["HF_HUB_OFFLINE"] = "1"
    import torch  # type: ignore[import-not-found]  # cohere venv only
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor  # type: ignore[import-not-found]  # cohere venv only
    torch.set_num_threads(threads)
    proc = AutoProcessor.from_pretrained(MODEL)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        MODEL, dtype=torch.bfloat16 if device == "cuda" else torch.float32).to(device).eval()

    def decode(x: np.ndarray) -> str:
        inputs = proc.apply_transcription_request(x, language="en").to(device, dtype=model.dtype)
        with torch.inference_mode():
            out = model.generate(**inputs)
        return proc.decode(out, skip_special_tokens=True, audio_chunk_index=inputs.get("audio_chunk_index"))[0]
    return decode


# ---------------------------------------------------------------- the loop
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--lane", default=os.environ.get("COMMAND_BRIDGE_WAKE_NAME") or "claude")
    ap.add_argument("--since", default=None,
                    help="HH:MM today, or YYYY-MM-DDTHH:MM: backfill his turns from then (default: only new ones)")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda"])
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--limit", type=int, default=60, help="how many recent turns each poll reads (a rescore: more)")
    ap.add_argument("--sessions", default=SESSIONS)
    ap.add_argument("--out", default="cohere-shadow.jsonl", help="a cohere-shadow*.jsonl in the sessions folder")
    ap.add_argument("--once", action="store_true", help="process what is there, then exit")
    a = ap.parse_args(argv)

    out = os.path.join(a.sessions, a.out)
    folder, name = os.path.split(os.path.abspath(out))
    if folder != os.path.abspath(a.sessions) or not (name.startswith("cohere-shadow") and name.endswith(".jsonl")):
        ap.error("--out: his words expire by the file's name, so it must be a cohere-shadow*.jsonl in the sessions folder")
    below_normal()
    if not a.once:       # its OWN pid: a venv's python.exe is a launcher, so Start-Process returns the wrong one
        with open(os.path.join(a.sessions, "cohere-shadow.pid"), "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))

    def log(rec: dict[str, Any]) -> None:
        rec = {"logged": _dt.datetime.now().astimezone().isoformat(timespec="seconds"), **rec}
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    done: set[int] = set()
    if os.path.exists(out):
        with open(out, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r.get("turn"), int):
                    done.add(r["turn"])

    device = a.device
    if device == "auto":
        device = "cuda" if gpu_free_mib() >= GPU_FREE_MIB_NEEDED else "cpu"
    t0 = time.time()
    decode = load_cohere(device, a.threads)
    log({"event": "started", "pid": os.getpid(), "device": device, "model": MODEL, "source": "kept turn audio",
         "load_s": round(time.time() - t0, 1), "since": a.since})
    since = parse_since(a.since, _dt.datetime.now().astimezone())

    while True:
        try:
            pending = []
            for t in turns(["--lane", a.lane, "--full", "--limit", str(a.limit)]):
                if t.get("from") != "him" or t.get("id") in done or not is_spoken(t):
                    continue
                try:
                    wall = _dt.datetime.fromisoformat(t["wall"])
                except (KeyError, ValueError):
                    continue
                if wall >= since:
                    pending.append(t)
            for t in sorted(pending, key=lambda t: t["id"]):
                x = kept_audio(a.sessions, a.session, t["id"])
                if x is None:
                    log({"turn": t["id"], "wall": t.get("wall"), "parakeet": t.get("text"), "error": "no_kept_audio",
                         "detail": f"no 16 kHz mono file at {kept_audio_path(a.sessions, a.session, t['id'])}"})
                    done.add(t["id"])
                    continue
                t1 = time.time()
                text = decode(x).strip()
                log({"turn": t["id"], "wall": t.get("wall"), "parakeet": t.get("text"), "cohere": text,
                     "diff": word_diff(t.get("text", ""), text), "similarity": similarity(t.get("text", ""), text),
                     "audio_s": round(len(x) / SR, 2), "decode_s": round(time.time() - t1, 2), "device": device,
                     "source": "kept"})
                done.add(t["id"])
        except Exception as exc:          # a bad poll is logged, never the end of the shadow
            log({"event": "error", "error": f"{type(exc).__name__}: {exc}"[:400]})
        if a.once:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
