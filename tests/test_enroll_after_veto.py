"""His voiceprint learns only from turns that stayed his.

`_emit` enrolled a turn's embedding into his gallery as soon as the wake gate said yes, and the wake gate's yes
includes the conversation WINDOW. The stranger veto (a window turn at or below 0.20 ends) runs after, so every vetoed
turn had already been learned as him, somebody else in the room among them. Same for a clip the echo guard drops (an
agent's own voice) and a guest's turn.

Now enrolment waits for the turn's final verdict: addressed, not echo, not a guest, and not a stranger's score.
Drives the real `_emit`; the recognizer, the embedder and the gallery's matcher are stood in for, as in
test_voice_scored_stamp.py, and `enroll` is spied on.
"""
import asyncio

import numpy as np
import pytest

from command_bridge import config, server, voiceprint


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


@pytest.fixture
def learned(monkeypatch):
    got = []
    monkeypatch.setattr(voiceprint, "enroll", lambda name, emb, path=None, profile=None: got.append(
        (name, profile)) or {"count": len(got)})
    return got


def _speak(state, monkeypatch, text, score, t_start, t_end, speaker=None):
    state.recognizer.transcribe = lambda _samples: text
    monkeypatch.setattr(state.embedder, "embed", lambda _s: np.ones(192, dtype=np.float32))
    monkeypatch.setattr(voiceprint, "match_profile", lambda _e: (speaker or config.owner_name(), float(score), "phone"))

    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), t_start, t_end), asyncio.get_running_loop())
    asyncio.run(go())


def test_his_wake_phrase_turn_is_learned(state, monkeypatch, learned):
    state.voice_profile = "phone"
    _speak(state, monkeypatch, "hey magnus are you there", 0.8, 0.0, 2.0)
    assert learned == [(config.owner_name(), "phone")]


def test_a_window_turn_vetoed_as_a_stranger_is_not_learned(state, monkeypatch, learned):
    """Somebody else in the room speaks inside his conversation window and scores low."""
    state.voice_profile = "phone"
    _speak(state, monkeypatch, "hey magnus are you there", 0.8, 0.0, 2.0)
    learned.clear()
    _speak(state, monkeypatch, "the left gate is open", 0.1, 3.0, 5.0)
    assert learned == [], "a turn the voiceprint vetoed was learned as him"


def test_his_window_turn_that_stays_addressed_is_still_learned(state, monkeypatch, learned):
    _speak(state, monkeypatch, "hey magnus are you there", 0.8, 0.0, 2.0)
    learned.clear()
    _speak(state, monkeypatch, "and the second thing", 0.6, 3.0, 5.0)
    assert len(learned) == 1, "the window keeps teaching it his voice, as before"


def test_a_stranger_saying_the_wake_phrase_is_heard_but_not_learned(state, monkeypatch, learned):
    """A spoken wake phrase always wins attention (should_address); it must not also teach the gallery a stranger."""
    _speak(state, monkeypatch, "hey magnus what is for dinner", 0.05, 0.0, 2.0)
    assert learned == []


def test_someone_else_enrolled_and_recognised_is_not_learned_as_him(state, monkeypatch, learned):
    _speak(state, monkeypatch, "hey magnus what is for dinner", 0.8, 0.0, 2.0, speaker="ana")
    assert learned == []


def test_an_echoed_clip_is_not_learned(state, monkeypatch, learned):
    monkeypatch.setattr(config, "echo_guard_enabled", lambda: True)
    from command_bridge import echo
    monkeypatch.setattr(echo, "match", lambda text, cands: "the clip it matched")
    _speak(state, monkeypatch, "hey magnus the tab bar is hidden now", 0.8, 0.0, 2.0)
    assert learned == []


# --- mizar on 2db3db9: each condition alone, with HIS voice (owner, 0.6) so only that condition can hold it back ---

def test_e1_his_turn_routing_refused_is_not_learned(state, monkeypatch, learned):
    """Not addressed: a name too close to two lanes is refused (delivered to no one)."""
    state.lanes.add("kepler")
    state.lanes.add("keeper")
    _speak(state, monkeypatch, "hey magnus are you there", 0.6, 0.0, 2.0)
    learned.clear()
    _speak(state, monkeypatch, "hey kepper", 0.6, 3.0, 5.0)
    assert learned == []


def test_e2_his_voice_in_an_echoed_clip_is_not_learned(state, monkeypatch, learned):
    monkeypatch.setattr(config, "echo_guard_enabled", lambda: True)
    from command_bridge import echo
    monkeypatch.setattr(echo, "match", lambda text, cands: "the clip it matched")
    _speak(state, monkeypatch, "hey magnus the tab bar is hidden now", 0.6, 0.0, 2.0)
    assert learned == []


