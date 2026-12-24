"""One of his kept turns through the second pass, end to end, without a live server.

    python scripts/second_pass_smoke.py --set <sessions>/<session>.turn-audio --python <a Python with torch> [--turn ID]

Starts the second pass as the server does, with the real model on the CPU, hands it the turn as the server does, waits
for its row, and stops it. The log goes to a scratch folder removed at the end; his recording is only read. Prints one
JSON object with no words of his in it: how long the model took to load and the turn to read, what the worker held in
memory, and whether the row was written and the worker ended. Exit 1 when any of it did not happen.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import wave
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SESSION = "smoke"


def pick(folder: str, turn: int | None) -> tuple[int, str, float]:
    """(id, path, seconds) of the turn named, or the newest one between 2 and 10 seconds long."""
    ids = sorted((int(f[:-4]) for f in os.listdir(folder) if f.endswith(".wav") and f[:-4].isdigit()), reverse=True)
    for i in ids if turn is None else [turn]:
        path = os.path.join(folder, f"{i}.wav")
        if not os.path.exists(path):
            break
        with wave.open(path, "rb") as w:
            secs = w.getnframes() / w.getframerate()
        if turn is not None or 2 <= secs <= 10:
            return i, path, secs
    raise SystemExit("no such kept turn")


def family(pid: int) -> list:
    """The worker and its children: on Windows a venv's python is a launcher with the real one under it."""
    import psutil
    try:
        top = psutil.Process(pid)
        return [top, *top.children(recursive=True)]
    except psutil.NoSuchProcess:
        return []


def held_mb(pid: int) -> int:
    """What the worker and its children hold in RAM."""
    import psutil
    try:
        return round(sum(p.memory_info().rss for p in family(pid)) / 2**20)
    except psutil.NoSuchProcess:
        return 0


async def until(done, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if done():
            return True
        await asyncio.sleep(0.1)
    return bool(done())


async def smoke(turn: int, wav: str, secs: float) -> dict[str, Any]:
    from command_bridge import config, second_pass, server
    state = server.TunnelState(SESSION, token=None)
    app: Any = {"port": 1, "state": state}
    log = os.path.join(config.session_dir(), SESSION + second_pass.LOG)
    out: dict[str, Any] = {"turn": turn, "audio_s": round(secs, 2), "ok": False}
    t0 = time.monotonic()
    await server._start_second_pass(app)
    listener = state.hub.second_pass
    if listener is None:
        return {**out, "error": state.errors.get("second_pass")}
    try:
        await until(lambda: listener.ready or listener.off, config.SECOND_PASS_LOAD_S + 10)
        out["load_s"] = round(time.monotonic() - t0, 1)
        if not listener.ready:
            out["error"] = state.errors.get("second_pass") or "the worker never loaded"
            return out
        out["loaded_mb"] = held_mb(listener.proc.pid)
        # Made-up readings: what parakeet heard is not needed to see the path through, and the row is thrown away.
        server._second_pass(state, {"id": turn, "text": "made up"}, wav, time.monotonic(), None, "made up", 0.0, secs)
        wrote = await until(lambda: os.path.exists(log) or listener.off, config.SECOND_PASS_DECODE_S + 10)
        out["read_mb"] = held_mb(listener.proc.pid)
        if not wrote or not os.path.exists(log):
            out["error"] = state.errors.get("second_pass") or "no row was written"
            return out
        await until(lambda: open(log, encoding="utf-8").read().endswith("\n"), 5)
        with open(log, encoding="utf-8") as fh:
            row = json.loads(fh.read())
        out.update({k: row.get(k) for k in ("decode_s", "close_to_second_s", "in_time", "guard", "error")},
                   heard_words=len((row.get("second") or "").split()))
    finally:
        was = family(listener.proc.pid) if listener.proc is not None else []
        await server._stop_second_pass(app)
        out["worker_ended"] = await until(lambda: not any(p.is_running() for p in was), 3)
    out["ok"] = not out.get("error") and out["heard_words"] > 0 and out["worker_ended"]
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--set", required=True, help="<sessions>/<session>.turn-audio, only read")
    ap.add_argument("--python", required=True, help="the Python with torch and transformers")
    ap.add_argument("--turn", type=int)
    a = ap.parse_args(argv)
    turn, wav, secs = pick(a.set, a.turn)
    with tempfile.TemporaryDirectory(prefix="second-pass-smoke-") as scratch:
        os.environ.update(COMMAND_BRIDGE_DIR=scratch, COMMAND_BRIDGE_ENV_FILE=os.path.join(scratch, "none.env"),
                          COMMAND_BRIDGE_SECOND_PASS="shadow", COMMAND_BRIDGE_SECOND_PASS_PYTHON=a.python,
                          COMMAND_BRIDGE_SECOND_PASS_DEVICE="cpu")
        out = asyncio.run(smoke(turn, os.path.abspath(wav), secs))
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
