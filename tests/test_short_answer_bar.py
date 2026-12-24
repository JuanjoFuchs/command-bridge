"""His short answers are taken as his at a lower voiceprint score than his sentences.

Outside the conversation window a turn is his only at the full bar, and a word or two gives the embedder little of a
voice, so short answers have a lower one. Every case here is made up.
"""
from __future__ import annotations

import pytest

from command_bridge import config, voiceprint

# (score, words), made up: short answers just under the 0.50 bar, which are his, and longer turns there, which stay
# refused: the lower bar is for short answers only.
HIS_REFUSED = [(score, words) for score in (0.40, 0.44, 0.47) for words in (1, 2, 3, 4)]
HIS_LONG_REFUSED = [(0.41, 5), (0.44, 15), (0.47, 30)]
# other people's speech, far under both bars, short and long
OTHERS = [(score, words) for score in (0.02, 0.09, 0.16) for words in (1, 2, 5, 30)]


def decide(score: float, words: int, wake: bool = False, grant: str | None = None):
    return voiceprint.should_address(wake, "me", score, owner="me", grant=grant, scored=True, words=words)


@pytest.mark.parametrize("score, words", HIS_REFUSED)
def test_each_short_answer_of_his_the_bar_refused_is_taken(score, words):
    assert decide(score, words) == (True, f"voice-short:{score:.2f}")


@pytest.mark.parametrize("score, words", HIS_LONG_REFUSED)
def test_a_longer_turn_still_needs_the_full_bar(score, words):
    assert decide(score, words) == (False, "not-addressed")


@pytest.mark.parametrize("score, words", OTHERS)
def test_other_peoples_speech_stays_refused(score, words):
    assert decide(score, words)[0] is False
    assert decide(score, words, wake=True, grant="window")[0] is False      # nor does the window take it


def test_a_turn_with_no_score_or_no_words_keeps_the_full_bar():
    assert voiceprint.should_address(False, "me", 0.45, owner="me", scored=False, words=2) == (False, "not-addressed")
    assert voiceprint.should_address(False, "me", 0.45, owner="me", scored=True, words=None) == (False, "not-addressed")
    assert voiceprint.should_address(False, "me", 0.45, owner="me", scored=True, words=0) == (False, "not-addressed")


def test_someone_else_enrolled_is_never_taken_as_him():
    assert voiceprint.should_address(False, "sam", 0.45, owner="me", scored=True, words=2)[0] is False


def test_a_sentence_at_the_full_bar_reads_as_before():
    assert decide(0.80, 30) == (True, "voice:0.80")


@pytest.mark.parametrize("raw, want", [("0.50", 0.50), ("0.45", 0.45), ("0.9", 0.50), ("0.05", 0.21),
                                       ("nan", 0.40), ("x", 0.40)])
def test_the_setting_stays_between_the_stranger_line_and_the_full_bar(monkeypatch, raw, want):
    monkeypatch.setenv("COMMAND_BRIDGE_SHORT_TURN_VOICE_MIN", raw)
    assert config.short_turn_voice_min() == pytest.approx(want)


def test_the_full_bar_as_the_setting_turns_it_off(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_SHORT_TURN_VOICE_MIN", "0.50")
    assert decide(0.45, 2) == (False, "not-addressed")
