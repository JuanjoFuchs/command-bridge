"""A closed turn waits in the session's queue (4b4ff2c), so what it knows about itself is taken AT the close.

found on 4b4ff2c (vela): (1) nothing pinned the mic profile at the close. Page A closes his line, page B's
frames arrive before the worker reaches the turn, and the voiceprint must still score and learn it against A's mic.
(2) `utterance_end` fired when the worker reached the turn, so `command-bridge timing` started each exchange late and
the wait in the queue vanished from his measured latency. It fires at the close now, and the wait shows as its own
step, `turn_started`.

The real `_on_audio`, `_queue_turn` and `_emit`; the recognizer, the embedder and enrolment are stood in for.
"""
import asyncio

import numpy as np
import pytest

from command_bridge import asr as asr_mod
from command_bridge import config, server, voiceprint

SR = config.TARGET_SR
FRAME = SR // 50


class _Sock:
    def __init__(self, name):
        self.name = name

    async def send_json(self, *_a, **_k):
        return None

    async def send_str(self, *_a, **_k):
        return None


class _VoiceCheck:
    def never_voiced(self, _b): return False
    def update(self, _b): return None
    def verdict(self, _b): return True
    def voice_stopped(self, _b): return None
    def reset(self): return None


def _line() -> np.ndarray:
    """1 s of quiet, 1.5 s of a voiced tone, 2.5 s of quiet: one closed utterance."""
    t = np.arange(int(1.5 * SR)) / SR
    voice = (0.35 * np.sin(2 * np.pi * 180 * t)).astype(np.float32)
    quiet = np.zeros(SR, dtype=np.float32)
    return np.concatenate([quiet, voice, np.zeros(int(2.5 * SR), dtype=np.float32)])


def _pcm(x: np.ndarray) -> bytes:
    return (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()


@pytest.fixture
def room(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.channel_open = True
    st.buffer = asr_mod.UtteranceBuffer(turn_detector=None)
    st.voice_check = _VoiceCheck()
    monkeypatch.setattr(st, "capture", lambda _s: None)
    fake_model = tmp_path / "titanet.onnx"
    fake_model.write_bytes(b"x")
    st.embedder.model_path = str(fake_model)
    st.recognizer.transcribe = lambda *_a, **_k: "hey magnus check the build"
    monkeypatch.setattr(st.embedder, "embed", lambda _s: np.ones(192, dtype=np.float32))
    monkeypatch.setattr(voiceprint, "match_profile", lambda _e: ("me", 0.9, "me/desk"))
    enrolled: list = []
    monkeypatch.setattr(voiceprint, "enroll", lambda name, emb, profile=None, **_k: enrolled.append(profile) or {})

    async def nothing(*_a, **_k):
        return None
    for name in ("_maybe_barge", "_release_live_hold"):
        monkeypatch.setattr(server, name, nothing)
    monkeypatch.setattr(server, "_maybe_commit", lambda *_a: None)
    monkeypatch.setattr(server, "_maybe_partial", lambda *_a: None)
    monkeypatch.setattr(config, "voice_close_enabled", lambda: False)
    monkeypatch.setattr(config, "transcribing_cue_enabled", lambda: False)
    stamps: list = []
    real = server.timing.stamp
    monkeypatch.setattr(server.timing, "stamp", lambda s, stage, **kw: (stamps.append((stage, kw)), real(s, stage, **kw)))
    a, b = _Sock("A"), _Sock("B")
    for ws, profile, device in ((a, "desk", "desk mic"), (b, "phone", "phone mic")):
        st.clients.add(ws)
        st.client_srs[ws] = SR
        st.client_profiles[ws] = profile
        st.client_devices[ws] = device
    return st, a, b, stamps, enrolled


def _close_on_a_then_b_sends(st, a, b):
    """Page A's line closes; page B's frames arrive before the worker has reached the turn."""
    async def go():
        loop = asyncio.get_running_loop()
        x = _line()
        for i in range(0, x.size - FRAME + 1, FRAME):
            await server._on_audio(st, _pcm(x[i:i + FRAME]), loop, a)
        assert st.speech_pending == 1, "fixture: A's line closed and waits for the worker"
        for _ in range(10):
            await server._on_audio(st, _pcm(np.zeros(FRAME, dtype=np.float32)), loop, b)
        assert st.voice_profile == "phone", "fixture: B's frames moved the session's latest mic"
        await server._turns_settled(st)
    asyncio.run(go())


def test_the_voiceprint_scores_and_learns_against_the_mic_that_closed_the_turn(room):
    st, a, b, stamps, enrolled = room
    _close_on_a_then_b_sends(st, a, b)
    scored = [kw for stage, kw in stamps if stage == "voice_scored"]
    assert scored and scored[0]["mic"] == "desk" and scored[0]["device"] == "desk mic", scored
    assert enrolled == ["desk"], enrolled


def test_each_turns_stamps_carry_the_id_it_was_given_at_its_close(room, monkeypatch):
    """`command-bridge timing` groups a turn's stages by this id, so two overlapping turns
    no longer read as one. Two lines close back to back, the second before the worker has reached the first.

    Two TURNS, so joining is off: with it on (the default, and what a checkout with no settings file gets), the first
    line is held while the second is already closed, and the two are logged as one joined turn (test_turn_join.py
    owns that case). Pinned here rather than left to whatever the machine's settings file says."""
    monkeypatch.setenv("COMMAND_BRIDGE_TURN_JOIN", "0")
    st, a, b, stamps, _enrolled = room

    async def go():
        loop = asyncio.get_running_loop()
        x = np.concatenate([_line(), _line()])
        for i in range(0, x.size - FRAME + 1, FRAME):
            await server._on_audio(st, _pcm(x[i:i + FRAME]), loop, a)
        assert st.speech_pending == 2, "fixture: both lines closed before the worker ran"
        await server._turns_settled(st)
    asyncio.run(go())
    written = server.timing.read(st.session)                 # the log itself: the id is added inside `stamp`
    per_stage = {stage: [ev.get("utt") for ev in written if ev.get("stage") == stage]
                 for stage in ("utterance_end", "turn_started", "transcribed", "turn_logged")}
    ids = per_stage["utterance_end"]
    assert len(ids) == 2 and None not in ids and ids[0] != ids[1], per_stage
    assert all(v == ids for v in per_stage.values()), per_stage
    assert all(str(i).startswith(server.timing.BOOT + ".") for i in ids), ("unique across restarts", ids)


def test_utterance_end_is_stamped_at_the_close_and_the_queue_wait_is_its_own_step(room):
    st, a, b, stamps, _enrolled = room
    _close_on_a_then_b_sends(st, a, b)
    order = [stage for stage, _kw in stamps if stage in ("utterance_end", "turn_started", "transcribed")]
    assert order == ["utterance_end", "turn_started", "transcribed"], order
    end = next(kw for stage, kw in stamps if stage == "utterance_end")
    assert end["mic"] == "desk mic" and end["socket"] and end["audio_s"] > 1, end
    started = next(kw for stage, kw in stamps if stage == "turn_started")
    assert started["waited_ms"] >= 0, started
    # And B's frames, read after the close, came AFTER utterance_end in the log: the exchange starts at the close.
    i_end = next(i for i, (stage, _kw) in enumerate(stamps) if stage == "utterance_end")
    i_started = next(i for i, (stage, _kw) in enumerate(stamps) if stage == "turn_started")
    assert i_end < i_started
