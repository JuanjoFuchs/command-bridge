"""COMMAND_BRIDGE_VOICEPRINT_MAX_S: the voiceprint embeds at most the middle N seconds of an utterance.

Why: the embedder's CPU memory pool keeps the size of the longest audio it has embedded (2026-11-13:
+131 MB at 15 s, +264 MB more at 30 s, flat after), so one long turn held the server's memory up until a
restart. 0, the default, must change nothing: the whole utterance, as before (vela, 2026-11-13)."""
import types

import numpy as np
import pytest

from command_bridge import voiceprint

SR = 16000


@pytest.fixture
def embedder(monkeypatch, tmp_path):
    fed = []

    class Stream:
        def accept_waveform(self, sample_rate, waveform):
            fed.append(np.array(waveform))

        def input_finished(self):
            pass

    ex = types.SimpleNamespace(create_stream=Stream, is_ready=lambda s: True,
                               compute=lambda s: [0.0] * 192)
    model = tmp_path / "titanet.onnx"
    model.write_bytes(b"x")
    e = voiceprint.Embedder(str(model))
    monkeypatch.setattr(e, "_ensure", lambda: ex)
    return e, fed


def _ramp(seconds):
    return np.arange(int(SR * seconds), dtype=np.float32)


def test_a_long_utterance_with_nothing_standing_out_is_cut_to_its_middle_n_seconds(embedder, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "10")
    e, fed = embedder
    x = np.full(30 * SR, 0.1, dtype=np.float32)
    x[1::2] = -0.1                                                       # one level throughout
    e.embed(x)
    assert fed[-1].size == 10 * SR
    assert voiceprint._loudest_start(x, 10 * SR, int(SR * voiceprint.VOICED_WINDOW_S)) == (x.size - 10 * SR) // 2
    silent = np.zeros(30 * SR, dtype=np.float32)
    assert voiceprint._loudest_start(silent, 10 * SR, 480) == (silent.size - 10 * SR) // 2, "digital silence too"


def _speech_at(seconds, at, speech_s=5.0):
    """`seconds` of near-silence (-60 dBFS) with `speech_s` of loud speech-like audio starting at `at`."""
    rng = np.random.default_rng(1)
    x = (0.001 * rng.standard_normal(int(SR * seconds))).astype(np.float32)
    s = int(SR * at)
    x[s:s + int(SR * speech_s)] += (0.3 * rng.standard_normal(int(SR * speech_s))).astype(np.float32)
    return x, s, s + int(SR * speech_s)


@pytest.mark.parametrize("at", [0.0, 35.0, 5.0])
def test_a_long_turn_is_scored_on_the_window_that_holds_his_words(embedder, monkeypatch, at):
    """40 s, 5 s of words at the start, at the end or early, silence around them: the scored 10 s must hold all
    of the words, not a quiet middle."""
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "10")
    e, fed = embedder
    x, s, end = _speech_at(40.0, at)
    e.embed(x)
    scored = fed[-1]
    assert scored.size == 10 * SR
    loud = float(np.sum(np.square(x[s:end], dtype=np.float64)))
    assert float(np.sum(np.square(scored, dtype=np.float64))) >= 0.99 * loud, "the words are in the scored window"


@pytest.mark.parametrize("burst_at", [2.0, 36.0])
def test_a_loud_burst_away_from_his_words_does_not_take_the_window(embedder, monkeypatch, burst_at):
    """A door or a dropped cup: half a second far louder than his voice, away from his words. By energy it would win
    the window and leave his words out; by voiced frames his seconds of speech win."""
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "10")
    e, fed = embedder
    x, s, end = _speech_at(40.0, 20.0, speech_s=4.0)
    x[s:end] *= 0.3                                                   # his words, quieter
    b = int(SR * burst_at)
    x[b:b + SR // 2] = 0.95 * np.sign(np.sin(np.arange(SR // 2) * 0.3))   # the burst
    e.embed(x)
    start = voiceprint._loudest_start(x, 10 * SR, int(SR * voiceprint.VOICED_WINDOW_S))
    assert start <= s and start + 10 * SR >= end, "the scored 10 s hold all of his words"
    assert np.array_equal(fed[-1], x[start:start + 10 * SR])


def test_the_capture_facts_describe_the_window_that_was_scored(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "10")
    x, s, end = _speech_at(40.0, 35.0)
    facts = voiceprint.capture_facts(voiceprint.scored_slice(x))
    whole = voiceprint.capture_facts(x)
    assert facts["rms_dbfs"] > whole["rms_dbfs"] and facts["voiced_frac"] > whole["voiced_frac"]


def test_an_utterance_shorter_than_the_cap_is_embedded_whole(embedder, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "10")
    e, fed = embedder
    e.embed(_ramp(4))
    assert fed[-1].size == 4 * SR


@pytest.mark.parametrize("value", ["0", "", None])
def test_zero_or_unset_embeds_the_whole_utterance(embedder, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", raising=False)
    else:
        monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", value)
    e, fed = embedder
    e.embed(_ramp(30))
    assert fed[-1].size == 30 * SR


@pytest.mark.parametrize("value", ["0.2", "0.5"])
def test_a_cap_below_the_enroll_minimum_is_raised_to_it(embedder, monkeypatch, value):
    """Live turns ENROLL into his gallery (server.py, after the score), so a cap under ENROLL_MIN_SECONDS would
    teach his voiceprint from fragments (mizar on 4a0b846)."""
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", value)
    e, fed = embedder
    e.embed(_ramp(30))
    assert fed[-1].size == int(SR * voiceprint.ENROLL_MIN_SECONDS)


@pytest.mark.parametrize("value", ["inf", "1e309", "nan", "-inf", "ten"])
def test_a_value_that_is_not_a_finite_number_means_whole(embedder, monkeypatch, value):
    """inf parsed to inf and int(sr * inf) raised in every embed; voice unmute swallows the error, so he could
    never unmute by voice (mizar on 4a0b846)."""
    monkeypatch.setenv("COMMAND_BRIDGE_VOICEPRINT_MAX_S", value)
    e, fed = embedder
    e.embed(_ramp(30))
    assert fed[-1].size == 30 * SR


def test_the_setting_is_registered_for_describe_and_config_show():
    from command_bridge import config
    assert any(s["key"] == "COMMAND_BRIDGE_VOICEPRINT_MAX_S" for s in config.SETTINGS)
