"""A flush sends one clip at a time; the next goes on the previous one's receipt.

JJ: "you just don't queue them and they play in order, but you get the ability to
review them and edit them and, you know, expire them and remove them". The orb-on flush sent five clips 1.5
to 6.7 hours old to his page at once, and from then on nothing could reach them. vela: "one clip at a time, the
next on the previous receipt, so nothing leaves the server queue until it plays. Keep the receipt-timeout fallback
(_return_overdue) so a lost receipt never stalls the queue, and check barge-in still clears the rest."

Drives the real `_speak`, `_flush_undelivered`, `_set_lane`, the `played` handler, `_maybe_barge` and `_return_overdue`.
"""
import asyncio
import json

import numpy as np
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
    st.lanes.add("atlas")
    st.channel_open = True
    st.cues_enabled = False
    return st


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize",
                        lambda text, voice=None, speed=None, pause=None: (text.encode("utf-8") * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


@pytest.fixture
def his_voice(state, monkeypatch):
    monkeypatch.setattr(type(state.embedder), "available", property(lambda _s: True))
    monkeypatch.setattr(state.embedder, "embed", lambda _s: [0.1] * 192)
    monkeypatch.setattr(server.voiceprint, "match", lambda _e: ("me", 0.99))
    monkeypatch.setattr(server.config, "barge_in_enabled", lambda: True)
    monkeypatch.setattr(server.config, "barge_in_threshold", lambda: 0.15)


def _queue(state, n, lane="magnus"):
    """n clips said on `lane` while no page was connected: the undelivered queue."""
    state.lanes.switch(lane)
    for i in range(n):
        asyncio.run(server._speak(state, f"clip {i}", None, lane=lane))
    assert len(state.undelivered) == n, "the precondition: all queued"


def _sent(sock):
    return [h["text"] for h in sock.headers if h.get("type") == "audio_header" and not h.get("cue")]


def _played(state, sock, clip_id, **extra):
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip_id, **extra}), sock))


def _on_air_id(state, lane="magnus"):
    return state.lane_inflight[lane][0]["header"]["id"]


def test_a_flush_sends_the_oldest_and_keeps_the_rest_in_the_server(state):
    """Mutation: send the whole hold again (`queued = held`) and this goes red."""
    _queue(state, 3)
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    assert _sent(sock) == ["clip 0"]
    rows = asyncio.run(server.handle_held(_req(state, {"lane": "magnus"})))
    held = json.loads(rows.body.decode())["held"]
    assert [(r["text"], r["where"]) for r in held] == [("clip 0", "sent"), ("clip 1", "held"), ("clip 2", "held")]


def test_each_receipt_sends_the_next_and_the_last_one_releases_the_lane(state):
    """Mutation: drop the `_release_next` call in the `played` handler and this goes red."""
    _queue(state, 3)
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    for want in (["clip 0", "clip 1"], ["clip 0", "clip 1", "clip 2"]):
        _played(state, sock, _on_air_id(state))
        assert _sent(sock) == want
    _played(state, sock, _on_air_id(state))
    assert not state.lane_held.get("magnus") and not state.lane_inflight.get("magnus")
    assert state.speaking_lane is None and state.lane_states.get("magnus") == "idle"


def test_a_clip_still_waiting_can_be_retracted_and_never_plays(state):
    """The point of the change: what has not reached his speaker is still the agent's to take back."""
    _queue(state, 3)
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    last = state.lane_held["magnus"][-1]["header"]["id"]
    r = asyncio.run(server._retract_held(state, "magnus", [last]))
    assert r["dropped"] == [last]
    _played(state, sock, _on_air_id(state))
    _played(state, sock, _on_air_id(state))
    assert _sent(sock) == ["clip 0", "clip 1"], "the retracted clip never went out"


def test_a_lost_receipt_does_not_stall_the_queue(state):
    """vela: keep the receipt timeout. No receipt for clip 0: it comes back unheard, and the queue goes on.

    Rule 5 of his clip-queue rules (gap E): it comes back AHEAD of clip 1, in said
    order, so it goes again first and clip 1 follows on its receipt. If he did hear it, the page answers `already`
    (gap B) and that receipt sends clip 1 the same way. Before fix E the swept clip went to the end,
    and once it went back in order it sat unmarked at the head of a chain and nothing was ever sent again.

    Mutations: drop the `_release_next` call in `_return_overdue`, or the chain mark in `_hold_in_order`: red."""
    _queue(state, 2)
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    asyncio.run(server._return_overdue(state, now=9e12))
    assert _sent(sock) == ["clip 0", "clip 0"], "clip 0 back, unheard, and sent again ahead of clip 1"
    assert [c["header"]["text"] for c in state.lane_held.get("magnus", [])] == ["clip 1"]
    _played(state, sock, _on_air_id(state))
    assert _sent(sock) == ["clip 0", "clip 0", "clip 1"], "and the queue goes on"