def test_e3_a_turn_guest_mode_admitted_is_not_learned(state, monkeypatch, learned):
    monkeypatch.setattr(server.guest, "admit", lambda addressed, reason, lane, lanes: (True, "guest", "guest"))
    _speak(state, monkeypatch, "hey magnus what is a volcano", 0.6, 0.0, 2.0)
    assert learned == []


def test_the_same_turn_without_the_guest_is_learned(state, monkeypatch, learned):
    """The control for E3: guest mode is what held it back."""
    _speak(state, monkeypatch, "hey magnus what is a volcano", 0.6, 0.0, 2.0)
    assert len(learned) == 1


def test_an_empty_gallery_still_learns_his_first_print_from_a_wake_turn(state, monkeypatch, learned):
    """mizar's regression on 2db3db9: an EMPTY gallery matches nobody (speaker None), so a first print or a new owner
    could only be enrolled by hand. The bootstrap stays: an addressed, non-echo, non-guest wake turn enrolls."""
    state.voice_profile = "phone"
    assert not voiceprint.has_print(config.owner_name()), "the real gallery file is empty here"
    _wake_turn(state, monkeypatch, np.ones(192, dtype=np.float32))     # the REAL match_profile: nobody to match
    assert learned == [(config.owner_name(), "phone")]


def _wake_turn(state, monkeypatch, emb):
    state.recognizer.transcribe = lambda _samples: "hey magnus are you there"
    monkeypatch.setattr(state.embedder, "embed", lambda _s: emb)

    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), 0.0, 2.0), asyncio.get_running_loop())
    asyncio.run(go())


def test_a_stranger_scoring_zero_or_less_against_his_print_is_not_learned(state, monkeypatch, learned):
    """mizar on 8811dfe: match_profile starts at 0.0, so a voice scoring <= 0 against every entry (or a zero-norm
    embedding) also returns speaker None; 'nobody matched' let a stranger saying the wake phrase into HIS print.
    The bootstrap is decided by the gallery: he has a print here, so nothing is learned."""
    him = np.zeros(192, dtype=np.float32)
    him[0] = 1.0
    voiceprint._save({"speakers": {config.owner_name(): {"centroid": him.tolist(), "count": 50}}})
    assert voiceprint.has_print(config.owner_name())
    _wake_turn(state, monkeypatch, -him)                                # cosine -1 against his print
    assert learned == []
    _wake_turn(state, monkeypatch, np.zeros(192, dtype=np.float32))     # zero-norm: matches nobody either
    assert learned == []


def test_a_print_younger_than_profile_min_still_bootstraps(state, monkeypatch, learned):
    """A gallery holding only a young profile (fewer than PROFILE_MIN samples) matches nobody yet; it must keep
    learning, or it never reaches PROFILE_MIN."""
    young = np.ones(192, dtype=np.float32).tolist()
    voiceprint._save({"speakers": {config.owner_name(): {"profiles": {"phone": {"centroid": young, "count": 1}}}}})
    assert not voiceprint.has_print(config.owner_name())
    state.voice_profile = "phone"
    _wake_turn(state, monkeypatch, np.ones(192, dtype=np.float32))
    assert learned == [(config.owner_name(), "phone")]


def test_a_window_turn_is_not_vetoed_while_his_print_is_younger_than_profile_min(state, monkeypatch, learned):
    """A young profile, under profile_min samples, so match_profile matched nobody (None, 0.0). That 0.0
    was passed on as a real score, and every window turn of his was vetoed `not-owner:0.00` until the tenth sample.
    With no print to score against there is no stranger evidence: the window turn stays his and keeps teaching."""
    young = np.ones(192, dtype=np.float32).tolist()
    voiceprint._save({"speakers": {config.owner_name(): {"profiles": {"phone": {"centroid": young, "count": 6}}}}})
    state.voice_profile = "phone"
    _wake_turn(state, monkeypatch, np.ones(192, dtype=np.float32))
    learned.clear()
    state.recognizer.transcribe = lambda _samples: "stir the rice slowly now"

    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), 3.0, 5.0), asyncio.get_running_loop())
    asyncio.run(go())
    assert learned == [(config.owner_name(), "phone")], "his window turn was vetoed as a stranger with no print to judge by"


def test_an_unscored_turn_learns_nothing():
    """No embedding, nothing to learn: unchanged, stated so the fix is not read as a change to it."""
    assert voiceprint.enroll(config.owner_name(), None) == {}
