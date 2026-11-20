"""Nothing he has switched off is heard: a closed channel, a mute mid-sentence, a restart while muted.

2026-10-28 22:17, right after a restart, someone else's words became turns 17063-17066 while his orb was off
and his mic muted. JJ, 22:18: "all of those turns was [someone else] talking, and the orb was off and the
microphone was toggled muted." Three server holes, read off the timing log:
- audio was never gated on a closed channel (17063-17065 logged with `channel_open` false);
- mute lived only in memory, so the restart came back unmuted;
- the mute FLUSHED the utterance in flight into a turn (17066, 1 ms after `mute_changed`).

Each test runs the real `_on_audio` / `_on_control` under the test's own COMMAND_BRIDGE_DIR.
"""
import asyncio
import json

import numpy as np
import pytest

from command_bridge import config, server, store


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState("m", token=None)
    st.embedder.model_path = str(tmp_path / "none.onnx")
    st.recognizer.transcribe = lambda _s: "this must never be logged"
    st.clients.add(object())
    st.capturing = True
    st.channel_open = True
    return st


def _pcm16(x):
    return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()


def _chunks(*, speech_s=2.5, tail_silence=True):
    rnd = np.random.RandomState(0)
    parts = [_pcm16(rnd.randn(int(config.TARGET_SR * 2.0)) * 0.001),       # a quiet room first
             _pcm16(rnd.randn(int(config.TARGET_SR * speech_s)) * 0.2)]      # then speech-like noise
    if tail_silence:
        parts.append(bytes(int(config.TARGET_SR * 2.0) * 2))
    step = int(config.TARGET_SR * 0.02) * 2
    return [c[i:i + step] for c in parts for i in range(0, len(c), step)]


async def _feed(state, frames):
    loop = asyncio.get_running_loop()
    for f in frames:
        await server._on_audio(state, f, loop)
    await asyncio.sleep(0.05)


def _turn_texts():
    return [t["text"] for t in store.read_turns("m") if t.get("text")]


def test_a_closed_channel_hears_nothing_not_even_the_unmute_listener(state):
    state.channel_open = False
    state.muted = True
    asyncio.run(_feed(state, _chunks()))
    assert _turn_texts() == []
    assert not state.buffer.speech_active and not state.buffer.utterance_open
    assert state.mute_buffer is None, "the unmute listener ran on a closed channel"
    assert state.frames_received == 0, "a frame on a closed channel was counted as received audio"


def test_a_closed_channel_unmuted_hears_nothing(state):
    state.channel_open = False
    asyncio.run(_feed(state, _chunks()))
    assert _turn_texts() == []


def test_an_open_channel_still_makes_a_turn(state):
    """The gate is the channel, not a broken audio path."""
    asyncio.run(_feed(state, _chunks()))
    assert _turn_texts() == ["this must never be logged"]


def test_his_mute_tap_keeps_what_he_said_before_it_and_nothing_after(state):
    """JJ 2026-10-30 09:11, using mute as push-to-talk (unmute, speak, tap mute): "I just spoke a very long
    turn and it was discarded as not recognized." The words before the tap are a turn; the tap is where
    hearing stops, so what follows it is never kept."""
    async def go():
        await _feed(state, _chunks(tail_silence=False))
        assert state.buffer.speech_active or state.buffer.utterance_open, "setup: no utterance in flight"
        await server._on_control(state, json.dumps({"type": "muted", "value": True}), None)
        await asyncio.sleep(0.05)
        state.recognizer.transcribe = lambda _s: "said after the tap"
        await _feed(state, _chunks())
    asyncio.run(go())
    assert _turn_texts() == ["this must never be logged"], "the tap lost his words, or kept what followed it"
    assert not state.buffer.speech_active and not state.buffer.utterance_open


def test_a_voice_or_cli_mute_discards_the_utterance_in_flight(state):
    async def go():
        await _feed(state, _chunks(tail_silence=False))
        await server._set_mute(state, True, "cli")
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert _turn_texts() == []
    assert not state.buffer.speech_active and not state.buffer.utterance_open


@pytest.mark.parametrize("how", ["page", "cli"])
def test_a_mute_survives_a_restart(state, how):
    async def go():
        if how == "page":
            await server._on_control(state, json.dumps({"type": "muted", "value": True}), None)
        else:
            await server._set_mute(state, True, "cli")
    asyncio.run(go())
    after = server.TunnelState("m", token=None)       # a new process: a fresh hub, same session dir
    assert after.muted is True, "the restart came back unmuted"


def test_an_unmute_survives_a_restart_too(state):
    async def go():
        await server._set_mute(state, True, "cli")
        await server._on_control(state, json.dumps({"type": "muted", "value": False}), None)
    asyncio.run(go())
    assert server.TunnelState("m", token=None).muted is False


def test_a_fresh_session_starts_unmuted(state):
    assert server.TunnelState("fresh", token=None).muted is False
