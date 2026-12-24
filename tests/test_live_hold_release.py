"""A clip held on the LIVE lane is released when his turn ends, or, if that turn was his to that lane, once
the lane reads it (magnus, 2026-11-17 16:44).

`_flush_lane_held` runs only when a lane BECOMES live, so a clip barge-in returned to the lane he is
already on had no release. On 2026-11-17 magnus's clip 111 went back to magnus's own hold at 15:20:59
while magnus stayed live, and sat there for five minutes while later clips played past it.

Asserted on the bytes reaching the wire, never on a `queued` flag. NO SERVER IS STARTED HERE.
"""
import asyncio
import time
import types
from typing import Any, cast

import numpy as np
import pytest

from command_bridge import server, store


class _Sock:
    def __init__(self):
        self.headers = []
        self.blobs = []

    async def send_json(self, payload):
        self.headers.append(payload)

    async def send_bytes(self, data):
        self.blobs.append(data)


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


def _state(monkeypatch, tmp_path, gate_enabled):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None, gate_enabled=gate_enabled)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("codex")
    st.lanes.switch("magnus")
    st.channel_open = True
    st.cues_enabled = False
    st.consumed_cursor = -1
    # NO lane has a cursor of its own yet. An earlier version gave each one up front, and that hid the
    # fallback to the session cursor, which any lane's read moves (found by the 2026-11-17 verifier).
    st.lane_consumed = {}
    sock = _Sock()
    st.clients.add(sock)
    return st, sock


@pytest.fixture
def live(monkeypatch, tmp_path):
    """Every utterance is addressed (no wake gate), so his turn lands on the live lane, magnus."""
    return _state(monkeypatch, tmp_path, gate_enabled=False)


@pytest.fixture
def room(monkeypatch, tmp_path):
    """The wake gate on, with no wake word and no voiceprint: what he says is addressed to nobody."""
    return _state(monkeypatch, tmp_path, gate_enabled=True)


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode("utf-8") * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def texts(sock):
    return [h.get("text") for h in sock.headers if h.get("type") == "audio_header"]


def barge_returns_one_to_the_live_hold(st, sock):
    """The incident's first step, through the real paths: two magnus clips out, he barges, and the one
    queued behind the playing clip goes back to magnus's own hold while magnus stays live."""
    asyncio.run(server._speak(st, "first", None, lane="magnus"))
    asyncio.run(server._speak(st, "second", None, lane="magnus"))
    assert texts(sock) == ["first", "second"]
    asyncio.run(server._return_inflight(st))
    assert [c["header"]["text"] for c in st.lane_held.get("magnus", [])] == ["second"], "precondition"
    assert st.lanes.current == "magnus"
    sock.headers.clear()


def he_says(st, monkeypatch, text):
    """His utterance through the real close path (`_emit_closed`, which a mute, an orb tap or a dropped
    socket takes), ASR and the voiceprint stubbed."""
    monkeypatch.setattr(st.recognizer, "transcribe", lambda samples: text)
    monkeypatch.setattr(st.hub, "embedder", types.SimpleNamespace(available=False))  # the hub owns it (pytest 9.2 undo)

    async def _drive():
        await server._emit_closed(st, ((np.zeros(1600, dtype=np.float32), 0.0, 1.0), None),
                                  asyncio.get_running_loop())

    asyncio.run(_drive())
    return store.read_turns(st.session)[-1]


def lane_reads(st, lane, turn):
    """A lane's `watch` reporting it has read through `turn`: the real `/consumed` handler."""
    request = cast(Any, _Req(st, {"cursor": int(turn["id"]), "lane": lane}))
    asyncio.run(server.handle_consumed(request))


def test_his_turn_to_another_listener_ends_and_the_live_hold_plays(room, monkeypatch):
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "pass me the salt")
    assert not turn.get("addressed"), "precondition: a turn nobody was asked"
    assert texts(sock) == ["second"]
    assert not st.lane_held.get("magnus")


class _ClosingBuffer:
    """The segmenter, stood in for: the next frame closes an utterance."""
    speech_active = False
    utterance_open = False
    utterance_id = 0

    def feed(self, _samples):
        return (np.zeros(1600, dtype=np.float32), 0.0, 1.0)


