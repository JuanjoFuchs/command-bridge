"""A barge whose utterance has NO words gives the clip it cut back, whole, from the start.

"Playback stopped mid. Turn." The barge gate passed one second scoring 0.161 against a floor of 0.15, cut an
11.5 s reply 0.9 s in, and the utterance transcribed to nothing; spec 025 drops the clip he talked over as heard,
so the reply was gone. In the log, 2 of 109 barges were wordless (0.161, 0.208) and the lowest real one scored 0.223
against his worst second of 0.20, so no floor separates them: the utterance decides instead, and a wordless one
plays the interrupted clip again from the start.

Drives the real paths: `_speak` out, `_maybe_barge` (voiceprint stubbed), the page's cut receipt through
`_on_control`, his utterance through `_emit_closed` (ASR stubbed), and asserts on what reaches the wire.
NO SERVER IS STARTED HERE.
"""
import asyncio
import json
import threading
import time
import types

import numpy as np
import pytest

from command_bridge import server

LONG = "the long answer he never got to hear"


class _Sock:
    def __init__(self):
        self.headers, self.blobs = [], []

    async def send_json(self, p):
        self.headers.append(p)

    async def send_bytes(self, d):
        self.blobs.append(d)


@pytest.fixture
def st(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    s = server.TunnelState("t", token=None, gate_enabled=False)
    s.lanes = server.lanes_mod.LaneRegistry("magnus")
    s.lanes.add("codex")
    s.lanes.switch("magnus")
    s.channel_open = True
    s.cues_enabled = False
    s.consumed_cursor = -1
    s.lane_consumed = {}
    sock = _Sock()
    s.clients.add(sock)
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode() * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    monkeypatch.setattr(type(s.embedder), "available", property(lambda _self: True))
    monkeypatch.setattr(s.embedder, "embed", lambda _x: [0.1] * 192)
    monkeypatch.setattr(server.voiceprint, "match", lambda _e: ("me", 0.161))   # the wordless barge's score, just over
    monkeypatch.setattr(server.config, "barge_in_enabled", lambda: True)
    monkeypatch.setattr(server.config, "barge_in_threshold", lambda: 0.15)
    return s, sock


def texts(sock):
    return [h.get("text") for h in sock.headers if h.get("type") == "audio_header"]


async def barge(s, sock):
    """He (or a sound) talks over the clip on the speaker; the page stops it and sends its cut receipt."""
    playing = s.playing_clip
    s.speaking_lane = s.speaking_lane or "magnus"
    s.user_speaking = True
    need = int(server.config.TARGET_SR * server.config.BARGE_IN_MIN_MS / 1000)
    before = s.barges
    await server._maybe_barge(s, np.zeros(need, dtype=np.float32))
    assert s.barges == before + 1, "precondition: the barge fired"
    await server._on_control(s, json.dumps({"type": "played", "id": playing, "cut": "barge_in",
                                            "heard_s": 0.9, "duration_s": 2.3}), sock)
    s.user_speaking = False
    sock.headers.clear()
    sock.blobs.clear()
    return playing


async def utterance(s, monkeypatch, text):
    """His utterance closes and is transcribed to `text`; the turn worker then ends his turn."""
    monkeypatch.setattr(s.recognizer, "transcribe", lambda _samples: text)
    # (no voiceprint for the turn itself; put back after, so a later barge still has its gate: the hub owns it)
    real = s.hub.embedder
    s.hub.embedder = types.SimpleNamespace(available=False)
    try:
        await server._emit_closed(s, ((np.zeros(1600, dtype=np.float32), 0.0, 1.0), None),
                                  asyncio.get_running_loop())
    finally:
        s.hub.embedder = real


def test_a_wordless_barge_plays_the_cut_clip_again_whole(st, monkeypatch):
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        await barge(s, sock)
        await utterance(s, monkeypatch, "")

    log = {}

    async def drive2():
        await drive()
        log["first"] = s.lane_played["magnus"][0]["clip"]

    asyncio.run(drive2())
    assert texts(sock) == [LONG], "the reply he lost to a sound plays again"
    assert b"".join(sock.blobs) == LONG.encode() * 8, "from the start, all of it"
    assert not s.lane_held.get("magnus") and s.barge_cut is None
    replay = next(h for h in sock.headers if h.get("type") == "audio_header")
    assert replay["id"] != log["first"] and replay["replay_of"] == log["first"], "a new play, a new id"


def test_a_late_cut_receipt_for_the_first_play_leaves_the_replay_alone(st, monkeypatch):
    """mizar's E2: a slow second page sends its cut receipt for the FIRST play after the replay went out. Under one id
    it retired the replay (heard anywhere is heard), so a replay then cut or dropped never came back."""
    s, sock = st
    other = _Sock()
    s.clients.add(other)

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        first = await barge(s, sock)
        await utterance(s, monkeypatch, "")
        await server._on_control(s, json.dumps({"type": "played", "id": first, "cut": "barge_in",
                                                "heard_s": 0.9, "duration_s": 2.3}), other)

    asyncio.run(drive())
    assert texts(sock) == [LONG]
    assert [c["header"]["text"] for c in s.lane_inflight.get("magnus", [])] == [LONG], "the replay is still owed"


def test_a_clip_heard_to_its_end_as_a_sound_cut_in_does_not_play_again(st, monkeypatch):
    """The page played it through, and a sound tripped the barge before that receipt came. The server took it as cut;
    the receipt says he heard all of it, and under a replay's new id his page would not refuse it."""
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        playing = s.playing_clip
        s.speaking_lane, s.user_speaking = "magnus", True
        need = int(server.config.TARGET_SR * server.config.BARGE_IN_MIN_MS / 1000)
        await server._maybe_barge(s, np.zeros(need, dtype=np.float32))
        assert s.barges == 1 and s.barge_cut, "precondition: the barge fired and kept the clip aside"
        s.user_speaking = False
        sock.headers.clear()
        await server._on_control(s, json.dumps({"type": "played", "id": playing}), sock)
        await utterance(s, monkeypatch, "")

    asyncio.run(drive())
    assert texts(sock) == [] and not s.lane_held.get("magnus")


def test_a_clip_his_page_skipped_is_not_replayed_after_the_newer_one_he_heard(st, monkeypatch):
    """The page drops the first with no receipt and plays the second through. Until the first one's deadline the server
    takes it as playing, so a sound seems to cut it; replayed, it would follow the newer one."""
    s, sock = st

    async def drive():
        await server._speak(s, "the first", None, lane="magnus")
        first = s.playing_clip
        await server._speak(s, "the second", None, lane="magnus")
        second = next(h["id"] for h in sock.headers if h.get("type") == "audio_header" and h["text"] == "the second")
        await server._on_control(s, json.dumps({"type": "played", "id": second}), sock)
        assert s.playing_clip == first, "precondition: the server still takes the skipped one as playing"
        await barge_no_receipt(s)
        sock.headers.clear()
        await utterance(s, monkeypatch, "")
        await server._return_overdue(s, now=time.time() + 3600)
        return first

    first = asyncio.run(drive())
    assert texts(sock) == [] and not s.lane_held.get("magnus")
    assert [p["cut"] for p in s.lane_played["magnus"] if p["clip"] == first] == ["barge_in"], "its agent is told, once"


def test_another_clips_full_play_does_not_cost_him_the_replay(st, monkeypatch):
    """A late receipt for an earlier clip says nothing about the one the sound cut."""
    s, sock = st

    async def drive():
        await server._speak(s, "an earlier one", None, lane="magnus")
        earlier = s.playing_clip
        s.lane_inflight.clear()                          # its deadline passed, and its receipt is still on its way
        await server._speak(s, LONG, None, lane="magnus")
        await barge(s, sock)
        await server._on_control(s, json.dumps({"type": "played", "id": earlier}), sock)
        await utterance(s, monkeypatch, "")

    asyncio.run(drive())
    assert texts(sock) == [LONG]


def test_a_replay_cut_by_a_second_wordless_barge_still_names_the_first_play(st, monkeypatch):
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        first = await barge(s, sock)
        await utterance(s, monkeypatch, "")
        await barge(s, sock)
        await utterance(s, monkeypatch, "")
        return first

    first = asyncio.run(drive())
    again = [h for h in sock.headers if h.get("type") == "audio_header"]
    assert [h.get("text") for h in again] == [LONG] and again[0]["replay_of"] == first


def test_the_replays_full_play_clears_the_first_plays_phone_notice(st, monkeypatch):
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        first = s.playing_clip
        server.notices.add(s.session, first, "magnus", LONG)
        await barge(s, sock)
        await utterance(s, monkeypatch, "")
        replay = next(h for h in sock.headers if h.get("type") == "audio_header")["id"]
        await server._on_control(s, json.dumps({"type": "played", "id": replay}), sock)
        return first

    first = asyncio.run(drive())
    assert not server.notices.resolve(s.session, first), "already resolved by the replay's full play"
    assert s.lane_played["magnus"][-1]["text"] == LONG, "the agent's record of the replay carries its words"


def test_a_barge_with_words_still_drops_the_clip(st, monkeypatch):
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        await barge(s, sock)
        await utterance(s, monkeypatch, "wait, stop")

    asyncio.run(drive())
    assert LONG not in texts(sock), "he spoke over it, so he heard what he wanted of it (spec 025)"
    assert not s.lane_held.get("magnus") and s.barge_cut is None


def test_a_clip_still_streaming_goes_back_once_it_is_whole(st, monkeypatch):
    """A barge early in a long reply finds most of it unrendered (2.3 s of 11.5). The replay must be the whole reply."""
    s, sock = st
    s.stream_clients.add(sock)
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)
    gate = threading.Event()
    five_s = b"\x01\x00" * 22050 * 5          # five seconds of 16-bit audio at 22050 Hz

    def pieces(text, voice=None, speed=None, pause=None):
        yield b"first-piece|", 22050
        gate.wait(10)                      # the rest renders after the barge and his empty utterance
        yield five_s, 22050
    monkeypatch.setattr(server.tts, "synthesize_stream", pieces)
    log = {}

    async def drive():
        talk = asyncio.create_task(server._speak(s, LONG, None, lane="magnus"))
        for _ in range(500):
            if any(c.get("sent") for c in s.lane_inflight.get("magnus", [])):
                break
            await asyncio.sleep(0.01)
        await barge(s, sock)
        await utterance(s, monkeypatch, "")
        log["before_whole"] = texts(sock)
        gate.set()
        await talk

    asyncio.run(drive())
    assert log["before_whole"] == [], "not replayed from a record holding only its first piece"
    replay = [h for h in sock.headers if h.get("type") == "audio_header"]
    assert [h.get("text") for h in replay] == [LONG]
    assert sock.blobs[-1] == b"first-piece|" + five_s, "the whole reply, rendered after the barge"
    # Its stream ended after the barge and marked the cut copy due, moving the play clock 5 s out; nothing of that
    # copy is on the page, so the replay's receipt is due one length from now, not two.
    due_in = s.lane_inflight["magnus"][0]["due"] - time.time()
    assert due_in < 5 + server.config.RECEIPT_MARGIN_S + 2, f"receipt due in {due_in:.1f} s"


