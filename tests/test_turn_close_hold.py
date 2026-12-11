"""Turns that close mid-thought: the early exit is not taken while the words heard so far end on a filler or a
joining word, and every close stamps what the turn model said at each ask and the silence it closed on.

The early exit closes most of his turns after 0.8 to 1.5 s of quiet, and the turns he had to repeat were closed
mid-thought. The words of the preview already say when a pause is him thinking ("and", "um"), with no model. The
turn model stays INJECTED, as in test_turndetect.py: no download, a fake answers.
"""
from types import SimpleNamespace

import numpy as np

from command_bridge import asr, config, server, turndetect

SR = config.TARGET_SR


def speech(seconds: float, level: float = 0.25) -> np.ndarray:
    """Speech-shaped audio (bursts with gaps): see test_turndetect.speech for why a constant tone is not speech."""
    rng = np.random.default_rng(1)
    n = int(SR * seconds)
    t = np.arange(n, dtype=np.float32) / SR
    envelope = (np.sin(2 * np.pi * 4.0 * t) ** 2) ** 2
    return (rng.standard_normal(n).astype(np.float32) * level * envelope).astype(np.float32)


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(SR * seconds), dtype=np.float32)


def feed_all(buf, chunks):
    """Feed in 100 ms pieces, as the server does. -> (first completed utterance, seconds fed when it closed)."""
    out, at, fed = None, None, 0
    for chunk in chunks:
        step = int(SR * 0.1)
        for i in range(0, chunk.size, step):
            piece = chunk[i:i + step]
            fed += piece.size
            got = buf.feed(piece)
            if got is not None and out is None:
                out, at = got, fed / SR
    return out, at


EARLY_ONLY = config.END_OF_UTTERANCE_MS / 1000 - 0.15
"""Past the early-exit floor but short of the timer: only the early exit can close a turn inside it."""


def test_the_hold_words_are_the_ones_the_lead_named():
    assert config.TURN_HOLD_WORDS == {"um", "uh", "and", "the", "to", "of", "a", "or", "but", "so", "because"}


def test_a_turn_whose_words_end_on_a_joining_word_is_not_closed_early():
    buf = asr.UtteranceBuffer(turn_detector=lambda s: True, latest_words=lambda: "On number five and")
    got, _ = feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
    assert got is None, "a confident model must not close a turn that ends on 'and'"


def test_a_held_turn_closes_at_the_normal_end_silence_never_later():
    buf = asr.UtteranceBuffer(turn_detector=lambda s: True, latest_words=lambda: "On number five, um")
    plain = asr.UtteranceBuffer(turn_detector=None)
    got, at = feed_all(buf, [speech(1.0), silence(config.END_OF_UTTERANCE_MS / 1000 + 1.0)])
    _, at_plain = feed_all(plain, [speech(1.0), silence(config.END_OF_UTTERANCE_MS / 1000 + 1.0)])
    assert got is not None and buf.last_end_reason == "model-complete"
    assert at == at_plain, "held, it closes exactly where a turn with no model closes"


def test_a_turn_that_ends_on_any_other_word_still_closes_early():
    buf = asr.UtteranceBuffer(turn_detector=lambda s: True, latest_words=lambda: "Stop the poller.")
    got, _ = feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
    assert got is not None and buf.last_end_reason == "model-early"
    assert buf.last_close["held_for"] is None


def test_case_and_punctuation_do_not_hide_a_hold_word():
    for words in ("Let's do it AND", "first, the...", "Um.", "I think so, because,"):
        buf = asr.UtteranceBuffer(turn_detector=lambda s: True, latest_words=lambda w=words: w)
        got, _ = feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
        assert got is None, words


def test_no_words_yet_or_no_reader_closes_early_as_today():
    for reader in (None, lambda: None, lambda: ""):
        buf = asr.UtteranceBuffer(turn_detector=lambda s: True, latest_words=reader)
        got, _ = feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
        assert got is not None and buf.last_end_reason == "model-early"


def test_every_close_records_each_ask_and_the_silence_it_closed_on():
    probs = iter([0.91, 0.93, 0.95, 0.97])
    last = {"p": None}

    def detector(samples):
        last["p"] = next(probs)
        return True

    buf = asr.UtteranceBuffer(turn_detector=detector, turn_prob=lambda: last["p"],
                              latest_words=lambda: "We could try that and")
    got, _ = feed_all(buf, [speech(1.0), silence(config.END_OF_UTTERANCE_MS / 1000 + 0.3)])
    assert got is not None
    close = buf.last_close
    assert close["held_for"] == "and"
    asks = close["asks"]
    assert [a["prob"] for a in asks] == [0.91, 0.93, 0.95][:len(asks)] and len(asks) >= 2
    assert [a["kind"] for a in asks][:-1] == ["early"] * (len(asks) - 1) and asks[-1]["kind"] == "end"
    assert all(asks[i]["silence_ms"] < asks[i + 1]["silence_ms"] for i in range(len(asks) - 1))
    assert close["trailing_silence_ms"] >= config.END_OF_UTTERANCE_MS


