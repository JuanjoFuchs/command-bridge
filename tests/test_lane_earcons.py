"""Each agent's "reply ready" sound is its own, so JJ can tell who raised a hand without looking.

JJ, 2026-09-23 (dev.jsonl turns 6815-6817): *"When the agents speak to me ... I would like to be able to
recognize who is the one raising their hand ... right now, all the sounds are the same ... if I would
somehow hear a cue that's unique for Orion, I would know that Orion just spoke."*

Only the `synthesized` cue changes, the one that fires on every lane when a reply is ready (the audible
hand-raise). It keeps its meaning, RISING = a reply arrived: a two-note motif on a pentatonic ladder, from
one of 4 registers, as one sweep or two quick pips, pure or with a soft octave overtone: 16 distinct sounds.
A roster `earcon` index pins a lane's sound; any other lane takes a stable hash of its name over the
unpinned slots, so no lane's sound depends on which others are up. COMMAND_BRIDGE_LANE_EARCONS=0 restores
the single shared sound.
"""
import asyncio
import struct

import pytest

from command_bridge import config, cues, server


def _pcm_floats(pcm: bytes):
    return [v / 32768.0 for (v,) in struct.iter_unpack("<h", pcm)]


def _shape(pcm: bytes, rate: int):
    """(sound start s, sound end s, pip count, first pitch Hz, last pitch Hz) from the PCM alone."""
    x = _pcm_floats(pcm)
    win = int(rate * 0.004)
    loud = [max(abs(v) for v in x[i:i + win]) > 0.02 for i in range(0, len(x) - win, win)]
    runs, cur = [], None
    for k, on in enumerate(loud):
        if on and cur is None:
            cur = k
        if not on and cur is not None:
            if k - cur >= 3:
                runs.append((cur, k))
            cur = None
    if cur is not None:
        runs.append((cur, len(loud)))
    start, end = runs[0][0] * win, runs[-1][1] * win

    def pitch(a, b):
        seg = x[a:b]
        zc = sum(1 for i in range(1, len(seg)) if (seg[i - 1] < 0) != (seg[i] < 0))
        return zc / 2 / (len(seg) / rate)
    span = end - start
    first = pitch(start + span // 10, start + span // 4)
    last = pitch(end - span // 4, end - span // 10)
    return start / rate, end / rate, len(runs), first, last


def _overtone_share(pcm: bytes, rate: int, lo: float, hi: float) -> float:
    """Share of the clip's energy above the motif's fundamentals (`lo`..`hi` Hz): the cut sits halfway
    between the top fundamental and the lowest octave overtone, so a pure sine reads ~0."""
    import numpy as np
    x = np.array(_pcm_floats(pcm))
    power = np.abs(np.fft.rfft(x)) ** 2
    freqs = np.fft.rfftfreq(len(x), 1 / rate)
    cut = (hi + 2 * lo) / 2
    return float(power[freqs > cut].sum() / max(power.sum(), 1e-12))


def test_sixteen_slots_are_sixteen_different_rising_shapes():
    # vela 12:56: a timbre axis doubles the shapes to 16, so a hash collides less often.
    shapes = []
    for slot in range(cues.LANE_EARCON_SLOTS):
        pcm, rate = cues.render_lane(slot)
        s, e, pips, f0, f1 = _shape(pcm, rate)
        assert f1 > f0 * 1.1, f"slot {slot} must rise (a reply arrived): {f0:.0f} -> {f1:.0f}"
        assert e - s <= 0.21, f"slot {slot} is {e - s:.3f}s of sound"
        lo = cues._REGISTERS[slot % 4]
        bright = _overtone_share(pcm, rate, cues.PENTA[lo], cues.PENTA[lo + cues._STEP]) > 0.05
        shapes.append((pips, round(f0 / 40), bright))
    assert cues.LANE_EARCON_SLOTS == 16 and len(set(shapes)) == 16, shapes


def test_quiet_and_deterministic():
    a, rate = cues.render_lane(3)
    assert a == cues.render_lane(3)[0]
    peak = max(abs(v) for v in _pcm_floats(a))
    assert peak <= cues.CUE_AMPLITUDE + 0.01


PINS = {"magnus": 0, "orion": 1, "phoenix": 2, "mira": 3, "genie": 4}


def test_a_pinned_agent_keeps_its_sound_and_the_rest_hash_onto_the_upper_slots():
    # vela 13:21: 0-7 are for pins (5-7 kept free for future ones); the hash uses only 8-15.
    lanes = ["magnus", "orion", "vela", "lyra", "dexter", "procyon", "rigel", "fable", "polaris"]
    slots = cues.earcon_slots(PINS, lanes)
    assert slots["magnus"] == 0 and slots["orion"] == 1
    for lane in lanes[2:]:
        assert 8 <= slots[lane] < 16, (lane, slots[lane])


def test_a_new_pin_in_the_reserved_slots_moves_no_hashed_lane():
    lanes = ["vela", "lyra", "dexter", "procyon", "rigel", "fable", "polaris", "mizar", "sirius"]
    before = cues.earcon_slots(PINS, lanes)
    for slot in (5, 6, 7):
        after = cues.earcon_slots({**PINS, "newcomer": slot}, lanes + ["newcomer"])
        assert after["newcomer"] == slot
        assert {k: after[k] for k in lanes} == before, slot


def test_removing_any_lane_changes_no_other_lanes_sound():
    # mizar FAIL on 539827c: slots ranked by the lanes up shifted whenever a lane left, so orion's sound
    # changed with every teardown and he could not learn it.
    lanes = ["magnus", "dexter", "vela", "rigel", "regulus", "mizar", "orion", "sirius", "antares", "alcor",
             "procyon", "lyra", "bellatrix", "fable"]
    full = cues.earcon_slots(PINS, lanes)
    for gone in lanes:
        rest = [x for x in lanes if x != gone]
        assert cues.earcon_slots(PINS, rest) == {k: v for k, v in full.items() if k != gone}, gone
    assert cues.earcon_slots(PINS, list(reversed(lanes))) == full


def test_the_roster_pins_are_read(tmp_path, monkeypatch):
    roster = tmp_path / "r.json"
    roster.write_text('{"agents": {"magnus": {"hue": "#3b6fe0"}, "orion": {"earcon": 5}, "lyra": {}}}',
                      encoding="utf-8")
    monkeypatch.setenv("COMMAND_BRIDGE_ROSTER", str(roster))
    assert config.lane_earcon_pins() == {"orion": 5}


class _Client:
    def __init__(self):
        self.json, self.bytes = [], []

    async def send_json(self, payload):
        self.json.append(payload)

    async def send_bytes(self, data):
        self.bytes.append(data)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_ROSTER", raising=False)
    st = server.TunnelState("t", token=None, gate_enabled=False)
    st.clients.add(_Client())
    return st


def test_a_ready_reply_plays_its_lanes_own_sound(state, monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_LANE_EARCONS", raising=False)
    asyncio.run(server._push_cue(state, "synthesized", lane="magnus"))
    asyncio.run(server._push_cue(state, "synthesized", lane="orion"))
    c = next(iter(state.clients))
    heads = [m for m in c.json if m.get("cue")]
    assert [h["cue"] for h in heads] == ["synthesized", "synthesized"]       # the page's branch is unchanged
    assert [h["id"] for h in heads] == ["cue-synthesized-magnus", "cue-synthesized-orion"]
    assert c.bytes[0] != c.bytes[1]


def test_the_setting_off_restores_the_one_shared_sound(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LANE_EARCONS", "0")
    asyncio.run(server._push_cue(state, "synthesized", lane="magnus"))
    asyncio.run(server._push_cue(state, "synthesized", lane="orion"))
    c = next(iter(state.clients))
    assert [m["id"] for m in c.json if m.get("cue")] == ["cue-synthesized", "cue-synthesized"]
    assert c.bytes[0] == c.bytes[1] == cues.render("synthesized")[0]
    assert "COMMAND_BRIDGE_LANE_EARCONS" in {s["key"] for s in config.SETTINGS}


def test_other_cues_stay_shared(state, monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_LANE_EARCONS", raising=False)
    asyncio.run(server._push_cue(state, "heard", lane="magnus"))
    c = next(iter(state.clients))
    assert [m["id"] for m in c.json if m.get("cue")] == ["cue-heard"]
