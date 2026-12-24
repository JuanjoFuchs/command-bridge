"""`voice_scored` says WHO matched, on which device, and what the turn's attention became.

Which enrolled entry matched and its score, and the microphone and device, so how often somebody else is taken for
him can be counted. The stamp had only the mic profile and the best score: another enrolled person who matched well read
exactly like him.

Drives the real `_emit`; only the recognizer and the embedder are stood in for (as test_window_cutoff.py).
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


@pytest.fixture
def stamps(monkeypatch):
    got = []
    real = server.timing.stamp
    def spy(session, stage, **kw):
        got.append((stage, kw))
        return real(session, stage, **kw)
    monkeypatch.setattr(server.timing, "stamp", spy)
    return got


def _speak(state, monkeypatch, text, speaker, score, entry, t_start, t_end):
    state.recognizer.transcribe = lambda _samples: text
    monkeypatch.setattr(state.embedder, "embed", lambda _s: np.ones(192, dtype=np.float32))
    monkeypatch.setattr(voiceprint, "match_profile", lambda _e: (speaker, float(score), entry))

    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), t_start, t_end),
                           asyncio.get_running_loop())

    asyncio.run(go())
    return [t for t in store.read_turns("t") if t.get("text") == text][-1]


def _scored(stamps):
    return [kw for stage, kw in stamps if stage == "voice_scored"]


def test_a_stranger_scored_low_is_stamped_rejected_though_the_closest_entry_is_him(state, monkeypatch, stamps):
    """A second speaker nobody enrolled: he scores low against every entry, so `speaker` is still "me" (the closest one)
    and `owner` true, which reads as a pass. The verdict says what the voice decided."""
    _speak(state, monkeypatch, "pass me the ladder", config.owner_name(), 0.12, "phone", 0.0, 2.5)
    s = _scored(stamps)[-1]
    assert s["owner"] is True and s["addressed"] is False
    # four words: a short answer, held to the short-answer bar, and the stamp names the bar that applied
    assert s["voice_verdict"] == "rejected" and s["voice_needed"] == config.short_turn_voice_min()


def test_a_sentence_is_stamped_with_the_full_bar(state, monkeypatch, stamps):
    _speak(state, monkeypatch, "the stove went out and nobody noticed until supper", config.owner_name(), 0.12, "phone", 0.0, 2.5)
    assert _scored(stamps)[-1]["voice_needed"] == voiceprint.AUTO_THRESHOLD


def test_his_voice_granting_the_turn_is_stamped_accepted(state, monkeypatch, stamps):
    _speak(state, monkeypatch, "open the left gate", config.owner_name(), 0.8, "phone", 0.0, 2.5)
    assert _scored(stamps)[-1]["voice_verdict"] == "accepted"


def test_a_wake_phrase_turn_did_not_need_the_voice(state, monkeypatch, stamps):
    _speak(state, monkeypatch, "hey magnus are you there", config.owner_name(), 0.30, "phone", 0.0, 2.5)
    s = _scored(stamps)[-1]
    assert s["addressed"] is True and s["voice_verdict"] == "not_needed"


def test_his_match_names_him_the_entry_and_what_the_turn_became(state, monkeypatch, stamps):
    state.voice_profile, state.voice_device = "deskmic", "Desk Mic (USB)"
    turn = _speak(state, monkeypatch, "hey magnus are you there", config.owner_name(), 0.83, "deskmic", 0.0, 2.5)
    [s] = _scored(stamps)
    assert s["speaker"] == config.owner_name() and s["owner"] is True
    assert s["matched"] == "deskmic" and s["similarity"] == 0.83
    assert s["mic"] == "deskmic" and s["device"] == "Desk Mic (USB)"
    assert s["audio_s"] == 2.5
    assert s["addressed"] is True and s["reason"] == turn["reason"]


def test_someone_else_enrolled_is_named_and_counted_apart_from_him(state, monkeypatch, stamps):
    _speak(state, monkeypatch, "hey magnus are you there", config.owner_name(), 0.9, "deskmic", 0.0, 2.0)
    turn = _speak(state, monkeypatch, "the kettle is empty", "ana", 0.66, "all", 3.0, 5.0)
    s = _scored(stamps)[-1]
    assert s["speaker"] == "ana" and s["owner"] is False and s["similarity"] == 0.66
    assert s["addressed"] is turn["addressed"] and s["reason"] == turn["reason"]


# mizar, 2026-11-14, on ebe12cb: stamped before routing, guest mode and the summons rewrite, the verdict
# disagreed with the turn in exactly the cases the review counts. It must be the turn's own.
def _verdicts(stamps, turn):
    s = _scored(stamps)[-1]
    return (s["addressed"], s["reason"]), (turn["addressed"], turn["reason"])


def test_a_bare_summons_is_stamped_as_the_summons_the_log_has(state, monkeypatch, stamps):
    state.lanes.add("kepler")
    turn = _speak(state, monkeypatch, "hey kepler", config.owner_name(), 0.9, "deskmic", 0.0, 1.5)
    stamp, logged = _verdicts(stamps, turn)
    assert logged == (False, "summons") and stamp == logged


def test_a_stranger_on_a_guest_lane_is_stamped_as_admitted_and_a_guest(state, monkeypatch, stamps):
    state.lanes.add("genie")
    state.guest_lanes = {"genie"}
    _speak(state, monkeypatch, "hey genie hello", config.owner_name(), 0.9, "deskmic", 0.0, 1.5)
    turn = _speak(state, monkeypatch, "what is a volcano", "unknown", 0.2, "all", 30.0, 32.0)
    stamp, logged = _verdicts(stamps, turn)
    assert stamp == logged
    assert _scored(stamps)[-1]["guest"] is (turn.get("speaker") is not None)


def test_a_name_too_close_to_two_lanes_is_stamped_as_refused(state, monkeypatch, stamps):
    state.lanes.add("kepler")
    state.lanes.add("keeper")
    turn = _speak(state, monkeypatch, "hey kepper", config.owner_name(), 0.9, "deskmic", 0.0, 2.0)
    stamp, logged = _verdicts(stamps, turn)
    assert logged[0] is False and logged[1] != "summons"   # refused: a bare call that names no lane
    assert stamp == logged


class _Sock:
    """A hashable, weak-referenceable stand-in for a page's socket; what the server sends back is dropped."""
    async def send_json(self, *_a, **_k):
        pass

    async def send_str(self, *_a, **_k):
        pass


