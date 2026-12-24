"""Capture facts on every `voice_scored` stamp: numbers about the audio the voiceprint scored, never the audio.

A turn of his own, on the phone app's speakerphone,
scored 0.008 and was dropped by the stranger veto; on the phone app 6.4% of his turns score under 0.1 against 1.2% on
other mics, and nothing in the log could say whether the audio was degraded (no audio is kept: his voice is a privacy
call). So each voice_scored stamp carries the level (RMS in dBFS, peak), the share clipped, the share exactly zero,
the share of 30 ms windows above the silence floor, the largest gap between the page's frames inside the utterance,
and how the utterance closed (the segmenter, or a flush: a stale close, a mute, a switch, a dropped socket).
"""
import asyncio

import numpy as np
import pytest

from command_bridge import config, server, voiceprint

RATE = 16000


def test_a_clean_tone_reads_its_level_and_nothing_wrong():
    t = np.arange(RATE * 2) / RATE
    f = voiceprint.capture_facts(0.5 * np.sin(2 * np.pi * 220 * t).astype(np.float32))
    assert f["rms_dbfs"] == pytest.approx(-9.0, abs=0.1)
    assert f["peak"] == pytest.approx(0.5, abs=0.001)
    assert f["clipped_frac"] == 0.0 and f["zero_frac"] < 0.01 and f["voiced_frac"] == 1.0


def test_digital_silence_reads_as_all_zero_and_unvoiced_with_no_level():
    f = voiceprint.capture_facts(np.zeros(RATE, dtype=np.float32))
    assert f["zero_frac"] == 1.0 and f["voiced_frac"] == 0.0 and f["rms_dbfs"] is None and f["peak"] == 0.0


def test_a_clipped_capture_says_how_much():
    x = np.full(RATE, 0.3, dtype=np.float32)
    x[: RATE // 4] = 1.0
    x[RATE // 4: RATE // 2] = -1.0
    assert voiceprint.capture_facts(x)["clipped_frac"] == pytest.approx(0.5, abs=0.001)


def test_half_speech_half_silence_is_half_voiced():
    t = np.arange(RATE) / RATE
    x = np.concatenate([0.3 * np.sin(2 * np.pi * 200 * t), np.zeros(RATE)]).astype(np.float32)
    assert voiceprint.capture_facts(x)["voiced_frac"] == pytest.approx(0.5, abs=0.02)


def test_no_samples_is_no_facts():
    assert voiceprint.capture_facts(np.zeros(0, dtype=np.float32)) is None


# ---- on the stamp, through the real _emit (the recognizer and the embedder stood in for) ---------------------------

@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    model = tmp_path / "titanet.onnx"
    model.write_bytes(b"x")
    st.embedder.model_path = str(model)
    return st


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    return got


def _emit(state, monkeypatch, samples, opened=None):
    state.recognizer.transcribe = lambda _s: "in this case I like B"
    monkeypatch.setattr(state.embedder, "embed", lambda _s: np.ones(192, dtype=np.float32))
    monkeypatch.setattr(voiceprint, "match_profile", lambda _e: (config.owner_name(), 0.008, "solocast"))

    async def go():
        await server._emit(state, (samples, 0.0, len(samples) / RATE), asyncio.get_running_loop(), opened=opened)
    asyncio.run(go())


def _scored(stamps):
    return [kw for stage, kw in stamps if stage == "voice_scored"][-1]


def test_every_voice_score_carries_the_capture_facts_and_how_the_turn_closed(state, monkeypatch, stamps):
    t = np.arange(RATE * 2) / RATE
    state.utt_frame_gap_max = 0.42
    _emit(state, monkeypatch, (0.5 * np.sin(2 * np.pi * 220 * t)).astype(np.float32))
    cap = _scored(stamps)["capture"]
    assert cap["rms_dbfs"] == pytest.approx(-9.0, abs=0.1) and cap["voiced_frac"] == 1.0
    assert cap["frame_gap_max_s"] == 0.42 and cap["closed"] == "segmenter" and "frames_quiet_s" not in cap


def test_a_turn_the_page_cut_off_says_it_was_flushed_and_how_long_the_frames_had_been_quiet(state, monkeypatch, stamps):
    """Turn 27325's shape: the page stopped sending mid-sentence and the stale closer flushed it."""
    import time
    state.buffer.feed(np.zeros(160, dtype=np.float32))
    monkeypatch.setattr(state.buffer, "flush", lambda: (np.full(RATE, 0.2, dtype=np.float32), 0.0, 1.0))
    state.last_audio_at = time.monotonic() - 4.3
    closed = server._close_utterance(state)
    _emit(state, monkeypatch, closed[0][0], opened=server._closed_turn(state))
    cap = _scored(stamps)["capture"]
    assert cap["closed"] == "flush" and cap["frames_quiet_s"] == pytest.approx(4.3, abs=0.2)


def test_a_flush_with_nothing_open_does_not_mark_the_next_clean_turn(state, monkeypatch, stamps):
    """A mute (or a switch, a stale tick, a socket close) with nothing open used to set "flush", and
    the next turn the segmenter closed read closed flush with an old quiet time."""
    import time
    state.last_audio_at = time.monotonic() - 30.0
    assert server._close_utterance(state) is None, "nothing was open"
    t = np.arange(RATE * 2) / RATE
    _emit(state, monkeypatch, (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32))
    cap = _scored(stamps)["capture"]
    assert cap["closed"] == "segmenter" and "frames_quiet_s" not in cap


def test_the_facts_describe_the_slice_the_voiceprint_scored_and_the_whole_turn_beside_it(state, monkeypatch, stamps):
    """With COMMAND_BRIDGE_VOICEPRINT_MAX_S set, embed scores only one window, so facts of the
    whole turn could call a clean scored slice degraded, or the other way round."""
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "2")
    t = np.arange(RATE * 2) / RATE
    speech = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    quiet = np.zeros(RATE * 2, dtype=np.float32)
    _emit(state, monkeypatch, np.concatenate([quiet, speech, quiet]))
    cap = _scored(stamps)["capture"]
    assert cap["scored_s"] == 2.0 and cap["voiced_frac"] == 1.0 and cap["zero_frac"] < 0.01
    assert cap["whole_turn"]["voiced_frac"] == pytest.approx(1 / 3, abs=0.02)
    assert cap["whole_turn"]["zero_frac"] == pytest.approx(2 / 3, abs=0.02)


def test_embed_scores_the_same_slice_the_facts_describe(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "2")
    x = np.arange(RATE * 6, dtype=np.float32)
    s = voiceprint.scored_slice(x)
    assert s.size == RATE * 2 and s[0] == RATE * 4, "the loudest 2 s: a rising ramp's end"
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "0")
    assert voiceprint.scored_slice(x).size == x.size