@pytest.mark.parametrize("held", [False, True], ids=["said meanwhile", "on the hold"])
def test_nothing_newer_plays_while_the_cut_clip_is_still_being_made(st, monkeypatch, held):
    """A sound cuts a long reply early, and its agent's next one is ready before the rest of the first is. The first
    comes back once it is whole, so the next one waits for it (rule 5)."""
    s, sock = st
    s.stream_clients.add(sock)
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)
    first_cut = threading.Event()

    def pieces(text, voice=None, speed=None, pause=None):
        yield text.encode() * 8, 22050
        if text == LONG:
            first_cut.wait(10)
            yield b"the rest", 22050
            yield b"and its end", 22050
    monkeypatch.setattr(server.tts, "synthesize_stream", pieces)
    log = {}

    async def drive():
        rest = asyncio.Event()
        real = server._finish_cut

        async def slow(*a):
            await rest.wait()
            return await real(*a)
        monkeypatch.setattr(server, "_finish_cut", slow)
        talk = asyncio.create_task(server._speak(s, LONG, None, lane="magnus"))
        while not any(c.get("sent") for c in s.lane_inflight.get("magnus", [])):
            await asyncio.sleep(0.01)
        await barge_no_receipt(s)
        sock.headers.clear()
        first_cut.set()
        if held:
            s.lane_held["magnus"] = [{"header": {"type": "audio_header", "id": "2", "text": "the next", "lane": "magnus"},
                                      "pcm": b"next", "at": time.time()}]
        await utterance(s, monkeypatch, "")
        if not held:
            await server._speak(s, "the next", None, lane="magnus")
        assert texts(sock) == [], "the next one overtook it"
        await server._return_overdue(s, now=time.time() + 60)
        log["told"] = [p.get("cut") for p in s.lane_played.get("magnus", [])]
        rest.set()
        await talk
        replay = next(h["id"] for h in sock.headers if h.get("type") == "audio_header" and h["text"] == LONG)
        await server._on_control(s, json.dumps({"type": "played", "id": replay}), sock)
        await server._release_live_hold(s, "turn_end")

    asyncio.run(asyncio.wait_for(drive(), 20))
    assert texts(sock) == [LONG, "the next"]
    assert log["told"] == [], "its agent isn't told it was cut: it is about to play again"