def test_the_device_is_the_label_each_page_reported_and_the_app_is_named(state):
    page, other, app = _Sock(), _Sock(), _Sock()
    asyncio.run(server._on_control(state, '{"type": "hello", "sample_rate": 16000, '
                                          '"mic": {"device": "Desk Mic (USB)"}}', page))
    asyncio.run(server._on_control(state, '{"type": "hello", "sample_rate": 16000, '
                                          '"mic": {"device": "Headset Microphone"}}', other))
    assert server._device_of(state, page) == "Desk Mic (USB)"     # each socket its own, not the last hello
    assert server._device_of(state, other) == "Headset Microphone"
    state.native_clients[app] = object()
    assert server._device_of(state, app) == "phone app"
    assert server._device_of(state, None) is None


def test_a_short_answer_taken_by_the_short_bar_never_teaches_his_voiceprint(state, monkeypatch, stamps):
    """A word or two at 0.40 would pull his print toward its weakest samples, and a stranger's short word must never
    drift it. Taken (`voice-short`), stamped accepted, and not learned; a full-bar turn in the window still is."""
    learned = []
    monkeypatch.setattr(voiceprint, "enroll", lambda *a, **k: learned.append(a) or {"count": 1})
    _speak(state, monkeypatch, "Ladle it out.", config.owner_name(), 0.45, "deskmic", 0.0, 1.8)
    s = _scored(stamps)[-1]
    assert s["addressed"] is True and s["reason"].startswith("voice-short:") and s["voice_verdict"] == "accepted"
    assert learned == []
    _speak(state, monkeypatch, "hey magnus, is there any bread left", config.owner_name(), 0.8, "deskmic", 5.0, 7.0)
    assert len(learned) == 1, "a turn at the full bar with a wake phrase still teaches it"


def test_the_learning_gate_refuses_a_short_bar_turn_by_itself(state, monkeypatch, stamps):
    """The second lock, on its own: even if a short-bar turn ever came with `learn` set (a wake phrase decided
    differently), the gate turns it away by its reason."""
    learned = []
    monkeypatch.setattr(voiceprint, "enroll", lambda *a, **k: learned.append(a) or {"count": 1})
    monkeypatch.setattr(voiceprint, "should_address", lambda *a, **k: (True, "voice-short:0.45"))
    monkeypatch.setattr(state.wake, "evaluate", lambda text, **k: (True, text))
    _speak(state, monkeypatch, "Ladle it out.", config.owner_name(), 0.45, "deskmic", 0.0, 1.8)
    assert learned == []


def test_the_stamp_keeps_none_of_his_words(state, monkeypatch, stamps):
    _speak(state, monkeypatch, "hey magnus the secret plan", config.owner_name(), 0.9, "phone", 0.0, 2.0)
    [s] = _scored(stamps)
    assert "secret" not in repr(s)
