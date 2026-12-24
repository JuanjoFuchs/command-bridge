"""Check COMMAND_BRIDGE_FINAL_ASR=cohere-2b on his kept turns, outside the live server: the real FinalReader and nf4
worker, each turn's text against a reference reading, its decode time, and the GPU read every second.
`--engine cohere-nano` runs Nano's CPU worker the same way (`--turns all` for every kept turn).

    python scripts/final_2b_check.py --python <asr-cohere venv python> --sessions <sessions folder> \
        --turns 101,102,... --reference <sessions>/main.asr-ab/gpufit.nf4.jsonl [--ceiling-mib 7600]

Loads Cohere 2B on the GPU (about 2 GB): run it in a GPU window with the live server's GPU lent. Stops itself (the
worker, by its own pid) when nvidia-smi reads more than --ceiling-mib used. Prints one JSON row per turn and a summary;
his words stay on this machine, in this script's output only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import wave

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from command_bridge import config, final_asr  # noqa: E402


def smi() -> tuple[int, int] | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout.strip().split(",")
        return int(out[0]), int(out[1])
    except Exception:  # noqa: BLE001
        return None


def read_turn(folder: str, turn: str) -> np.ndarray:
    with wave.open(os.path.join(folder, f"{turn}.wav"), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0


async def run(a) -> int:
    folder = os.path.join(a.sessions, f"{a.session}.turn-audio")
    ref = {}
    if a.reference:
        for line in open(a.reference, encoding="utf-8"):
            if line.strip():
                r = json.loads(line)
                ref[str(r.get("id"))] = r.get("text")
    samples: list[tuple[float, int, int]] = []
    stop = threading.Event()
    reader = final_asr.FinalReader(final_asr.worker_argv(a.python, a.engine),
                                   fail=lambda why: print(json.dumps({"fail": why})), engine=a.engine)

    def watch() -> None:
        while not stop.is_set():
            got = smi()
            if got:
                samples.append((time.time(), *got))
                if got[0] > a.ceiling_mib and reader.proc is not None:
                    print(json.dumps({"stopped": "GPU memory over the ceiling", "used_mib": got[0]}), flush=True)
                    reader.proc.kill()
                    stop.set()
            time.sleep(1.0)
    threading.Thread(target=watch, daemon=True).start()
    t0 = time.monotonic()
    reader.start()
    while not (reader.ready or reader.off) and time.monotonic() - t0 < config.FINAL_2B_LOAD_S:
        await asyncio.sleep(0.2)
    if not reader.ready:
        print(json.dumps({"not_ready": reader.status()}), flush=True)
        stop.set()
        await reader.stop()
        return 1
    rows = []
    turns = (sorted((f[:-4] for f in os.listdir(folder) if f.endswith(".wav")), key=lambda s: int(s) if s.isdigit() else 0)
             if a.turns == "all" else a.turns.split(","))
    for turn in turns:
        x = read_turn(folder, turn.strip())
        t = time.monotonic()
        text, why = await reader.read(final_asr.pcm_b64(x), len(x) / 16000)
        row = {"turn": turn, "audio_s": round(len(x) / 16000, 2), "waited_s": round(time.monotonic() - t, 2),
               "decode_s": reader.last_decode_s, "fallback": why,
               "same_as_reference": (text == ref.get(turn)) if turn in ref and text is not None else None}
        rows.append(row)
        print(json.dumps(row), flush=True)
    stop.set()
    await reader.stop()
    used = [u for _, u, _ in samples] or [0]
    free = [f for _, _, f in samples] or [0]
    waited = sorted(r["waited_s"] for r in rows)
    print(json.dumps({"load_s": reader.load_s, **reader.load_phases, "turns": len(rows), "fallbacks": sum(1 for r in rows if r["fallback"]),
                      "same_as_reference": sum(1 for r in rows if r["same_as_reference"]),
                      "waited_median_s": waited[len(waited) // 2], "waited_max_s": waited[-1],
                      "peak_used_mib": max(used), "least_free_mib": min(free)}), flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", required=True)
    ap.add_argument("--sessions", required=True)
    ap.add_argument("--session", default="main")
    ap.add_argument("--turns", required=True, help="kept turn ids, comma-separated, or `all` for every kept turn")
    ap.add_argument("--engine", default="cohere-2b", choices=("cohere-2b", "cohere-nano"),
                    help="cohere-nano: Nano on the CPU, the worker a machine with no GPU runs (smi reads nothing there)")
    ap.add_argument("--reference", default="")
    ap.add_argument("--ceiling-mib", type=int, default=7600)
    return asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
