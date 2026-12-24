"""Cohere Transcribe 2B as the text of his turns (COMMAND_BRIDGE_FINAL_ASR=cohere-2b), behind a flag, off by default.

`cohere-nano` runs the same reader with Nano on the CPU instead (worker_argv), for a machine with no GPU; everything
below holds for it the same way, with 2B read as "the Cohere model".

2B in nf4 runs in a worker process of its own (second_pass_worker.py --model 2b --quant nf4, in the asr-cohere venv),
started at serve when the flag is on. `read` hands it one finished turn and waits at most `config.final_2b_timeout`;
whatever does not come back in time (late, an error, the worker loading or gone) is None with the reason, and the turn
takes parakeet's final instead (server._decode_turn), so a turn is never lost or empty because 2B was not there.
Parakeet stays on the CPU behind it, for the preview he picked (COMMAND_BRIDGE_PREVIEW_ASR) and for those fallbacks.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from collections.abc import Callable
from typing import Any

from . import config


class FinalText(str):
    """2B's text for a turn, carrying parakeet's final of the same turn (`parakeet`, None when it was not decoded in
    time) for the turn's readings."""

    parakeet: str | None

    def __new__(cls, text: str, parakeet: str | None = None) -> FinalText:
        it = super().__new__(cls, text)
        it.parakeet = parakeet
        return it


def pcm_b64(samples) -> str:
    """A turn's audio as the worker reads it on stdin: 16-bit little-endian PCM at 16 kHz, base64. Never a file."""
    import base64

    import numpy as np
    return base64.b64encode((np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767)
                            .astype("<i2").tobytes()).decode("ascii")


ENGINE_LABELS = {"cohere-2b": "cohere-2b-nf4", "cohere-nano": "cohere-nano-cpu"}
"""What status calls each Cohere final: the model and where it runs."""


def worker_argv(python: str, engine: str = "cohere-2b") -> list[str]:
    """The Cohere final's command line, on the shared worker script. `cohere-2b`: 2B in nf4 on the GPU, the language
    detected. `cohere-nano`: Nano on the CPU (config.FINAL_NANO_THREADS) in English, as it was measured on his turns
    (scripts/cohere_shadow.py); there is no GPU on the machine it is for."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "second_pass_worker.py")
    if engine == "cohere-nano":
        return [python, script, "--model", "nano", "--device", "cpu", "--threads", str(config.FINAL_NANO_THREADS),
                "--language", "en", "--nice", str(config.FINAL_NANO_NICE)]
    return [python, script, "--model", "2b", "--quant", "nf4", "--device", "cuda", "--language", "auto"]


class FinalReader:
    """The 2B worker and one turn at a time through it. Never raises into a turn."""

    def __init__(self, argv: list[str], fail: Callable[[str], None], engine: str = "cohere-2b") -> None:
        self.argv, self._fail, self.engine = argv, fail, engine
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        self.off: str | None = None             # why it is off for good (until a restart), or None
        self.load_s: float | None = None
        self.load_phases: dict = {}                   # the worker's own split of its start: imports, weights, warm-up
        self.last_decode_s: float | None = None
        self.fallbacks: dict[str, int] = {}
        self._jobs: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._next = 0

    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def fell_back(self, why: str) -> None:
        self.fallbacks[why] = self.fallbacks.get(why, 0) + 1

    async def read(self, pcm: str, audio_s: float) -> tuple[str | None, str | None]:
        """2B's text for the turn in `pcm` (pcm_b64), or (None, why): `off`, `loading`, `late`, `error`, `blank`.

        A LATE TURN IS DROPPED, NOT DECODED LATER: its future is cancelled, and the worker loop skips a job whose
        future is done before sending it. Otherwise every turn after a slow one would queue behind it and fall back
        in a cascade. A job already in the worker when it went late finishes there and is ignored."""
        if self.off:
            return None, "off"
        if not self.ready:
            return None, "loading"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._next += 1
        await self._jobs.put((self._next, pcm, fut))
        try:
            reply = await asyncio.wait_for(asyncio.shield(fut), config.final_2b_timeout(audio_s))
        except asyncio.TimeoutError:
            fut.cancel()
            return None, "late"
        if reply.get("error"):
            return None, "error"
        text = (reply.get("text") or "").strip()
        return (text, None) if text else (None, "blank")

    def status(self) -> dict[str, Any]:
        return {"engine": ENGINE_LABELS.get(self.engine, self.engine), "ready": self.ready, "off": self.off,
                "pid": self.proc.pid if self.proc is not None else None, "load_s": self.load_s, "load_phases": dict(self.load_phases),
                "last_decode_s": self.last_decode_s, "fallbacks": dict(self.fallbacks)}

    async def _run(self) -> None:
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            t0 = time.monotonic()
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=flags)
            hello = await self._read(config.FINAL_2B_LOAD_S)
            if not hello.get("ready"):
                raise RuntimeError(hello.get("error") or "the worker never said it was ready")
            self.load_s = round(time.monotonic() - t0, 1)
            self.load_phases = {k: hello[k] for k in ("imports_s", "weights_s", "warm_s") if isinstance(hello.get(k), (int, float))}
            self.ready = True
            while True:
                job_id, pcm, fut = await self._jobs.get()
                if fut.done():
                    continue                       # it went late while queued: its turn took parakeet's text
                assert self.proc.stdin is not None
                self.proc.stdin.write((json.dumps({"id": job_id, "pcm": pcm}) + "\n").encode())
                await self.proc.stdin.drain()
                reply = await self._read(config.SECOND_PASS_DECODE_S)
                if reply.get("id") != job_id:
                    raise RuntimeError(f"the worker answered {reply.get('id')} for {job_id}")
                if reply.get("decode_s") is not None:
                    self.last_decode_s = reply["decode_s"]
                if not fut.done():
                    fut.set_result(reply)            # a turn that already took parakeet's text ignores it
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — every turn falls back to parakeet, said once
            self.off = str(exc) or type(exc).__name__
            self.ready = False
            self._fail(f"{self.engine} is off until a restart, parakeet writes his turns: {self.off}")
        finally:
            await self._end()

    async def _read(self, timeout: float) -> dict[str, Any]:
        out = self.proc.stdout if self.proc is not None else None
        assert out is not None

        async def next_row() -> dict[str, Any]:
            while True:
                line = await out.readline()
                if not line:
                    raise RuntimeError("the worker ended")
                try:
                    got = json.loads(line)
                except ValueError:
                    continue
                if isinstance(got, dict):
                    return got
        try:
            return await asyncio.wait_for(next_row(), timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"the worker said nothing for {timeout:g} s") from None

    async def _end(self) -> None:
        if self.proc is None:
            return
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        try:
            await asyncio.wait_for(self.proc.wait(), config.SECOND_PASS_STOP_S)
        except asyncio.TimeoutError:
            self.proc.kill()
            await self.proc.wait()
