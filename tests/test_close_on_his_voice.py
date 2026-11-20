"""Under noise, his turn closes 3.6 s after his voice stops, and the noise doesn't go with it.

The turn used to close on sound, and noise is sound: under a tool tap every second his words took over 69 s to
reach the agent. JJ, 2026-11-08 19:17:15: "yes, that's okay, let's try it", to: under desk noise, close his turn
3.6 seconds after his voice stops; a longer pause splits the turn, no words lost.

Real `_on_audio` and `_still_talking`, with the ONNX model stubbed (`test_voicecheck`: a tone is a voice). What
the real model and his recordings do is `test_voice_close_on_his_audio`.
"""
import json

import numpy as np
import pytest

from command_bridge import asr, cli, config, server
from tests.test_voicecheck import (  # noqa: F401  (`state` is a fixture)
    SR,
    hear,
    hiss,
    room,
    state,
    tone,
)

HOLD_S = config.VOICE_CHECK_HOLD_MS / 1000


def _taps(seconds: float) -> np.ndarray:
    """Sharp hiss, a little every 100 ms over a quiet bed: over the measured floor, and never a voice."""
    out = hiss(seconds, amp=0.002, seed=3)
    burst = hiss(0.04, amp=0.3, seed=4)
    for i in range(0, out.size - burst.size, int(SR * 0.1)):
        out[i:i + burst.size] = burst
    return out


@pytest.fixture(autouse=True)
def _voice_close_on(state, monkeypatch):  # noqa: F811
    """`test_voicecheck`'s `state` turns it off, for the tests there about noise holding a turn open."""
    monkeypatch.delenv("COMMAND_BRIDGE_VOICE_CLOSE", raising=False)


def _closed(state, monkeypatch):  # noqa: F811
    """What `_emit` was handed: (samples, t_start, t_end), one per closed utterance."""
    seen = []

    async def emit(_state, completed, _loop, _pieces=None):
        seen.append(completed)

    monkeypatch.setattr(server, "_emit", emit)
    return seen


def test_his_turn_closes_when_his_voice_has_been_gone_for_the_hold(state, monkeypatch):  # noqa: F811
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))
    hear(state, _taps(HOLD_S - 0.5))
    assert closed == [], "closed before the hold was up"

    hear(state, _taps(1.0))

    assert len(closed) == 1
    assert state.buffer.last_end_reason == "voice-stopped"


def test_the_noise_after_his_voice_is_not_in_his_turn(state, monkeypatch):  # noqa: F811
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))
    hear(state, _taps(HOLD_S + 1.0))

    samples, t_start, t_end = closed[0]
    assert samples.size / SR < 1.5 + config.VOICE_CLOSE_TAIL_MS / 1000 + 0.2 + 0.3, samples.size / SR  # 0.2: the preroll
    assert abs((t_end - t_start) - samples.size / SR) < 0.05, (t_start, t_end, samples.size / SR)


def test_a_longer_pause_over_noise_splits_his_turn_and_keeps_both_halves(state, monkeypatch):  # noqa: F811
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))
    hear(state, _taps(HOLD_S + 0.5))
    hear(state, tone(1.5, amp=0.3))
    hear(state, _taps(HOLD_S + 0.5))

    assert len(closed) == 2


def test_his_voice_inside_the_noise_keeps_the_turn_open(state, monkeypatch):  # noqa: F811
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    for _ in range(3):
        hear(state, tone(0.8))
        hear(state, _taps(HOLD_S - 1.0))

    assert closed == [], "a pause under the hold is still his turn"


def test_noise_alone_is_not_closed_on_voice(state, monkeypatch):  # noqa: F811
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, _taps(HOLD_S + 1.0))

    assert closed == [] and state.buffer.utterance_open


def test_a_quiet_room_closes_the_way_it_always_did(state, monkeypatch):  # noqa: F811
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.2))

    assert len(closed) == 1 and state.buffer.last_end_reason == "timer"


def test_the_setting_turns_it_off(state, monkeypatch):  # noqa: F811
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CLOSE", "0")
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))
    hear(state, _taps(HOLD_S + 1.0))

    assert closed == [] and state.buffer.utterance_open


def test_with_no_voice_model_it_never_closes_on_voice(state, monkeypatch):  # noqa: F811
    state.voice_check.model = None
    closed = _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))
    hear(state, _taps(HOLD_S + 1.0))

    assert closed == []


def test_a_new_noise_utterance_after_his_turn_does_not_hold_a_watch(state, monkeypatch):  # noqa: F811
    """The rest of the 69 s: once his turn is closed, the noise opens another utterance, and a watch that counts it
    as him still doesn't hand his turn over."""
    _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))
    hear(state, _taps(HOLD_S + 2.0))

    snap = state.snapshot()
    assert snap["utterance_open"] is True and snap["noise_only"] is True, snap
    assert cli._still_talking(json.loads(json.dumps(snap))) is False


def test_his_own_open_utterance_still_holds_a_watch(state, monkeypatch):  # noqa: F811
    _closed(state, monkeypatch)
    hear(state, room(1.0))
    hear(state, tone(1.5))

    snap = state.snapshot()
    assert snap["noise_only"] is False
    assert cli._still_talking(json.loads(json.dumps(snap))) is True


def test_close_on_voice_cuts_at_his_voice_and_starts_the_next_utterance_clean():
    b = asr.UtteranceBuffer()
    b.feed(room(1.0))
    b.feed(tone(1.0))
    voice_end = b.buffered_samples
    b.feed(_taps(2.0))
    before = b.utterance_id

    out = b.close_on_voice(voice_end)

    assert out is not None
    assert out[0].size <= voice_end + int(SR * config.VOICE_CLOSE_TAIL_MS / 1000)
    assert b.utterance_id != before and not b.utterance_open
    assert b.buffered_samples == 0
