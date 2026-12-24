"""An agent's clip to him that PLAYS THROUGH reopens the conversation window.

After CONVERSATION_WINDOW_S from the end of his last heard turn, a turn with no wake phrase must pass the voiceprint
at AUTO_THRESHOLD (0.50); inside the window only the stranger veto (WINDOW_STRANGER_MAX, 0.20) applies. An agent's
reply did not restart the window, so his quick answer to it — "Ladle it out.", "Bread too." —
landed outside it, and a word or two scores under the bar, so he had to repeat it with the wake phrase.

Now a clip's `played` receipt (uncut: it reached his ear to the end) opens the window from the moment it ended, so a
reply right after it is judged by the stranger veto instead of the 0.50 bar. A clip that never played — cut, sent
back to its hold, replayed-and-refused — opens nothing.

Drives the real `_emit` and the real `played` handler; the recognizer, embedder and gallery matcher are stood in for,
as in test_enroll_after_veto.py.
"""
import asyncio
import json
import time

import numpy as np
import pytest

from command_bridge import config, server, store, voiceprint


class _Sock:
    async def send_json(self, payload):
        pass

    async def send_bytes(self, data):
        pass


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    monkeypatch.setattr(voiceprint, "enroll", lambda *a, **k: {"count": 1})
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.channel_open = True
    st.cues_enabled = False
    st.clients.add(_Sock())
    fake_model = tmp_path / "titanet.onnx"
    fake_model.write_bytes(b"x")
    st.embedder.model_path = str(fake_model)
    return st


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode("utf-8") * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def _speak(state, monkeypatch, text, score, t_start, t_end):
    state.recognizer.transcribe = lambda _samples: text
    monkeypatch.setattr(state.embedder, "embed", lambda _s: np.ones(192, dtype=np.float32))
    monkeypatch.setattr(voiceprint, "match_profile", lambda _e: (config.owner_name(), float(score), "phone"))

    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), t_start, t_end), asyncio.get_running_loop())
    asyncio.run(go())
    return store.read_turns("t")[-1]


def _clip(state, receipt: dict | None, ended_ago_s: float):
    """Magnus says something; the page sends `receipt` for it (None: no receipt, the clip never played), and the
    receipt is dated `ended_ago_s` before his next turn begins."""
    clip = asyncio.run(server._speak(state, "the soup is hot, shall I serve?", None, lane="magnus"))
    if receipt is not None:
        asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip["id"], **receipt}),
                                       next(iter(state.clients))))
    if state.reply_window_from is not None:
        # the receipt was stamped "now"; date it back so his turn (starting now) begins `ended_ago_s` after it
        state.reply_window_from = time.time() - ended_ago_s
    return clip


def _setup_out_of_window(state, monkeypatch):
    """His last heard turn ended three minutes (audio clock) before the reply below starts: the old window is long closed."""
    first = _speak(state, monkeypatch, "hey magnus tell me when the soup is hot", 0.8, 0.0, 3.0)
    assert first["addressed"] is True


REPLY_START, REPLY_END = 183.0, 184.0   # three minutes after his last turn ended at 3.0
UNDER_SHORT_BAR = 0.35                   # a reply the short-answer bar (0.40) does not take by itself


def test_a_short_reply_soon_after_a_clip_played_is_his(state, monkeypatch):
    """A short reply soon after a clip, long after his last turn. Scored under the short-answer bar, so only
    the window the clip reopened can take it."""
    _setup_out_of_window(state, monkeypatch)
    _clip(state, {}, ended_ago_s=6.0 - (REPLY_END - REPLY_START))
    turn = _speak(state, monkeypatch, "Ladle it out.", UNDER_SHORT_BAR, REPLY_START, REPLY_END)
    assert turn["addressed"] is True, turn


def test_without_the_clip_the_same_reply_is_still_dropped(state, monkeypatch):
    """The control: outside a window the voiceprint's bar still holds, so the clip is what admitted it above. Scored
    under the short-answer bar too (config.SHORT_TURN_VOICE_MIN): only the window could take this one."""
    _setup_out_of_window(state, monkeypatch)
    turn = _speak(state, monkeypatch, "Ladle it out.", UNDER_SHORT_BAR, REPLY_START, REPLY_END)
    assert turn["addressed"] is False, turn


def test_a_stranger_answering_the_clip_is_still_vetoed(state, monkeypatch):
    """Inside the reopened window the stranger veto (0.20) still applies: somebody else answering magnus is not him."""
    _setup_out_of_window(state, monkeypatch)
    _clip(state, {}, ended_ago_s=6.0 - (REPLY_END - REPLY_START))
    turn = _speak(state, monkeypatch, "Ladle it out.", 0.10, REPLY_START, REPLY_END)
    assert turn["addressed"] is False, turn


@pytest.mark.parametrize("receipt", [
    None,                                                # never played: no receipt reached the server
    {"cut": "channel_off", "heard_s": 0.4, "duration_s": 3.0},   # he switched it off
    {"cut": "session_switch"},                           # back on its hold, unheard
    {"already": True},                                   # the page refused a replay: nothing played now
], ids=["no-receipt", "cut", "session-switch", "already"])
def test_a_clip_that_did_not_play_through_reopens_nothing(state, monkeypatch, receipt):
    _setup_out_of_window(state, monkeypatch)
    _clip(state, receipt, ended_ago_s=6.0 - (REPLY_END - REPLY_START))
    assert state.reply_window_from is None
    turn = _speak(state, monkeypatch, "Ladle it out.", UNDER_SHORT_BAR, REPLY_START, REPLY_END)
    assert turn["addressed"] is False, turn


def test_a_clip_that_ended_longer_ago_than_the_window_reopens_nothing(state, monkeypatch):
    _setup_out_of_window(state, monkeypatch)
    _clip(state, {}, ended_ago_s=config.CONVERSATION_WINDOW_S + 5.0)
    turn = _speak(state, monkeypatch, "Ladle it out.", UNDER_SHORT_BAR, REPLY_START, REPLY_END)
    assert turn["addressed"] is False, turn


def test_a_later_turn_never_winds_his_own_window_back_to_the_clip(state, monkeypatch):
    """The clip's end stays on record, so every later turn reopens from it again. His own reply moved the window past
    it; a follow-up inside HIS window (29 s after his reply) but outside the clip's (32 s after it) is still his."""
    _setup_out_of_window(state, monkeypatch)
    _clip(state, {}, ended_ago_s=2.0)
    reply = _speak(state, monkeypatch, "Ladle it out.", UNDER_SHORT_BAR, REPLY_START, REPLY_END)
    assert reply["addressed"] is True, reply
    follow_start = REPLY_END + config.CONVERSATION_WINDOW_S - 1.0
    state.reply_window_from = time.time() - (follow_start - (REPLY_START - 2.0))   # the same clip, now 32 s back
    follow = _speak(state, monkeypatch, "Bread too.", UNDER_SHORT_BAR, follow_start, follow_start + 1.0)
    assert follow["addressed"] is True, follow


def test_a_clip_on_a_guest_lane_is_not_addressed_to_him(state, monkeypatch):
    """A guest lane's clip answers the guest (spec 042), so it does not hold the window open on his behalf."""
    state.guest_lanes.add("magnus")
    asyncio.run(server._speak(state, "a volcano is a mountain", None, lane="magnus"))
    clip = asyncio.run(server._speak(state, "anything else?", None, lane="magnus"))
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip["id"]}), next(iter(state.clients))))
    assert state.reply_window_from is None