def test_a_clip_a_sound_cut_comes_back_behind_an_older_one_on_the_hold(st, monkeypatch):
    """His page dropped both. The older one is back on its hold when a sound seems to cut the newer, so the newer is not
    the oldest there: ahead of the older one it played first, and the older one then never did (rule 5)."""
    s, sock = st

    async def drive():
        await server._speak(s, "one", None, lane="magnus")
        await server._speak(s, "two", None, lane="magnus")
        s.lane_inflight["magnus"][1]["due"] += 60
        await server._return_overdue(s, now=s.lane_inflight["magnus"][0]["due"] + 0.01)
        assert [c["header"]["text"] for c in s.lane_held["magnus"]] == ["one"], "precondition"
        await barge_no_receipt(s)
        sock.headers.clear()
        await utterance(s, monkeypatch, "")
        await server._release_live_hold(s, "turn_end")
        for _ in range(2):
            for c in list(s.lane_inflight.get("magnus", [])):
                await server._on_control(s, json.dumps({"type": "played", "id": c["header"]["id"]}), sock)

    asyncio.run(drive())
    assert texts(sock) == ["one", "two"]


def test_a_reply_that_takes_long_to_make_keeps_its_place(st, monkeypatch):
    """Its lane waits for it at most PARK_MAX_S after its last sign of life, not after the sound that cut it."""
    s, sock = st
    s.stream_clients.add(sock)
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)
    monkeypatch.setattr(server.config, "PARK_MAX_S", 1.0)
    first_cut = threading.Event()

    def pieces(text, voice=None, speed=None, pause=None):
        yield text.encode() * 8, 22050
        if text == LONG:
            first_cut.wait(10)
            for _ in range(6):
                time.sleep(0.3)
                yield b"a piece", 22050
    monkeypatch.setattr(server.tts, "synthesize_stream", pieces)

    async def drive():
        talk = asyncio.create_task(server._speak(s, LONG, None, lane="magnus"))
        while not any(c.get("sent") for c in s.lane_inflight.get("magnus", [])):
            await asyncio.sleep(0.01)
        await barge_no_receipt(s)
        sock.headers.clear()
        first_cut.set()
        s.lane_held["magnus"] = [{"header": {"type": "audio_header", "id": "2", "text": "the next", "lane": "magnus"},
                                  "pcm": b"next", "at": time.time()}]
        await utterance(s, monkeypatch, "")
        while not talk.done():
            await server._parking_expired(s)
            await asyncio.sleep(0.05)
        await talk

    asyncio.run(asyncio.wait_for(drive(), 20))
    assert texts(sock)[:1] == [LONG]