def test_the_trial_floor_lets_no_confidence_close_a_turn_before_1_2_s_of_quiet():
    """The trial he approved: 800 -> 1200 ms. A confident model at 1.1 s of quiet waits; between 1.2 s and the
    1.5 s end silence the early exit can still fire once."""
    assert config.TURN_MIN_SILENCE_MS == 1200
    buf = asr.UtteranceBuffer(turn_detector=lambda s: True)
    got, _ = feed_all(buf, [speech(1.0), silence(1.1)])
    assert got is None, "1.1 s of quiet is under the trial floor"
    buf = asr.UtteranceBuffer(turn_detector=lambda s: True)
    got, at = feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
    assert got is not None and buf.last_end_reason == "model-early" and at - 1.0 < config.END_OF_UTTERANCE_MS / 1000


def test_a_held_turn_closes_where_an_early_not_finished_turn_closes():
    """A hold is the early ask saying "not finished": the end ask still runs, and its own "not finished" may hold the
    turn up to today's maximum, exactly as for any turn the early ask did not close."""
    def at_close(hold_words, early_says, end_says):
        buf = asr.UtteranceBuffer(latest_words=lambda: hold_words)
        buf.turn_detector = lambda s: end_says if buf._trailing_silence >= buf.end_silence_samples else early_says
        return feed_all(buf, [speech(1.0), silence(4.0)]), buf.last_end_reason

    for end_says in (True, False):
        (got_held, at_held), why_held = at_close("so we try it and", True, end_says)
        (got_nf, at_nf), why_nf = at_close("so we try it and", False, end_says)
        assert got_held is not None and (at_held, why_held) == (at_nf, why_nf), end_says


def test_a_hold_does_not_outlast_the_pause_it_was_made_in():
    """Held at one pause, he speaks again, and the next pause closes on another word: not stamped as held. (The
    second pause closes at the end silence: the early-ask rate limiter is not reset when he speaks again, so a second
    pause in one utterance gets no early ask before 1.8 s, past the end. That is today's behaviour, left as is.)"""
    words = {"now": "We could try that and"}
    buf = asr.UtteranceBuffer(turn_detector=lambda s: True, latest_words=lambda: words["now"])
    got, _ = feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
    assert got is None and buf._held_for == "and"
    words["now"] = "We could try that and then ship it."
    got, _ = feed_all(buf, [speech(1.0), silence(config.END_OF_UTTERANCE_MS / 1000 + 0.3)])
    assert got is not None and buf.last_end_reason == "model-complete"
    assert buf.last_close["held_for"] is None, "the hold stood for the first pause only"
    held = [a for a in buf.last_close["asks"] if a.get("held_for")]
    assert held and held[0]["held_for"] == "and" and held[0]["preview"] == "We could try that and", \
        "each hold is kept inside its ask, with the words it read"


def test_both_utterance_end_stamps_carry_the_close_facts():
    """Every closed utterance gets utterance_end (queued or not), including the ones that log no turn: decoded empty,
    or dropped by the voice gate. A structural check: each utterance_end stamp in the server spreads _close_stamp."""
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(server))
    stamps = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and len(n.args) >= 2
              and isinstance(n.args[1], ast.Constant) and n.args[1].value == "utterance_end"]
    assert len(stamps) == 2
    for call in stamps:
        spread = [k.value for k in call.keywords if k.arg is None]
        assert any(isinstance(v, ast.Call) and getattr(v.func, "id", "") == "_close_stamp" for v in spread), \
            f"utterance_end at line {call.lineno} lacks the close facts"


def test_the_asks_start_fresh_for_each_utterance():
    buf = asr.UtteranceBuffer(turn_detector=lambda s: True, turn_prob=lambda: 0.9)
    feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
    first = len(buf.last_close["asks"])
    feed_all(buf, [speech(1.0), silence(EARLY_ONLY)])
    assert len(buf.last_close["asks"]) == first, "the second turn's asks, not both turns'"


def test_the_turn_model_keeps_the_probability_of_its_last_answer():
    td = turndetect.TurnDetector(threshold=0.5)
    td._session = SimpleNamespace(run=lambda _o, _i: [np.array([[0.73]], dtype=np.float32)])
    td._features = lambda *a, **k: SimpleNamespace(input_features=np.zeros((1, 80, 3000), dtype=np.float32))
    td._input = "x"
    assert td.complete(np.ones(SR, dtype=np.float32)) is True
    assert abs(td.last_prob - 0.73) < 1e-6


def test_the_server_reads_the_preview_only_for_the_utterance_in_flight():
    state = SimpleNamespace(partial_text="On number five and", partial_utt=7, buffer=SimpleNamespace(utterance_id=7))
    assert server._latest_preview(state) == "On number five and"
    state.buffer.utterance_id = 8
    assert server._latest_preview(state) is None, "a preview of the turn before is not this turn's words"


def test_the_close_stamp_fields():
    buf = SimpleNamespace(last_close={"asks": [{"kind": "early", "silence_ms": 800, "prob": 0.9, "verdict": True}],
                                      "trailing_silence_ms": 820, "held_for": "and"})
    assert server._close_stamp(buf) == {"turn_asks": [{"kind": "early", "silence_ms": 800, "prob": 0.9,
                                                       "verdict": True}],
                                        "trailing_silence_ms": 820, "early_held_for": "and"}
    assert server._close_stamp(SimpleNamespace(last_close=None)) == {}
