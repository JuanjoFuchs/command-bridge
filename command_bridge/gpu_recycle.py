"""Recycle the speech recognizer when the GPU it holds has grown, and only while nobody is talking.

2026-11-13: the server's GPU use stepped from 4,415 to 5,439 MB (+1,024 MB in one step, 17:25) and stayed until a
restart, and Windows charges every MB on the GPU again to the process's commit, so the server reached 9.3 GB. The
recognizer (parakeet, through sherpa-onnx) gives no way to set onnxruntime's GPU pool (provider string only), so
the pool is bounded the other way: drop the model and load it again, which hands its whole pool back. The same
rebuild `gpu release/restore` already does (spec 053), on the configured provider.

Only while nothing of his is in flight (no utterance open, none pending or transcribing) and he has said nothing for
`quiet_s` (COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S), orb on or off. Not while the GPU is lent (it is on the CPU then).
it waited for the orb off as well, and on a day the orb stayed on it never ran: the server held
6,011 MiB of GPU and 9,480 MiB of commit (the measurement). JJ, on his next turn
paying the ~5 s reload: "Mm, that is fine. Lets see. I will tell you if it becomes a nuisance." So a quiet window
replaced the orb-off rule; the reload is still his only when he speaks inside it.

The line is measured, not guessed: the GPU memory once the server's models are loaded is the base, and a recycle is
due when it has grown by `growth_mib` (COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB). That is the server's
OWN dedicated GPU memory (gpu_own.py, Windows' per-process counter), because the whole GPU's (nvidia-smi) carries every
other program's too: on boot d54 another program tripped a recycle and ratcheted the base past the server's own later
step. Where the counter can't be read it falls back to the whole GPU, and a base is compared only with a reading of
the same kind. The base is measured again after every recycle, and `COOLDOWN_S` bounds it anyway.

PURE: the server feeds it the numbers and does the swap.
"""
from __future__ import annotations

COOLDOWN_S = 1800.0
"""At most one recycle per half hour, whatever the numbers say: a reload costs seconds of GPU work, and a GPU
another program is filling must not turn this into a loop."""


def due(*, used_mib: int | None, base_mib: int | None, growth_mib: int, quiet_s: float, heard_ago: float | None,
        talking: bool, lent: bool, now: float, last_recycle: float) -> str | None:
    """Why a recycle should run now, or None. `talking` = an utterance open, pending or transcribing; `heard_ago` =
    seconds since his last utterance closed (None: none since the server started)."""
    if growth_mib <= 0:
        return None                       # off
    if used_mib is None or base_mib is None:
        return None                       # nothing measured: never act on a guess
    if talking or lent:
        return None                       # he is speaking, or the GPU isn't ours right now
    if heard_ago is not None and heard_ago < quiet_s:
        return None                       # he spoke too recently: he may be about to again
    if now - last_recycle < COOLDOWN_S:
        return None
    if used_mib - base_mib < growth_mib:
        return None
    return f"grew {used_mib - base_mib} MB over the {base_mib} MB base"