@pytest.mark.parametrize("where", ["on the hold", "waiting to be sent"])
def test_a_full_receipt_that_comes_after_the_sound_was_settled_drops_the_replay(st, monkeypatch, where):
    """He heard all of it, and the page said so late: the replay, under its new id, would be a second play (rule 3)."""
    s, sock = st
    _player(s, monkeypatch)

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        first = s.playing_clip
        await barge_no_receipt(s)
        sock.headers.clear()
        s.warm = True                                            # so the replay stays on its hold for now
        await utterance(s, monkeypatch, "")
        assert [c["header"]["replay_of"] for c in s.lane_held["magnus"]] == [first], "precondition"
        s.warm = False
        heard = json.dumps({"type": "played", "id": first})
        if where == "on the hold":
            await server._on_control(s, heard, sock)
            assert [h["waiting"] for h in sock.headers if h.get("type") == "lane_waiting"][-1] == 0, "his hand comes down"
            await server._release_live_hold(s, "turn_end")
        else:
            async with s._clip_lock:
                release = asyncio.create_task(server._release_live_hold(s, "turn_end"))
                while not s.lane_inflight.get("magnus"):
                    await asyncio.sleep(0)
                await server._on_control(s, heard, sock)
            await release

    asyncio.run(drive())
    assert texts(sock) == [] and not s.lane_held.get("magnus") and not s.lane_inflight.get("magnus")