def test_the_largest_gap_between_frames_inside_an_utterance_is_kept_and_reset_at_its_close(state, monkeypatch):
    import types
    monkeypatch.setattr(state.hub, "buffer", types.SimpleNamespace(utterance_open=True))  # the hub owns it (pytest 9.2 undo)
    state.last_audio_at = 100.0
    server._note_frame_gap(state, 100.02)
    state.last_audio_at = 100.02
    server._note_frame_gap(state, 101.52)              # a 1.5 s hole in the middle of his sentence
    state.last_audio_at = 101.52
    server._note_frame_gap(state, 101.54)
    assert state.utt_frame_gap_max == pytest.approx(1.5)
    opened = server._closed_turn(state)
    assert opened["capture"]["frame_gap_max_s"] == 1.5 and state.utt_frame_gap_max == 0.0


def test_the_real_frame_path_records_a_stall_in_the_middle_of_his_sentence(monkeypatch, tmp_path):
    """Through `_on_audio` itself, on a fake clock: speech-like frames, a 1.5 s hole with no frames, more speech."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState("m", token=None)
    st.embedder.model_path = str(tmp_path / "none.onnx")
    st.recognizer.transcribe = lambda _s: "words"
    st.clients.add(object())
    st.capturing = True
    st.channel_open = True
    clock = {"t": 1000.0}
    monkeypatch.setattr(server.time, "monotonic", lambda: clock["t"])
    rnd = np.random.RandomState(0)
    step = int(config.TARGET_SR * 0.02)

    def frames(seconds, level):
        x = (np.clip(rnd.randn(int(config.TARGET_SR * seconds)) * level, -1, 1) * 32767).astype("<i2").tobytes()
        return [x[i:i + step * 2] for i in range(0, len(x), step * 2)]

    async def go():
        loop = asyncio.get_running_loop()
        for f in frames(1.0, 0.001) + frames(1.0, 0.2):
            clock["t"] += 0.02
            await server._on_audio(st, f, loop)
        assert getattr(st.buffer, "utterance_open", False), "the speech opened an utterance"
        clock["t"] += 1.5                                  # the page sends nothing for 1.5 s mid-sentence
        for f in frames(0.2, 0.2):
            clock["t"] += 0.02
            await server._on_audio(st, f, loop)
    asyncio.run(go())
    assert st.utt_frame_gap_max == pytest.approx(1.52, abs=0.01)


def test_a_gap_before_the_utterance_opens_is_not_its_gap(state, monkeypatch):
    import types
    monkeypatch.setattr(state.hub, "buffer", types.SimpleNamespace(utterance_open=False))  # the hub owns it (pytest 9.2 undo)
    state.last_audio_at = 100.0
    server._note_frame_gap(state, 160.0)               # a minute of silence between turns, frames not sent
    assert state.utt_frame_gap_max == 0.0


def test_no_audio_is_kept_anywhere_by_it(state, monkeypatch, stamps, tmp_path):
    """Numbers only: the stamp holds no samples, and nothing new is written beside the log."""
    before = {p.name for p in tmp_path.rglob("*")}
    _emit(state, monkeypatch, np.full(RATE, 0.2, dtype=np.float32))
    cap = _scored(stamps)["capture"]
    assert all(isinstance(v, (int, float, str)) or v is None for v in cap.values())
    assert not any(p.suffix == ".wav" for p in tmp_path.rglob("*") if p.name not in before)
