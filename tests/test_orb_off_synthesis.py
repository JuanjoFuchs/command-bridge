"""A reply said while the orb is off finishes synthesizing, and the agent's card stops saying so.

JJ: *"When I turn off the orb, I notice that you get stuck in synthesizing. However,
turns should be able to finish synthesizing. Just queue up for me to play when I turn the orb back on."*

The synthesis did finish: the timing log has every `undelivered_queued` clip with its `synthesized` stamp
before it. The stuck part was the stage: the undelivered branch of `_speak` was the one exit that never
closed "synthesizing", so the card read that until the agent's next clip.

No server is started; TTS is stubbed, as in `test_lane_hold`.
"""
import asyncio

import pytest

from command_bridge import server


class _Sock:
    def __init__(self):
        self.headers = []
        self.blobs = []

    async def send_json(self, payload):
        self.headers.append(payload)

    async def send_bytes(self, data):
        self.blobs.append(data)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.channel_open = False
    st.cues_enabled = False
    return st


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None: (b"ab" * 8, 22050))
    monkeypatch.setattr(server.tts, "synthesize_stream",
                        lambda text, voice=None, speed=None, pause=None: iter([(b"ab" * 4, 22050), (b"cd" * 4, 22050)]))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def say(state, text="ready when you are"):
    return asyncio.run(server._speak(state, text, None, lane="magnus"))


def test_the_orb_off_clip_is_queued_and_its_card_goes_idle(state):
    sock = _Sock()
    state.clients.add(sock)

    out = say(state)

    assert out["queued"] is True and out["delivered"] is False and out["reason"] == "channel_closed"
    assert len(state.undelivered) == 1
    assert state.lane_states["magnus"] == "idle", "the card is stuck on what the clip finished doing"


def test_with_no_page_at_all_the_card_goes_idle_too(state):
    out = say(state)

    assert out["reason"] == "no_client" and len(state.undelivered) == 1
    assert state.lane_states["magnus"] == "idle"


def test_a_streamed_clip_finishes_whole_and_goes_idle(state, monkeypatch):
    """Streaming is chosen before the channel is looked at, so this clip starts as a stream."""
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)
    sock = _Sock()
    state.clients.add(sock)
    state.stream_clients.add(sock)

    say(state)

    assert state.undelivered[0]["pcm"] == b"ab" * 4 + b"cd" * 4, "held clips are kept whole"
    assert state.lane_states["magnus"] == "idle"
    assert sock.blobs == [], "the orb is off: nothing goes to the page"


def test_it_plays_when_he_turns_the_orb_back_on(state):
    sock = _Sock()
    state.clients.add(sock)
    say(state)

    state.channel_open = True
    delivered = asyncio.run(server._flush_undelivered(state))

    assert delivered == 1 and sock.blobs == [b"ab" * 4 + b"cd" * 4], "whole, in one send"
    assert state.undelivered == []
