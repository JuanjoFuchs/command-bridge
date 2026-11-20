"""The echo guard (echo.py): an agent's own clip coming back through his desk mic must not become
his turn — and his own short replies must never be mistaken for one (JJ, 2026-09-30)."""

import asyncio
import time

import pytest

from command_bridge import echo, server, store

DEXTER = ("This one's complete. It's bigger because it scanned the whole glass, not just the main "
          "painting, so I cropped it.")


def test_a_fragment_of_a_just_played_clip_is_echo():
    """The live sighting: two of dexter's sentences logged as his turns at 12:33. The mic caught a
    fragment, not the clip — which is exactly his question: "what if the mic doesn't pick up your
    full text?" """
    assert echo.match("It's bigger because it scanned the whole glass, not just the main",
                      [DEXTER]) == DEXTER


def test_a_mangled_word_or_two_still_matches():
    assert echo.match("its bigger cause it scanned the whole class not just the main", [DEXTER])


def test_his_short_replies_are_never_echo():
    """'Yes', 'go ahead', 'do it' appear inside almost any clip; dropping them is the worse error."""
    for reply in ("yes", "go ahead", "do it"):
        assert echo.match(reply, ["Yes, go ahead and do it now."]) is None


def test_his_own_sentence_is_not_echo():
    assert echo.match("Alright, let's build it inside of a feature toggle", [DEXTER]) is None


def test_his_short_command_is_never_echo_of_anything():
    """14:08, 2026-09-30: his "ship it" (heard as "Shape it") was dropped by a cue rule since removed.
    Two words can never be judged echo here, whatever was just played."""
    assert echo.match("Shape it", ["ship it now, then shape it up"]) is None


def test_a_clip_that_finished_before_he_began_is_not_a_candidate():
    """An echo is the clip coming back WHILE it plays; once it has finished, words that start later
    are his, however closely they repeat it."""
    now = 1000.0
    recent = [{"text": "finished before he spoke", "sent_at": now - 15, "played_at": now - 4.4},
              {"text": "still playing", "sent_at": now - 3, "played_at": None},
              {"text": "finished after he began", "sent_at": now - 9, "played_at": now - 3.0}]
    assert echo.candidates(recent, now, began=now - 3.9) == ["still playing", "finished after he began"]


# Turn 12720, 2026-10-14 15:33 (dev session, phone app 0.9.0). magnus asked clip 24; its played
# receipt arrived at mono 19957.72; his 3.9 s answer reached _emit at 19962.14, so it began ~0.5 s
# after the clip ended. The guard matched 5 of his 6 words in order and dropped it as echo:
# `addressed: false, reason: echo`. JJ: "Yes, that was me."
CLIP_24 = ("Noted, and saved in the project note too. Two more for the form: any travel history to "
           "list, or all no? And any activity restrictions, or none?")
ANSWER = "No travel history, no activity restrictions."


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_ECHO_GUARD", "1")
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")   # identity is not under test
    st.wake.evaluate("hey magnus", now=840.0, ended=841.0)               # in conversation, as he was
    return st


def _answer_after(state, receipt_before_emit):
    """Drive his answer (t 848.58-852.48, as logged) through the real `_emit`, with clip 24's played
    receipt `receipt_before_emit` seconds before it (None = still playing)."""
    now = time.time()
    state.recent_spoken.append({"id": "clip-24", "text": CLIP_24, "sent_at": now - 12.0,
                                "played_at": None if receipt_before_emit is None else now - receipt_before_emit})
    state.recognizer.transcribe = lambda _samples: ANSWER

    async def go():
        await server._emit(state, (None, 848.58, 852.48), asyncio.get_running_loop())
    asyncio.run(go())
    return store.read_turns("t")[-1]


def test_his_answer_after_the_question_finished_is_not_dropped_as_echo(state):
    turn = _answer_after(state, 4.42)            # the logged gap: began ~0.5 s after the receipt
    assert turn["text"] == ANSWER
    assert turn["reason"] != "echo" and turn["addressed"] is True


def test_the_same_words_while_the_clip_is_still_playing_are_still_echo(state):
    turn = _answer_after(state, None)
    assert turn["addressed"] is False and turn["reason"] == "echo"


def test_the_same_words_begun_before_the_clip_ended_are_still_echo(state):
    turn = _answer_after(state, 2.0)             # the clip ended 1.9 s into the utterance
    assert turn["addressed"] is False and turn["reason"] == "echo"


# 2026-10-19 10:56: a magnus clip said at 10:40 was held while the orb was off and played when he
# reopened it 16 minutes later. Its echo through the laptop speakers became turns 13794 and 13795,
# because the guard measured the clip's age from the `say`, past `max_age_s`.
HELD = ("Wednesday's design note and draft transcript are in the notes folder, uncommitted. For the eleven "
        "o'clock, wear a headset: last time the laptop speakers bled into your mic.")


def test_a_held_clip_is_echo_when_it_finally_plays(state):
    now = time.time()
    state.recent_spoken.append({"id": "clip-9", "text": HELD, "sent_at": now - 16 * 60,
                                "played_at": None})
    server._echo_on_air(state, {"id": "clip-9", "text": HELD})   # the orb reopens: it goes on the air
    state.recognizer.transcribe = lambda _samples: "Design note and draft transcript are in the notes folder. Uncommitted."

    async def go():
        await server._emit(state, (None, 848.58, 852.48), asyncio.get_running_loop())
    asyncio.run(go())
    turn = store.read_turns("t")[-1]
    assert turn["addressed"] is False and turn["reason"] == "echo"
    assert len([r for r in state.recent_spoken if r["id"] == "clip-9"]) == 1


def test_a_held_clip_trimmed_from_memory_comes_back_when_it_plays(state):
    server._echo_on_air(state, {"id": "clip-x", "text": HELD})
    assert [r["text"] for r in state.recent_spoken] == [HELD]


def test_only_clips_still_playing_or_just_finished_are_candidates():
    now = 1000.0
    recent = [
        {"text": "playing now", "sent_at": now - 5, "played_at": None},
        {"text": "just finished", "sent_at": now - 20, "played_at": now - 4},
        {"text": "long finished", "sent_at": now - 60, "played_at": now - 40},
        {"text": "ancient, never played", "sent_at": now - 600, "played_at": None},
    ]
    assert echo.candidates(recent, now) == ["playing now", "just finished"]
