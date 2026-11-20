"""A click is not him speaking: `say` must not refuse on a blip the segmenter will throw away.

magnus, 2026-10-28 (JJ at 10:59: *"I was not speaking."*): `say` was refused `user_speaking` with an
empty `partial` three times — 10:58:31, 10:58:40, 11:15:13. The timing log shows each one 0.1-1.0 s
after a silence->speech onset that never became an utterance: 266 onsets that day, 131 utterances.
One 20 ms window above the noise threshold set `_seen_speech`, which held `speech_active` and
`utterance_open` true for the 1.5 s end-of-utterance timer, and the refusal read those raw.

Driven through the real SpeechBuffer, the real `TunnelState.speaking_now`/`talking` and the real
`handle_say` — no monkeypatched `talking`, because that is the function that was wrong.
"""
import asyncio
import json
import time
from typing import Any

import numpy as np
import pytest

from command_bridge import config, server

SR = config.TARGET_SR


def _tone(seconds: float, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(SR * seconds), dtype=np.float32) / SR
    return (amp * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)


def _room(seconds: float) -> np.ndarray:
    """A quiet room, under the silence floor, so the threshold sits where it does live."""
    rng = np.random.default_rng(0)
    return (0.001 * rng.standard_normal(int(SR * seconds))).astype(np.float32)


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


class _Page:
    def __init__(self):
        self.json = []

    async def send_json(self, payload):
        self.json.append(payload)

    async def send_bytes(self, data):
        pass


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState("blip", token=None, gate_enabled=True)
    st.consumed_cursor = -1
    st.clients.add(_Page())
    st.channel_open = True
    st.capturing = True
    monkeypatch.setattr(server.tts, "synthesize", lambda *a, **k: (b"\x00\x00" * 1000, 22050))
    monkeypatch.setattr(config, "SPEAK_GRACE_S", 0.0)
    real_sleep = asyncio.sleep

    async def _fast(_s, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(server.asyncio, "sleep", _fast)
    return st


def _hear(state, samples: np.ndarray) -> None:
    """Feed the way `_on_audio` does: in 20 ms frames, stamping frame recency."""
    step = int(SR * 0.02)
    for i in range(0, samples.size, step):
        state.buffer.feed(samples[i:i + step])
        state.last_audio_at = time.monotonic()


def _say(state):
    req: Any = _Req(state, {"text": "answer", "async": True})
    resp = asyncio.run(server.handle_say(req))
    return resp.status, json.loads(resp.text or "{}")


def test_a_click_does_not_refuse_say(state):
    """A 40 ms blip opens an utterance the buffer will later discard; `say` must go through."""
    _hear(state, _room(2.0))
    _hear(state, _tone(0.04))
    assert state.buffer.speech_active, "fixture is wrong: the blip did not open an utterance"
    assert state.talking(amplitude=False) is False
    status, payload = _say(state)
    assert status == 200, payload


def test_real_speech_onset_still_refuses_say(state):
    """Past the confirm threshold of voiced audio he is speaking, and `say` still refuses."""
    _hear(state, _room(2.0))
    _hear(state, _tone(config.SPEECH_CONFIRM_MS / 1000 + 0.1))
    assert state.talking(amplitude=False) is True
    status, payload = _say(state)
    assert status == 428 and payload["code"] == config.SPEAKING_REFUSAL_CODE


def test_sparse_clicks_do_not_add_up_to_speech(state):
    """Keyboard-style taps 300 ms apart keep one utterance open; their voiced time stays tiny."""
    _hear(state, _room(2.0))
    for _ in range(4):
        _hear(state, _tone(0.02))
        _hear(state, _room(0.3))
    assert state.buffer.utterance_open
    assert state.talking(amplitude=False) is False


def test_a_confirmed_utterance_stays_confirmed_through_its_pause(state):
    """Once he has spoken, a mid-sentence pause still holds a reply back (utterance_open)."""
    _hear(state, _room(2.0))
    _hear(state, _tone(0.6))
    _hear(state, _room(0.5))
    assert state.talking(amplitude=False) is True


def test_the_next_utterance_starts_unconfirmed(state):
    """The voiced count is per utterance: a real turn, closed, then a blip, is a blip."""
    _hear(state, _room(2.0))
    _hear(state, _tone(0.8))
    _hear(state, _room(config.END_OF_UTTERANCE_MS / 1000 + 0.2))   # closes the turn
    _hear(state, _tone(0.04))
    assert state.buffer.speech_active
    assert state.talking(amplitude=False) is False
