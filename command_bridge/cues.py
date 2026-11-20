"""command_bridge.cues — short non-speech sounds that make the agent's state audible.

The owner's original 2026-06-18 capture asked for "sounds for whenever it is typing, running stuff", and
the reason resurfaced on 2026-07-31: a pause feels dangerous because silence is ambiguous. You
cannot tell *listening* from *thinking* from *about to talk over me*, and the on-screen state
only helps someone already looking at the page — which defeats a hands-free, eyes-free tool.

A cue reaches you while you are looking at something else. That is the whole point.

**Design constraints, each load-bearing:**

* **Synthesized, not sampled.** No asset files to ship, license, or lose; a cue is a few hundred
  bytes of arithmetic. It also means a cue can never be the thing that fails to load.
* **Distinct by PITCH CONTOUR, not just tone.** Rising = arriving, falling = finishing, flat =
  working. Contour survives cheap earbuds and a noisy room, where timbre does not.
* **Quiet and short.** ~120 ms at low amplitude. A cue competing with speech becomes the thing
  that interrupts, which is the exact problem cues exist to solve.
* **Padded like speech** (:func:`command_bridge.tts.pad`) because Bluetooth sinks sleep between clips and
  swallow the first ~100 ms — an unpadded cue is an inaudible cue on the target hardware.
"""
from __future__ import annotations

import math
import struct

from . import tts

CUE_SR = 22050
CUE_AMPLITUDE = 0.18
"""Deliberately well below speech level — a cue is punctuation, not a statement."""

# name -> (frequency ramp in Hz, duration seconds)
CUES: dict[str, tuple[tuple[float, float], float]] = {
    "heard": ((660.0, 990.0), 0.11),
    "thinking": ((520.0, 520.0), 0.09),
    "tool": ((320.0, 320.0), 0.06),
    "speaking": ((880.0, 590.0), 0.13),
    # JJ, 2026-09-14: he asked for a sound at transcribing and when synthesis FINISHES, so the
    # silent gap after he speaks is legible and — the point he clarified — from ANOTHER lane he
    # hears that an agent's reply is ready. `synthesized` fires on every lane when synthesis
    # completes: on his live lane the reply plays right after (that IS the done signal), but OFF his
    # lane the reply is HELD, so the cue is the only audible "this lane has a reply waiting" — which
    # is exactly what he wants across agents. Contour keeps the rule (rising = arriving) AND stays
    # distinguishable by (contour, register): `transcribing` is a LOW rise — your speech arriving as
    # text — kept above `tool` (320) so `tool` stays the lowest; `synthesized` RISES to a bright top
    # (a reply is ready) clearing `heard`'s ceiling.
    "transcribing": ((340.0, 440.0), 0.09),
    "synthesized": ((720.0, 1180.0), 0.11),
}

CUE_MEANING = {
    # NOT "arrived", and not merely "was read" — the sound used to mean the first of those and was
    # documented as the second. It fired at the end of the turn-logging path, before any agent had
    # seen the turn and whether or not one was listening, so it asserted acknowledgement for every
    # utterance including the ones nobody would ever answer. It now follows the agent's INTENT TO
    # RESPOND (spec 007, FR3), which is what lets its ABSENCE mean something: heard, and
    # deliberately not being answered.
    "heard": "rising — the agent has your turn and is answering it",
    "thinking": "flat, mid — working on it",
    "tool": "flat, low, short — running something (a tick, so a burst reads as activity)",
    "speaking": "falling — about to talk, so stop if you were not finished",
    "transcribing": "low rise — your speech is arriving as text (fires the instant you stop)",
    "synthesized": "rising to a bright top — an agent's reply has finished synthesizing (fires on "
                   "EVERY lane, so from another lane you hear a reply is ready and waiting there)",
}
"""Four states, four sounds. `tool` is deliberately the shortest and lowest: it fires repeatedly
while the agent works, so it has to read as a background tick rather than an announcement — a
run of them should feel like activity, not like being paged four times."""


def names() -> list[str]:
    return sorted(CUES)


# ---- a "reply ready" sound per agent ---------------------------------------------------------------
# JJ, 2026-09-23: "I would like to be able to recognize who is the one raising their hand ... right now,
# all the sounds are the same ... if I would somehow hear a cue that's unique for Orion, I would know that
# Orion just spoke." Only `synthesized` (the audible hand-raise, it fires on every lane) becomes per-lane;
# it keeps its meaning, RISING = a reply arrived. A two-note motif on a pentatonic ladder (calm, never
# dissonant), from one of 4 registers, as one sweep or two quick pips, pure or with a soft octave overtone:
# 16 shapes. Same amplitude as every cue, at most ~200 ms of sound.
PENTA = (523.25, 587.33, 659.25, 783.99, 880.0, 1046.5, 1174.66, 1318.51, 1567.98)
LANE_EARCON_SLOTS = 16
_REGISTERS = (0, 2, 4, 6)       # C5, E5, A5, D6: two pentatonic steps apart, so a register is never mistaken
_STEP = 2                       # the motif rises two pentatonic steps
_BRIGHT = 0.35
"""The timbre axis (vela, 2026-11-13: 16 shapes, so a hash collides less often): a soft overtone an octave
up, at this share of the fundamental, makes the "bright" half of the slots; the other half is a pure sine."""


