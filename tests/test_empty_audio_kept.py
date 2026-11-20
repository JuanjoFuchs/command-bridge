"""An utterance that ASR returns EMPTY keeps its audio, so the next one can be diagnosed.

JJ, 2026-10-27 10:51: "sometimes this speech to text does not properly grab my words". At 10:52:41 a
4.9 s utterance reached ASR and came back with no text, and there was nothing to replay: the session WAV
is rewritten on every server start. magnus, 2026-10-28: keep empty-result audio, local only under
sessions/ (gitignored), capped at the last 20 clips or 7 days, oldest pruned.

Through the REAL `_emit`, with the recognizer stubbed to return nothing (as test_utterance_lane.py).
"""
import asyncio
import os
import time
import wave

import numpy as np
import pytest

from command_bridge import config, server


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    return st


def _emit(state, text, seconds=2.0):
    state.recognizer.transcribe = lambda _samples: text
    samples = (0.05 * np.sin(np.arange(int(config.TARGET_SR * seconds)) / 9)).astype(np.float32)

    async def go():
        await server._emit(state, (samples, 10.0, 10.0 + seconds), asyncio.get_running_loop())
    asyncio.run(go())


def _kept(state):
    d = os.path.join(config.session_dir(), "t.empty")
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


def test_an_empty_transcript_keeps_its_audio_as_a_wav(state):
    _emit(state, "")
    files = _kept(state)
    assert len(files) == 1 and files[0].endswith(".wav")
    with wave.open(os.path.join(config.session_dir(), "t.empty", files[0])) as w:
        assert w.getframerate() == config.TARGET_SR and w.getnchannels() == 1
        assert abs(w.getnframes() / w.getframerate() - 2.0) < 0.01


def test_a_heard_turn_keeps_nothing(state):
    _emit(state, "carry on then")
    assert _kept(state) == []


def test_the_store_keeps_the_newest_20_and_nothing_older_than_7_days(state, monkeypatch):
    d = os.path.join(config.session_dir(), "t.empty")
    os.makedirs(d)
    old = time.time() - 8 * 86400
    for i in range(25):
        p = os.path.join(d, f"2026-10-0{i % 9 + 1}-{i:02d}.wav")
        open(p, "wb").close()
        t = old if i == 0 else time.time() - 1000 + i
        os.utime(p, (t, t))
    _emit(state, "")
    files = _kept(state)
    assert len(files) == config.EMPTY_AUDIO_KEEP == 20
    assert "2026-10-01-00.wav" not in files          # the 8-day-old one is gone first
