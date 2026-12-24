"""The phonon voice backend: Gradium's Phonon through the `ptts` package.

What the backend owes and these hold it to:
the default voice is Edwin; a clip is the model's audio per speech piece, STRETCHED to his speed (the model has no
rate control) with the gaps between pieces left at his pause; no word timings are ever estimated; an unknown voice
is refused; and a missing package is a named reason, never a crash. The model itself is stood in for: no download.
"""
import sys
import types

import numpy as np
import pytest

from command_bridge import config, tts

RATE = 24000


class FakePhonon:
    """Stands in for `ptts.TTS`: one second of a 200 Hz tone per piece, and it records what it was asked."""
    sample_rate = RATE

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.asked: list[tuple[str, str | None]] = []

    def synth(self, text, *, voice=None):
        self.asked.append((text, voice))
        t = np.arange(RATE, dtype=np.float32) / RATE
        return (0.5 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)


@pytest.fixture
def phonon(monkeypatch):
    made = []

    def make(**kwargs):
        made.append(FakePhonon(**kwargs))
        return made[-1]

    fake = types.SimpleNamespace(
        TTS=make, DEFAULT_VOICE_CATALOG="hf://x/y",
        catalog_voices=lambda _c: [{"name": "Edwin", "language": "en"}, {"name": "Hugh", "language": "en"},
                                   {"name": "Lucia", "language": "es"}])
    monkeypatch.setitem(sys.modules, "ptts", fake)
    monkeypatch.setenv("COMMAND_BRIDGE_TTS", "phonon")
    monkeypatch.delenv("COMMAND_BRIDGE_PHONON_VOICE", raising=False)
    monkeypatch.delenv("COMMAND_BRIDGE_PHONON_MODEL", raising=False)
    monkeypatch.setattr(tts, "_PHONON", tts._ResidentPhonon())
    return made


def _seconds(pcm: bytes) -> float:
    return len(pcm) / 2 / RATE


def test_the_default_voice_is_edwin_and_the_model_is_loaded_once(phonon):
    assert config.phonon_voice() == "Edwin"
    tts._PHONON.synthesize("One.", None, 1.0, 0.0)
    tts._PHONON.synthesize("Two.", None, 1.0, 0.0)
    assert len(phonon) == 1, "the model is held resident, not loaded per reply"
    assert phonon[0].kwargs["voice"] == "Edwin" and phonon[0].kwargs["lang"] == "en"
    assert phonon[0].kwargs["rewrites"] == "all", "numbers, times and dates are read out"


def test_his_speed_is_a_stretch_of_the_models_audio(phonon):
    """The model speaks at its own pace; 2x is half the samples, not a model setting."""
    native, rate = tts._PHONON.synthesize("One sentence.", None, 1.0, 0.0)
    fast, _ = tts._PHONON.synthesize("One sentence.", None, 2.0, 0.0)
    assert rate == RATE
    assert _seconds(native) == pytest.approx(1.0, abs=0.01)
    assert _seconds(fast) == pytest.approx(0.5, abs=0.02)


def test_the_gap_between_sentences_is_his_pause_and_is_not_stretched(phonon):
    one, _ = tts._PHONON.synthesize("First.", None, 2.0, 0.4)
    two, _ = tts._PHONON.synthesize("First. Second.", None, 2.0, 0.4)
    assert len(phonon[0].asked) == 3, "each sentence is its own piece"
    assert _seconds(two) == pytest.approx(2 * _seconds(one) + 0.4, abs=0.03)


def test_synthesize_goes_through_phonon_and_declines_word_timings(phonon):
    pcm, sr, schedule = tts.synthesize_timed("Hello there.", timings=True)
    assert sr == RATE and len(pcm) > RATE
    assert schedule is None, "phonon has no per-word durations: declined, never estimated"


def test_an_unknown_voice_is_refused_and_a_catalog_voice_is_passed_on(phonon):
    with pytest.raises(tts.TTSError, match="unknown phonon voice"):
        tts.synthesize("Hello.", voice="Nobody")
    tts.synthesize("Hello.", voice="Hugh")
    assert phonon[0].asked[-1][1] == "Hugh"
    assert tts.list_voices() == ["Edwin", "Hugh"], "the English voices only"


