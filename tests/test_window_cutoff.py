"""A low voiceprint score ends a turn the conversation WINDOW granted, at 0.20.

JJ, turn 19882, about turn 19880 ("Oh shit.", scored 0.156): *"picking up bad words from from
time to time when I'm silent."* The window kept it by 0.006 over the old 0.15. Replayed over every
turn since per-mic profiles (10-30, 2,314 turns, the real WakeGate + should_address): 0.20 changes four
turns, all window grants, and no later turn loses its window because of them.

Drives the real `_emit`; only the two models at the boundary are stood in for, the recognizer and the
embedder. The turn must stay in the log with its reason, which is how a wrong drop stays findable.
"""
import asyncio

import numpy as np
import pytest

from command_bridge import config, server, store, voiceprint


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    fake_model = tmp_path / "titanet.onnx"
    fake_model.write_bytes(b"x")
    st.embedder.model_path = str(fake_model)
    return st


def _speak(state, monkeypatch, text, score, t_start, t_end):
    """One utterance through the real gate-and-log path. `score=None`: too short for the embedder."""
    state.recognizer.transcribe = lambda _samples: text
    monkeypatch.setattr(state.embedder, "embed",
                        lambda _s: None if score is None else np.ones(192, dtype=np.float32))
    monkeypatch.setattr(voiceprint, "match_profile",
                        lambda _e: (config.owner_name(), float(score or 0.0), "solocast"))

    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), t_start, t_end),
                           asyncio.get_running_loop())

    asyncio.run(go())
    return [t for t in store.read_turns("t") if t.get("text") == text][-1]


def _open_window(state, monkeypatch):
    """A confident spoken phrase, so the next turn is granted by the window alone."""
    turn = _speak(state, monkeypatch, "hey magnus are you there", 0.9, 0.0, 2.0)
    assert turn["addressed"] is True, "fixture: the opening phrase must open the window"
    return state


def test_the_cutoff_is_exactly_0_20():
    assert voiceprint.STRANGER_MAX == 0.20
    assert config.WINDOW_STRANGER_MAX == 0.20


def test_oh_shit_at_0_156_is_not_addressed_and_stays_in_the_log(state, monkeypatch):
    _open_window(state, monkeypatch)
    turn = _speak(state, monkeypatch, "Oh shit.", 0.156, 3.0, 4.5)
    assert turn["addressed"] is False
    assert turn["reason"] == "not-owner:0.16"


def test_a_window_turn_at_exactly_0_20_is_not_addressed(state, monkeypatch):
    _open_window(state, monkeypatch)
    turn = _speak(state, monkeypatch, "Mm-mm-mm-hmm.", 0.20, 3.0, 4.5)
    assert turn["addressed"] is False


def test_a_window_turn_just_over_the_cutoff_keeps_its_attention(state, monkeypatch):
    """The turn the replay names at the edge: "Uh", 0.211. Unsure keeps its attention."""
    _open_window(state, monkeypatch)
    turn = _speak(state, monkeypatch, "Uh", 0.211, 3.0, 4.5)
    assert turn["addressed"] is True


def test_a_spoken_wake_phrase_at_0_05_still_addresses(state, monkeypatch):
    """A phrase is an instruction, not an inference. Identity never takes it away."""
    turn = _speak(state, monkeypatch, "hey magnus, can you hear me", 0.05, 0.0, 2.0)
    assert turn["addressed"] is True and turn["reason"] == "wake"


def test_a_window_turn_too_short_to_embed_keeps_its_attention(state, monkeypatch):
    """Unscored reports 0.0, which must never read as a confident stranger."""
    _open_window(state, monkeypatch)
    turn = _speak(state, monkeypatch, "Yes.", None, 3.0, 3.6)
    assert turn["addressed"] is True and turn["reason"] == "wake"


def test_a_low_scored_turn_does_not_hold_the_window_open(state, monkeypatch):
    """Winding back is what stops noise keeping the conversation alive on his behalf: a noise turn at
    25 s, then a turn from him at 40 s, 38 s after his last real word, has no window left."""
    _open_window(state, monkeypatch)
    assert _speak(state, monkeypatch, "Oh shit.", 0.156, 25.0, 26.0)["addressed"] is False
    # under the short-answer bar too (config.SHORT_TURN_VOICE_MIN): only the window could take it, and it has none left
    assert _speak(state, monkeypatch, "Plain words.", 0.35, 40.0, 41.0)["addressed"] is False