class _VoiceCheck:
    def never_voiced(self, _b): return False
    def update(self, _b): return None
    def verdict(self, _b): return True
    def voice_stopped(self, _b): return None


def test_the_microphone_path_releases_it_when_his_turn_closes(room, monkeypatch):
    """The other close path, `_on_audio`, which every spoken turn takes. `_emit` is stood in (the tests
    above run the real one) so this proves only that this path releases once his turn is logged."""
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    st.buffer = _ClosingBuffer()
    st.voice_check = _VoiceCheck()
    monkeypatch.setattr(server, "_maybe_barge", lambda *_a: asyncio.sleep(0))
    monkeypatch.setattr(server, "_take_pieces", lambda *_a: None)
    seen_pending = []

    async def _emit(state, completed, loop, pieces=None, opened=None):
        seen_pending.append(state.speech_pending)
        assert texts(sock) == [], "nothing may play while his turn is still being transcribed"

    monkeypatch.setattr(server, "_emit", _emit)

    async def _drive():
        await server._on_audio(st, np.zeros(320, dtype=np.int16).tobytes(), asyncio.get_running_loop())
        await server._turns_settled(st)              # the session's worker logs the turn, then lets the hold go
    asyncio.run(_drive())
    assert seen_pending == [1], "precondition: the close reached _emit"
    assert texts(sock) == ["second"]


def test_his_turn_to_the_live_lane_keeps_it_held_until_that_lane_reads_it(live, monkeypatch):
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    assert turn.get("addressed") and turn.get("lane") == "magnus", "precondition: his turn to magnus"
    assert texts(sock) == [], "a clip older than his words must not answer them before magnus has read them"
    assert [c["header"]["text"] for c in st.lane_held["magnus"]] == ["second"]

    lane_reads(st, "magnus", turn)
    assert texts(sock) == ["second"]
    assert not st.lane_held.get("magnus")


def test_a_read_by_another_lane_does_not_release_magnus(live, monkeypatch):
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    lane_reads(st, "codex", turn)
    assert texts(sock) == [], "codex reading says nothing about whether magnus has read his turn"


def test_a_say_refusal_that_marks_the_turn_read_releases_it(live, monkeypatch):
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    asyncio.run(server._mark_read(st, "magnus", int(turn["id"])))
    assert texts(sock) == ["second"]


def test_nothing_is_released_while_he_is_talking(room, monkeypatch):
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    monkeypatch.setattr(st, "reply_held", lambda: True)
    he_says(st, monkeypatch, "pass me the salt")
    assert texts(sock) == []
    assert [c["header"]["text"] for c in st.lane_held["magnus"]] == ["second"]


def test_nothing_is_released_while_he_is_muted(room, monkeypatch):
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    st.muted = True
    asyncio.run(server._release_live_hold(st, "turn_end"))
    assert texts(sock) == []


def test_an_off_lane_hold_still_waits_for_its_lane(room, monkeypatch):
    st, sock = room
    asyncio.run(server._speak(st, "codex here", None, lane="codex"))
    he_says(st, monkeypatch, "pass me the salt")
    assert texts(sock) == [], "only the live lane's hold is released; codex waits for him to switch"
    assert [c["header"]["text"] for c in st.lane_held["codex"]] == ["codex here"]


# --- the verifier's cases (2026-11-17, on 5b591a3) ---------------------------------------------------

def test_a_read_by_another_lane_cannot_stand_in_for_a_lane_with_no_cursor(live, monkeypatch):
    """magnus has never reported a read position. Codex reading past his turn to magnus moves the SESSION
    cursor, which is what a cursorless lane used to fall back to."""
    st, sock = live
    assert "magnus" not in st.lane_consumed, "precondition: magnus has no cursor of its own"
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    lane_reads(st, "codex", turn)
    assert st.consumed_cursor >= int(turn["id"]), "precondition: the session cursor moved past his turn"
    assert texts(sock) == []


def test_nothing_plays_with_the_orb_off(room, monkeypatch):
    """Turning the orb off closes his turn through `_flush`, the same close path: that close must not
    send the hold to a page he has switched off (spec 036)."""
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    st.channel_open = False
    he_says(st, monkeypatch, "pass me the salt")
    assert texts(sock) == []