def test_a_full_receipt_for_a_replay_drops_the_replay_made_after_it(st, monkeypatch):
    """Sounds cut it twice. The second replay names the first play, not the one between, which is the one he heard."""
    s, sock = st
    _player(s, monkeypatch)

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        first = s.playing_clip
        await barge_no_receipt(s)
        await utterance(s, monkeypatch, "")
        await server._release_live_hold(s, "turn_end")
        second = s.lane_inflight["magnus"][0]["header"]["id"]
        assert second != first, "precondition"
        await barge_no_receipt(s)
        sock.headers.clear()
        s.warm = True                                            # so the second replay stays on its hold for now
        await utterance(s, monkeypatch, "")
        assert [c["header"]["replay_of"] for c in s.lane_held["magnus"]] == [first], "precondition"
        s.warm = False
        await server._on_control(s, json.dumps({"type": "played", "id": second}), sock)
        await server._release_live_hold(s, "turn_end")

    asyncio.run(drive())
    assert texts(sock) == [] and not s.lane_held.get("magnus")


def _player(s, monkeypatch):
    """The phone app is connected, and its player loses its route when `s.warm` is set (`_player_warming`)."""
    s.warm = False
    monkeypatch.setattr(server, "_player_warming", lambda _s, now=None: s.warm)


@pytest.mark.parametrize("words", ["", "a real interruption"], ids=["a sound", "words"])
def test_a_barge_keeps_what_waits_for_the_phones_player(st, monkeypatch, words):
    """Said while the player had no route, it was in no queue the page had, and the barge dropped it with nobody told.
    It goes on its hold (rules 1, 2 and 7), and nothing starts until his turn has ended (rule 6)."""
    s, sock = st
    _player(s, monkeypatch)

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        s.warm = True
        await server._speak(s, "two", None, lane="magnus")
        await server._speak(s, "three", None, lane="magnus")
        assert [c["header"]["text"] for c in s.undelivered] == ["two", "three"], "precondition"
        s.user_speaking = True
        await barge(s, sock)
        assert not s.undelivered and [c["header"]["text"] for c in s.lane_held["magnus"]] == ["two", "three"]
        s.warm, s.speech_pending = False, 1                      # his turn is still being read
        await server._release_for_player(s, "report")
        assert texts(sock) == [], "rule 6: not into him"
        s.speech_pending = 0
        await utterance(s, monkeypatch, words)
        s.lane_awaiting_read.clear()                             # (its agent has read his turn)
        await server._release_live_hold(s, "turn_end")
        assert len(texts(sock)) == 1, "one at a time, never a row of them"
        for _ in range(3):
            for c in list(s.lane_inflight.get("magnus", [])):
                await server._on_control(s, json.dumps({"type": "played", "id": c["header"]["id"]}), sock)

    asyncio.run(drive())
    assert texts(sock) == ([] if words else [LONG]) + ["two", "three"]


def test_what_waited_for_the_player_comes_back_behind_an_older_held_clip(st, monkeypatch):
    """He said something its agent has not read, so the hold stays; the newer clip waits behind the older one (rule 5)."""
    s, sock = st
    _player(s, monkeypatch)

    async def drive():
        await server._speak(s, "one", None, lane="magnus")
        s.warm = True
        await server._speak(s, "two", None, lane="magnus")
        await server._return_overdue(s, now=time.time() + 60)
        s.lane_awaiting_read["magnus"] = 5
        sock.headers.clear()
        s.warm = False
        await server._release_for_player(s, "report")
        assert texts(sock) == []
        assert not [h for h in sock.headers if h.get("type") == "resumed"], "nothing arrived, so nothing says so"
        s.lane_consumed["magnus"] = 5
        await server._release_live_hold(s, "read")
        await server._on_control(s, json.dumps({"type": "played", "id": s.playing_clip}), sock)

    asyncio.run(drive())
    assert texts(sock) == ["one", "two"]


def test_the_cut_clip_plays_before_what_was_queued_behind_it(st, monkeypatch):
    """The barge also sends back the reply queued behind it; the cut one is older, so it goes first."""
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        await server._speak(s, "and a follow-up", None, lane="magnus")
        await barge(s, sock)
        assert [c["header"]["text"] for c in s.lane_held.get("magnus", [])] == ["and a follow-up"], "precondition"
        await utterance(s, monkeypatch, "")

    asyncio.run(drive())
    assert texts(sock)[:1] == [LONG]


