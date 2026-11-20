"""Each addressed turn can keep its audio, so his corrections of a mishearing can be scored later.

lyra, building the Parakeet v3 test set (JJ, 2026-11-12 10:45: "why aren't we using version three, though?"):
his corrections are the best real-world test cases, a mishearing plus what he meant (11-09: "I said Antares"),
but every one was in a session WAV a restart had overwritten. magnus backlogged it (12:16:58); vela,
2026-11-13: build it DUMB (no correction detector), default OFF, since keeping his voice past a restart is
a privacy call for magnus and JJ.

When COMMAND_BRIDGE_KEEP_TURN_AUDIO=1, an ADDRESSED turn's audio is written to
sessions/<session>.turn-audio/<turn id>.wav (the file name is the link to the turn, so the published turn
schema is unchanged), newest TURN_AUDIO_KEEP and none older than TURN_AUDIO_DAYS. Speech not addressed to
an agent (someone else in the room) is never kept. Through the REAL `_emit`, as test_empty_audio_kept.py.
"""
import asyncio
import os
import time
import wave

import numpy as np
import pytest

from command_bridge import config, server, store


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", raising=False)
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


def _dir():
    return os.path.join(config.session_dir(), "t.turn-audio")


def _kept():
    return sorted(os.listdir(_dir())) if os.path.isdir(_dir()) else []


def test_off_by_default_nothing_is_kept(state):
    _emit(state, "hey claude carry on")
    assert store.read_turns("t")[-1]["addressed"] is True
    assert _kept() == []
    assert config.keep_turn_audio() is False


def test_on_an_addressed_turn_keeps_its_audio_under_its_turn_id(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")
    _emit(state, "hey claude carry on", seconds=2.5)
    turn = store.read_turns("t")[-1]
    assert _kept() == [f"{turn['id']}.wav"]
    with wave.open(os.path.join(_dir(), f"{turn['id']}.wav")) as w:
        assert w.getframerate() == config.TARGET_SR and w.getnchannels() == 1
        assert abs(w.getnframes() / w.getframerate() - 2.5) < 0.01
    assert set(turn) <= {"id", "session", "t_start", "t_end", "text", "addressed", "reason", "final", "wall",
                         "lane", "source", "speaker", "near"}, "the published turn schema is unchanged"


def test_speech_not_addressed_to_an_agent_is_never_kept(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")
    _emit(state, "carry on then")
    assert store.read_turns("t")[-1]["addressed"] is False
    assert _kept() == []


def test_the_store_keeps_the_newest_and_nothing_older_than_its_days(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")
    monkeypatch.setattr(config, "TURN_AUDIO_KEEP", 3)
    os.makedirs(_dir())
    for i, age_days in enumerate([30, 1, 1, 1]):
        p = os.path.join(_dir(), f"{900 + i}.wav")
        open(p, "wb").close()
        t = time.time() - age_days * 86400 + i
        os.utime(p, (t, t))
    _emit(state, "hey claude carry on")
    files = _kept()
    assert len(files) == 3 and "900.wav" not in files and "901.wav" not in files
    assert f"{store.read_turns('t')[-1]['id']}.wav" in files


def test_a_failed_write_never_breaks_the_turn(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(server.wave, "open", boom)
    _emit(state, "hey claude carry on")
    assert store.read_turns("t")[-1]["text"].endswith("carry on")


def test_the_setting_is_documented():
    assert "COMMAND_BRIDGE_KEEP_TURN_AUDIO" in {s["key"] for s in config.SETTINGS}
    env = open(os.path.join(os.path.dirname(config.__file__), "..", ".env.example"), encoding="utf-8").read()
    assert "COMMAND_BRIDGE_KEEP_TURN_AUDIO=" in env