def test_a_read_with_the_orb_off_sends_nothing_either(live, monkeypatch):
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    st.channel_open = False
    lane_reads(st, "magnus", turn)
    assert texts(sock) == []


def test_unmuting_releases_what_the_mute_held(room, monkeypatch):
    """A tap-mute closes his turn after `muted` is set, so the turn-end release finds him muted. The
    unmute is then the moment nothing blocks it any more."""
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    asyncio.run(server._set_mute(st, True, "cli"))
    asyncio.run(server._release_live_hold(st, "turn_end"))
    assert texts(sock) == [], "precondition: held while muted"
    asyncio.run(server._set_mute(st, False, "cli"))
    assert texts(sock) == ["second"]


def test_his_page_unmuting_releases_it_too(room, monkeypatch):
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    st.muted = True
    asyncio.run(server._on_control(st, '{"type": "muted", "value": false}', cast(Any, sock)))
    assert texts(sock) == ["second"]


def test_a_watch_opening_past_his_turn_counts_as_the_read(live, monkeypatch):
    """`watch --since N` reports the lane has read through N (2026-09-30) without a `/consumed`."""
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    asyncio.run(server.handle_watching(cast(Any, _Req(st, {"open": True, "lane": "magnus",
                                                             "since": int(turn["id"])}))))
    assert texts(sock) == ["second"]


async def _reaches_the_lock(st):
    """Rendering happens on another thread, so this waits in real time: a bare `sleep(0)` spin can end before it does."""
    for _ in range(1000):
        if any(c["header"].get("text") == "queued behind" for c in st.lane_inflight.get("magnus", [])):
            return
        await asyncio.sleep(0.005)
    raise AssertionError("precondition: the clip never reached the lock")


def test_a_clip_handed_back_before_it_reached_the_wire_goes_out_once(room, monkeypatch):
    """A live clip is in flight from the moment its sender waits for the clip lock. A barge in that
    window used to park it on the hold AND leave its sender to send it, so a flush sent it twice."""
    st, sock = room

    async def _run():
        await st._clip_lock.acquire()               # another clip is on the wire
        task = asyncio.create_task(server._speak(st, "queued behind", None, lane="magnus"))
        await _reaches_the_lock(st)
        monkeypatch.setattr(st, "reply_held", lambda: True)   # the barge: he is talking when it is parked
        await server._return_inflight(st)          # he barges
        st._clip_lock.release()
        await task

    asyncio.run(_run())
    assert texts(sock) == [], "handed back before it went out, and he is talking: nothing goes out"
    assert [c["header"]["text"] for c in st.lane_held["magnus"]] == ["queued behind"], "parked once, whole"
    monkeypatch.setattr(st, "reply_held", lambda: False)
    asyncio.run(server._release_live_hold(st, "turn_end"))   # his turn (to nobody) ends
    asyncio.run(server._flush_lane_held(st, "magnus"))
    assert texts(sock) == ["queued behind"], "and it goes out exactly once"


def test_a_clip_parked_after_his_turn_ended_still_plays(room):
    """It waited for the lock behind a long clip; his turn ended while it waited, and that release found an empty
    hold. Parking it must try the release again, or it sits there like clip 111 did (the 2026-11-17 re-verifier)."""
    st, sock = room

    async def _run():
        await st._clip_lock.acquire()
        task = asyncio.create_task(server._speak(st, "queued behind", None, lane="magnus"))
        await _reaches_the_lock(st)
        await server._return_inflight(st)                      # he barges
        await server._release_live_hold(st, "turn_end")        # his turn ends: nothing on the hold yet
        st._clip_lock.release()
        await task

    asyncio.run(_run())
    assert texts(sock) == ["queued behind"]
    assert not st.lane_held.get("magnus")


def test_a_parked_clip_goes_ahead_of_anything_said_after_it(room, monkeypatch):
    st, sock = room
    monkeypatch.setattr(st, "reply_held", lambda: True)             # held, so the order can be read
    now = time.time()                                                # recent, or the hold's age bound drops them
    st.lane_held["magnus"] = [{"header": {"id": "newer", "text": "newer"}, "pcm": b"n", "at": now - 1}]
    asyncio.run(server._park_handed_back(st, "magnus", {"id": "older", "text": "older"}, b"o", now - 5))
    assert [c["header"]["id"] for c in st.lane_held["magnus"]] == ["older", "newer"]