def test_a_barge_stops_the_rest_from_following(state, his_voice):
    """vela: barge-in still clears the rest. He talks over clip 0; its cut receipt must not send clip 1 into him.

    Mutation: drop the chain-mark clear in `_maybe_barge` and this goes red (once the barge's own hold lapses)."""
    _queue(state, 3)
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    first = _on_air_id(state)
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, np.ones(int(16000 * 1.5), dtype=np.float32) * 0.2))
    assert state.barges == 1
    state.barge_open = False                    # even past the barge's own hold, the rest wait for his turn to end
    state.user_speaking = False
    _played(state, sock, first, cut="barge_in", heard_s=0.5, duration_s=2.0)
    assert _sent(sock) == ["clip 0"]
    assert [c["header"]["text"] for c in state.lane_held["magnus"]] == ["clip 1", "clip 2"]
    assert not any(c.get("chain") for c in state.lane_held["magnus"])


def test_switching_away_mid_queue_leaves_the_rest_held_for_that_lane(state):
    """He moves to atlas while clip 0 plays: its receipt sends nothing to atlas; magnus keeps its hand up."""
    _queue(state, 2)
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    first = _on_air_id(state)
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    _played(state, sock, first)
    assert _sent(sock) == ["clip 0"]
    assert [c["header"]["text"] for c in state.lane_held["magnus"]] == ["clip 1"]


def test_a_queue_announces_itself_once(state, monkeypatch):
    """One speaking cue for the reply, not an earcon between every clip of it."""
    cues = []

    async def cue(_state, kind, **_kw):
        cues.append(kind)
    _queue(state, 3)
    monkeypatch.setattr(server, "_push_cue", cue)
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    _played(state, sock, _on_air_id(state))
    _played(state, sock, _on_air_id(state))
    assert cues.count("speaking") == 1, cues


def test_a_lane_he_comes_back_to_plays_its_held_clips_one_at_a_time(state):
    """The off-lane hold, released by his switch, goes the same way."""
    sock = _Sock()
    state.clients.add(sock)
    state.lanes.switch("atlas")
    for i in range(3):
        asyncio.run(server._speak(state, f"held {i}", None, lane="magnus"))
    assert len(state.lane_held["magnus"]) == 3
    asyncio.run(server._set_lane(state, "magnus", why="tap"))
    assert _sent(sock) == ["held 0"]
    _played(state, sock, _on_air_id(state))
    assert _sent(sock) == ["held 0", "held 1"]


def _req(state, query):
    from tests.test_replaces import _Req  # the bare request surface the handlers read
    req = _Req(state, {})
    req.query = query
    return req


@pytest.mark.parametrize("mute_at", ["before", "after"])
def test_a_lane_he_switches_to_during_another_lanes_clip_plays_after_it_with_his_mic_muted(state, mute_at):
    """His mute is his microphone: a live reply plays through it, and so does a held clip when he switches to a quiet
    room. With another lane's clip still playing, the held ones waited for his unmute. **Verify by mutation:** drop
    `resend` from the marks `_flush_lane_held` makes, and this goes red."""
    sock = _Sock()
    state.clients.add(sock)
    state.lanes.switch("magnus")
    state.muted = mute_at == "before"
    playing = asyncio.run(server._speak(state, "magnus talks", None, lane="magnus"))["id"]
    for text in ("atlas one", "atlas two"):
        asyncio.run(server._speak(state, text, None, lane="atlas"))
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.muted = True
    assert _sent(sock) == ["magnus talks"], "the precondition: his switch waits for the clip that is playing"
    _played(state, sock, playing)
    assert _sent(sock) == ["magnus talks", "atlas one"]
    _played(state, sock, _on_air_id(state, "atlas"))
    assert _sent(sock) == ["magnus talks", "atlas one", "atlas two"] and not state.lane_held.get("atlas")
