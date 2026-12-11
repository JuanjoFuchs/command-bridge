"""The live preview decodes the utterance from its onset, never the silent run-up the buffer keeps since the last turn.

The buffer holds everything since the last turn closed (up to MAX_UTTERANCE_MS), and until a piece commits the preview
decodes `snapshot()` every PARTIAL_INTERVAL_S. A two-second utterance after a quiet minute was decoded as 70 s of audio,
over and over, and that one long decode grew the recognizer's GPU memory by 1 GiB. Pure: synthetic arrays, no model.
"""
import numpy as np

from command_bridge import asr, config

SR = config.TARGET_SR


def _speech(n, level=0.2, seed=0):
    return (np.random.RandomState(seed).randn(n) * level).astype(np.float32)


def _quiet(n, level=0.001, seed=1):
    return (np.random.RandomState(seed).randn(n) * level).astype(np.float32)


def _after_a_quiet_minute(b):
    for _ in range(600):                                          # 60 s of room sound, in 0.1 s chunks
        assert b.feed(_quiet(SR // 10)) is None
    assert b.seconds_buffered >= 59, "the run-up is in the buffer: that is what the preview must leave out"
    for i in range(20):                                           # 2 s of speech, still going
        assert b.feed(_speech(SR // 10, seed=10 + i)) is None


def test_the_preview_gets_the_speech_and_its_preroll_not_the_quiet_minute_before_it():
    b = asr.UtteranceBuffer()
    _after_a_quiet_minute(b)
    snap = b.snapshot()
    assert snap is not None
    assert 2.0 <= snap.size / SR <= 2.0 + b.preroll_samples / SR + 0.1, snap.size / SR


def test_the_preview_starts_where_the_finished_turn_starts():
    b = asr.UtteranceBuffer()
    _after_a_quiet_minute(b)
    snap = b.snapshot()
    assert snap is not None
    out = None
    for _ in range(int(config.END_OF_UTTERANCE_MS / 100) + 40):
        out = b.feed(_quiet(SR // 10, seed=99))
        if out is not None:
            break
    assert out is not None, "the turn closes"
    samples = out[0]
    assert np.array_equal(samples[:snap.size], snap), "the preview is the turn's own start, sample for sample"


def test_speech_from_the_first_sample_previews_from_index_0():
    # Onset minus the preroll is negative here: the preview must clamp to the buffer's start, not
    # index from its end and hand back only the tail.
    b = asr.UtteranceBuffer()
    fed = [_speech(SR // 10, seed=40 + i) for i in range(10)]   # 1 s of speech, from sample 0
    for chunk in fed:
        assert b.feed(chunk) is None
    snap = b.snapshot()
    assert snap is not None
    whole = np.concatenate(fed)
    assert snap.size == whole.size, (snap.size, whole.size)
    assert np.array_equal(snap, whole), "the preview starts at index 0"


def test_no_speech_yet_no_preview():
    b = asr.UtteranceBuffer()
    for _ in range(50):
        b.feed(_quiet(SR // 10))
    assert b.snapshot() is None