def test_with_no_page_connected_nothing_is_sent_and_the_clip_stays_held(live, monkeypatch):
    """Sent to no socket, a clip was marked sent, then dropped at the next barge (the third verifier)."""
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    st.clients.clear()                                         # his page closed; the orb is still on
    lane_reads(st, "magnus", turn)
    assert texts(sock) == []
    assert [c["header"]["text"] for c in st.lane_held["magnus"]] == ["second"]


def test_a_turn_read_with_the_orb_off_does_not_let_a_later_read_play_it(live, monkeypatch):
    """Orb off, magnus reads his turn; orb back on; another lane reads. Nothing may play before he speaks
    (JJ): the read with the orb off used up the wait, it does not leave a release armed."""
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    st.channel_open = False
    lane_reads(st, "magnus", turn)
    st.channel_open = True
    lane_reads(st, "codex", turn)
    assert texts(sock) == []
    assert [c["header"]["text"] for c in st.lane_held["magnus"]] == ["second"]


def test_a_flush_that_parks_a_clip_again_leaves_the_hand_up(room, monkeypatch):
    """A clip handed back during the flush is parked again; the flush's last word on the hand must count it."""
    st, sock = room
    now = time.time()
    st.lane_held["magnus"] = [{"header": {"id": "c1", "text": "c1"}, "pcm": b"1", "at": now - 2},
                              {"header": {"id": "c2", "text": "c2"}, "pcm": b"2", "at": now - 1}]
    real = server._send_clip
    talking = {"on": False}

    async def send(state, header, pcm, inflight=None):
        talking["on"] = True                                     # he starts talking once the flush is sending
        if header.get("id") == "c2" and inflight is not None:   # he barges while c2 waits for the lock
            inflight["handed_back"] = True
        return await real(state, header, pcm, inflight=inflight)

    monkeypatch.setattr(server, "_send_clip", send)
    # He is talking from the first send on: the nested release plays nothing. Not before the flush, which since rule 6
    # (gap C) sends nothing while he talks.
    monkeypatch.setattr(st, "reply_held", lambda: talking["on"])
    asyncio.run(server._flush_lane_held(st, "magnus"))
    waits = [h for h in sock.headers if h.get("type") == "lane_waiting" and h.get("lane") == "magnus"]
    assert [c["header"]["id"] for c in st.lane_held["magnus"]] == ["c2"]
    assert waits and waits[-1]["waiting"] == 1, waits


def test_a_read_with_no_lane_does_not_free_the_live_lane(live, monkeypatch):
    """`command-bridge consumed` sends no lane, whichever agent runs it. Credited to the default lane (93fb224), codex's
    read freed magnus's hold while magnus had not read his turn (the fifth verifier)."""
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "wait, what about the tests")
    asyncio.run(server.handle_consumed(cast(Any, _Req(st, {"cursor": int(turn["id"])}))))
    assert texts(sock) == []
    assert "magnus" not in st.lane_consumed


def test_a_read_with_no_turn_of_his_waiting_releases_nothing(live):
    """After the orb comes back on, a read is not him finishing anything (JJ: held clips wait for him)."""
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    assert "magnus" not in st.lane_awaiting_read, "precondition: no turn of his is waiting on magnus"
    asyncio.run(server.handle_consumed(cast(Any, _Req(st, {"cursor": 0, "lane": "magnus"}))))
    assert texts(sock) == []


def test_a_turn_to_everyone_moves_him_off_the_lane_so_its_hold_waits(live, monkeypatch):
    """"hey everyone" makes `everyone` the live lane, so magnus is no longer live and its hold waits for him to
    come back, like any other lane's. (The re-verifier read a broadcast as leaving magnus live; it does not.)"""
    st, sock = live
    barge_returns_one_to_the_live_hold(st, sock)
    turn = he_says(st, monkeypatch, "hey everyone, where do things stand")
    assert turn.get("lane") == server.lanes_mod.BROADCAST and st.lanes.current == server.lanes_mod.BROADCAST
    lane_reads(st, "magnus", turn)
    assert texts(sock) == []
    assert [c["header"]["text"] for c in st.lane_held["magnus"]] == ["second"]