def test_a_missing_package_is_a_named_reason(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_TTS", "phonon")
    monkeypatch.setitem(sys.modules, "ptts", None)          # `import ptts` raises ImportError
    monkeypatch.setattr(tts, "_PHONON", tts._ResidentPhonon())
    with pytest.raises(tts.TTSError, match=r"command-bridge\[phonon\]"):
        tts.synthesize("Hello.")
    assert "ptts" in (tts.cannot_speak() or "")
    assert tts.available().startswith("phonon (unavailable")


def test_a_reply_streams_piece_by_piece_and_renders_only_what_it_has_yielded(phonon):
    """The first word does not wait for the whole clip to render."""
    stream = tts.synthesize_stream("First one. Second one. Third one.", speed=1.0, pause=0.4)
    first, rate = next(stream)
    assert rate == RATE
    assert len(phonon[0].asked) == 1, "the first piece plays before the second is rendered"
    assert _seconds(first) == pytest.approx(config.CHIME_LEADING_SILENCE_S + 1.0 + 0.4, abs=0.03)
    assert len(list(stream)) == 2


def test_the_streamed_pieces_add_up_to_the_whole_clip(phonon):
    text = "First one. Second one, with a clause; and more. Third one."
    whole, _ = tts.synthesize(text, speed=1.85, pause=0.5)
    pieces = [pcm for pcm, _ in tts.synthesize_stream(text, speed=1.85, pause=0.5)]
    assert len(pieces) > 1
    a = np.frombuffer(whole, dtype="<i2").astype(int)
    b = np.frombuffer(b"".join(pieces), dtype="<i2").astype(int)
    assert len(a) == len(b), "every word, gap and pad, once"
    # The de-esser runs per piece, so a few milliseconds at a piece's edge may differ slightly; nothing else may.
    off = np.abs(a - b)
    assert (off > 1).mean() < 0.01 and off.max() < 0.05 * np.abs(a).max()


def test_a_short_opening_joins_the_next_piece(phonon, monkeypatch):
    """At 2x the stand-in's piece is 0.5 s, under the floor: "Yes." alone would run out before the next is ready."""
    monkeypatch.setattr(config, "PHONON_FIRST_CHUNK_S", 0.7)
    stream = tts.synthesize_stream("Yes. Second one. Third one.", speed=2.0, pause=0.0)
    first, _ = next(stream)
    assert len(phonon[0].asked) == 2
    assert _seconds(first) == pytest.approx(config.CHIME_LEADING_SILENCE_S + 1.0, abs=0.04)
    assert len(list(stream)) == 1


def test_a_reply_shorter_than_the_floor_still_plays_once_and_whole(phonon):
    pieces = list(tts.synthesize_stream("Yes.", speed=2.0, pause=0.5))
    whole, _ = tts.synthesize("Yes.", speed=2.0, pause=0.5)
    assert [p for p, _ in pieces] == [whole]


def test_a_streamed_clip_keeps_the_voice_it_was_asked_for(phonon):
    list(tts.synthesize_stream("One here. Two here.", voice="Hugh", speed=1.0))
    assert [v for _, v in phonon[0].asked] == ["Hugh", "Hugh"]
    with pytest.raises(tts.TTSError, match="unknown phonon voice"):
        next(tts.synthesize_stream("One here.", voice="Nobody"))


def test_the_pause_after_the_opening_counts_toward_the_floor(phonon):
    """0.5 s of speech and a 0.4 s pause keep him busy for 0.9 s, over the 0.7 s floor: it plays alone."""
    stream = tts.synthesize_stream("Yes. Second one.", speed=2.0, pause=0.8)       # 0.8 at native pace is 0.4 at 2x
    first, _ = next(stream)
    assert len(phonon[0].asked) == 1
    assert _seconds(first) == pytest.approx(config.CHIME_LEADING_SILENCE_S + 0.9, abs=0.04)


def test_the_floor_is_phonons_alone(monkeypatch):
    """Kokoro renders its first piece in 0.2 s and still starts on it, however short."""
    monkeypatch.setenv("COMMAND_BRIDGE_TTS", "kokoro")
    monkeypatch.setattr(tts, "_resolve_kokoro_voice", lambda v: "bm_daniel")
    asked = []

    def synth(piece, voice, speed, pause):
        asked.append(piece)
        return b"\x01\x00" * (RATE // 5), RATE, None                              # 0.2 s a piece
    monkeypatch.setattr(tts._KOKORO, "synthesize", synth)
    next(tts.synthesize_stream("Yes. Second one.", speed=1.0, pause=0.0))
    assert len(asked) == 1
