"""Recycle the speech recognizer when the GPU it holds has grown, and only while nobody is talking.

2026-11-13: the server's GPU use stepped from 4,415 to 5,439 MB (+1,024 MB in one step, 17:25) and stayed until a
restart, and Windows charges every MB on the GPU again to the process's commit, so the server reached 9.3 GB. The
recognizer (parakeet, through sherpa-onnx) gives no way to set onnxruntime's GPU pool (provider string only), so
the pool is bounded the other way: drop the model and load it again, which hands its whole pool back. The same
rebuild `gpu release/restore` already does (spec 053), on the configured provider.

Only while the channel is CLOSED (orb off) and nothing of his is in flight: no utterance open, none pending or
transcribing. A recycle reloads the model for a few seconds, and he must never be the one waiting for it (vela,
2026-11-13 17:57). Not while the GPU is lent (it is on the CPU then).

The line is measured, not guessed: the GPU's used memory once the server's models are loaded is the base, and a
recycle is due when it has grown by `growth_mib` (COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB). nvidia-smi reports the
whole GPU, not this process (Windows' driver mode gives no per-process number there), so the base is measured
again after every recycle: another program's memory then raises the base instead of recycling again and again,
and `COOLDOWN_S` bounds it anyway.

PURE: the server feeds it the numbers and does the swap.
"""
from __future__ import annotations

COOLDOWN_S = 1800.0
"""At most one recycle per half hour, whatever the numbers say: a reload costs seconds of GPU work, and a GPU
another program is filling must not turn this into a loop."""


def due(*, used_mib: int | None, base_mib: int | None, growth_mib: int, channel_open: bool,
        talking: bool, lent: bool, now: float, last_recycle: float) -> str | None:
    """Why a recycle should run now, or None. `talking` = an utterance open, pending or transcribing."""
    if growth_mib <= 0:
        return None                       # off
    if used_mib is None or base_mib is None:
        return None                       # nothing measured: never act on a guess
    if channel_open or talking or lent:
        return None                       # he may speak, or the GPU isn't ours right now
    if now - last_recycle < COOLDOWN_S:
        return None
    if used_mib - base_mib < growth_mib:
        return None
    return f"grew {used_mib - base_mib} MB over the {base_mib} MB base"