def test_an_utterance_closed_before_the_barge_does_not_decide_it(st, monkeypatch):
    """A turn queued ahead of the barge is not the one it cut into: the clip waits for that one."""
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        await barge(s, sock)
        assert s.barge_cut is not None
        s.barge_cut["at"] = time.monotonic() + 100        # the barge came after this utterance closed
        await utterance(s, monkeypatch, "")

    asyncio.run(drive())
    assert texts(sock) == [] and s.barge_cut is not None


def test_a_wordless_utterance_long_after_the_barge_replays_nothing(st, monkeypatch):
    """The barge's own utterance never closed (a mute discarded it); a later sound must not replay a stale reply."""
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        await barge(s, sock)
        s.barge_cut["at"] -= server.config.BARGE_OPEN_MAX_QUIET_S + 5
        await utterance(s, monkeypatch, "")

    asyncio.run(drive())
    assert texts(sock) == [] and s.barge_cut is None


def test_a_cross_lane_barge_returns_the_clip_once(st, monkeypatch):
    """Talking to codex over magnus already sends magnus's clip back (spec 026); an empty utterance adds no copy."""
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        s.lanes.switch("codex")
        s.speaking_lane = "magnus"
        await barge(s, sock)
        await utterance(s, monkeypatch, "")

    asyncio.run(drive())
    assert [c["header"]["text"] for c in s.lane_held.get("magnus", [])] == [LONG]


async def barge_no_receipt(s):
    """A barge whose cut receipt has not arrived yet: the barge tracks the clip (`barged_inflight`) until it does."""
    s.speaking_lane = s.speaking_lane or "magnus"
    s.user_speaking = True
    need = int(server.config.TARGET_SR * server.config.BARGE_IN_MIN_MS / 1000)
    await server._maybe_barge(s, np.zeros(need, dtype=np.float32))
    s.user_speaking = False


def test_the_replay_takes_the_clip_from_the_barges_tracking(st, monkeypatch):
    """With no receipt yet the barge still tracks the clip; once the wordless utterance sends it back, the sweep must
    not give it the barge's fate too (cut, its agent told it was cut) while it is about to play again."""
    s, sock = st

    async def drive():
        await server._speak(s, LONG, None, lane="magnus")
        first = s.playing_clip
        await barge_no_receipt(s)
        assert first in s.barged_inflight, "precondition: the barge tracks it"
        sock.headers.clear()
        await utterance(s, monkeypatch, "")
        assert first not in s.barged_inflight and not s.lane_inflight["magnus"][0].get("barged")
        await server._return_overdue(s, now=time.time() + 60)   # its old deadline long past
        return first

    first = asyncio.run(drive())
    assert texts(sock) == [LONG], "replayed"
    told = [r for recs in s.lane_played.values() for r in recs if r.get("clip") == first and r.get("no_receipt")]
    assert told == [], "and never also given the cut fate"


def test_a_restart_between_the_barge_and_his_words_takes_the_cut_fate_and_replays_nothing(st, monkeypatch, tmp_path):
    """The rule: `barge_cut` lives in memory only, so a restart between the barge and his words never replays; the
    clip takes ruling 7's fate (cut, nothing heard, its agent told), and a wordless utterance after it plays nothing."""
    s, sock = st

    async def before():
        await server._speak(s, LONG, None, lane="magnus")
        first = s.playing_clip
        await barge_no_receipt(s)
        assert s.barge_cut is not None, "precondition: a replay was waiting on his words"
        return first

    first = asyncio.run(before())
    server._persist_held(s)                          # the restart
    s2 = server.TunnelState("t", token=None, gate_enabled=False)
    s2.lanes, s2.channel_open, s2.cues_enabled, s2.consumed_cursor, s2.lane_consumed = s.lanes, True, False, -1, {}
    sock2 = type(sock)()
    s2.clients.add(sock2)
    server._restore_held(s2)
    assert s2.barge_cut is None
    assert not any((c.get("header") or {}).get("id") == first for c in s2.lane_held.get("magnus", []))
    cut = [r for r in s2.lane_played.get("magnus", []) if r.get("clip") == first]
    assert cut and cut[0]["cut"] == "barge_in" and cut[0]["heard_s"] == 0.0, "cut, nothing heard, its agent told"
    monkeypatch.setattr(type(s2.embedder), "available", property(lambda _self: True))

    async def after():
        await utterance(s2, monkeypatch, "")
    asyncio.run(after())
    assert texts(sock2) == [], "nothing replayed after the restart"