def _tone(f0: float, f1: float, seconds: float, bright: bool = False) -> list[float]:
    n = int(CUE_SR * seconds)
    out, phase = [], 0.0
    norm = 1.0 / (1.0 + _BRIGHT) if bright else 1.0      # the overtone adds colour, never loudness
    for i in range(n):
        t = i / n
        phase += 2.0 * math.pi * (f0 + (f1 - f0) * t) / CUE_SR
        wave = math.sin(phase) + (_BRIGHT * math.sin(2.0 * phase) if bright else 0.0)
        out.append(wave * norm * (0.5 - 0.5 * math.cos(2.0 * math.pi * t)) * CUE_AMPLITUDE)
    return out


def render_lane(slot: int) -> tuple[bytes, int]:
    """`(padded PCM, rate)` for earcon `slot` (0..LANE_EARCON_SLOTS-1): register = slot % 4, rhythm =
    (slot // 4) % 2 (0: one rising sweep, 1: two rising pips), timbre = slot // 8 (0: pure, 1: bright).
    Deterministic, so the same agent always sounds the same."""
    slot %= LANE_EARCON_SLOTS
    lo = _REGISTERS[slot % len(_REGISTERS)]
    a, b = PENTA[lo], PENTA[lo + _STEP]
    bright = slot // 8 == 1
    if (slot // len(_REGISTERS)) % 2 == 0:
        samples = _tone(a, b, 0.13, bright)
    else:
        samples = _tone(a, a, 0.06, bright) + [0.0] * int(CUE_SR * 0.03) + _tone(b, b, 0.08, bright)
    raw = b"".join(struct.pack("<h", int(max(-1.0, min(1.0, s)) * 32767)) for s in samples)
    return tts.pad(raw, CUE_SR), CUE_SR


LANE_EARCON_HASHED_FROM = 8
"""Slots below this are for roster pins only (vela, 2026-11-13: the five he talks to hold 0-4, and 5-7 stay
free for future pins); every other lane hashes onto the slots from here up. So pinning a lane into 5-7 moves
no hashed lane. Hashed lanes DO share sounds (about two dozen names over 8 slots), and that is accepted: he
hears only the lanes he talks to directly, which are the pinned ones; a worker under a lead never plays."""


def earcon_slots(pins: dict[str, int], lanes: list[str]) -> dict[str, int]:
    """`{lane: slot}` for `lanes`: a roster `earcon` pin, else a stable hash of the name over the upper slots
    (LANE_EARCON_HASHED_FROM and up) no pin holds. Depends on nothing but the name and the roster, never on
    which lanes are up, so removing a lane changes no other lane's sound (mizar FAIL on 539827c, 2026-11-13:
    ranked by the lanes up, orion's sound changed with every teardown and he could not learn it). PURE."""
    import zlib
    pinned = {n: s for n, s in pins.items() if isinstance(s, int) and 0 <= s < LANE_EARCON_SLOTS}
    upper = range(LANE_EARCON_HASHED_FROM, LANE_EARCON_SLOTS)
    free = [s for s in upper if s not in set(pinned.values())] or list(upper)
    return {name: pinned[name] if name in pinned else free[zlib.crc32(name.encode("utf-8")) % len(free)]
            for name in lanes}


def render(name: str) -> tuple[bytes, int]:
    """Return `(padded mono 16-bit PCM, sample_rate)` for a cue. Raises KeyError if unknown."""
    (f0, f1), seconds = CUES[name]
    n = int(CUE_SR * seconds)
    out = bytearray()
    phase = 0.0
    for i in range(n):
        t = i / n
        freq = f0 + (f1 - f0) * t
        phase += 2.0 * math.pi * freq / CUE_SR
        # Raised-cosine envelope: a hard edge clicks, and a click reads as a fault rather than
        # as information.
        env = 0.5 - 0.5 * math.cos(2.0 * math.pi * min(t, 1.0))
        out += struct.pack("<h", int(max(-1.0, min(1.0, math.sin(phase) * env * CUE_AMPLITUDE)) * 32767))
    return tts.pad(bytes(out), CUE_SR), CUE_SR
