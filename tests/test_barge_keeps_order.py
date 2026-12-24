"""An older clip he barged on before it was sent still plays ahead of a reply said after it.

A barge takes a clip that is still waiting for its turn to be sent out of flight, and its sender puts it on the hold only
once it has the clip lock and, for a streamed clip, once the rest is rendered. In between it is on no list, so a reply
said then must still find it ahead (rule 5: an agent's clips reach him in the order it said them).

The real `_on_audio` -> `_maybe_barge` path; the voiceprint is stubbed as in test_live_hold_barge.py.
"""
import asyncio
import threading

import numpy as np
import pytest

from command_bridge import server
from tests.test_live_hold_barge import st, texts  # noqa: F401  (pytest finds the fixture by name)


def _run(drive):
    """A clip that never gets its turn fails here by name, instead of holding the suite."""
    asyncio.run(asyncio.wait_for(drive, 20))


async def _until(done, what):
    for _ in range(500):
        if done():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never happened: {what}")


async def _barge(s):
    """His voice, over what is playing, through the audio path."""
    need = int(server.config.TARGET_SR * server.config.BARGE_IN_MIN_MS / 1000)
    s.user_speaking = s.capturing = True
    s.barge_buf = np.zeros(need - 320, dtype=np.float32)       # carried over from the moment before
    t = np.arange(320) / 16000.0
    frame = (np.sin(2 * np.pi * 220 * t) * 0.3 * 32767).astype(np.int16).tobytes()
    before = s.barges
    await server._on_audio(s, frame, asyncio.get_running_loop())
    assert s.barges == before + 1, "the barge fired"


async def _he_stops(s, how):
    s.user_speaking = False
    s.reply_held = lambda: False                               # his turn has closed and is transcribed
    if how == "mutes":
        s.muted = True                                         # the barge is still open: a mute lets a new reply through
    else:
        await server._release_live_hold(s, "turn_end")


async def _receipts(s, sock):
    """The page plays what it was sent, one clip at a time, until nothing more comes."""
    for h in sock.headers:                                     # (the list grows as receipts bring the next clip)
        if h.get("type") == "audio_header":
            await server._on_control(s, '{"type": "played", "id": "%s"}' % h["id"], sock)
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("how", ["finishes", "mutes"])
def test_a_reply_said_after_the_barge_waits_behind_the_older_unsent_clip(st, how):  # noqa: F811
    s, sock = st

    async def drive():
        await server._speak(s, "A", None, lane="magnus")
        await s._clip_lock.acquire()                           # A is still going out
        b = asyncio.create_task(server._speak(s, "B", None, lane="magnus"))
        await _until(lambda: any(c.get("sent") is False for c in s.lane_inflight.get("magnus", [])), "B waits to be sent")
        await _barge(s)
        sock.headers.clear()
        await _he_stops(s, how)
        c = asyncio.create_task(server._speak(s, "C", None, lane="magnus"))
        await asyncio.sleep(0.3)                               # C is composed and on its way, or on the hold
        assert texts(sock) == [], "A's audio still has the line"
        s._clip_lock.release()
        await asyncio.gather(b, c)
        s.muted = False
        await server._release_live_hold(s, "turn_end")
        await _receipts(s, sock)
    _run(drive())
    assert texts(sock) == ["B", "C"], "the older clip first, each of them once"
    assert not s.lane_held.get("magnus"), "and nothing is left waiting"


@pytest.mark.parametrize("how", ["finishes", "mutes"])
@pytest.mark.parametrize("when", ["before the barge fires", "while he talks on"])
def test_a_reply_composed_while_he_talks_waits_behind_the_older_unsent_clip(st, when, how):  # noqa: F811
    """The reply is there before his turn ends: said as he starts over the older clip, or in the middle of his words."""
    s, sock = st

    async def drive():
        await server._speak(s, "A", None, lane="magnus")
        await s._clip_lock.acquire()                           # A is still going out
        b = asyncio.create_task(server._speak(s, "B", None, lane="magnus"))
        await _until(lambda: any(c.get("sent") is False for c in s.lane_inflight.get("magnus", [])), "B waits to be sent")
        s.user_speaking = s.capturing = True
        if when == "while he talks on":
            await _barge(s)
        c = asyncio.create_task(server._speak(s, "C", None, lane="magnus"))
        await asyncio.sleep(0.2)
        if when == "before the barge fires":
            await _barge(s)
        sock.headers.clear()
        await asyncio.sleep(0.1)
        assert texts(sock) == [], "nothing plays over him"
        await _he_stops(s, how)
        await asyncio.sleep(0.1)
        assert texts(sock) == [], "A's audio still has the line"
        s._clip_lock.release()
        await asyncio.gather(b, c)
        s.muted = False
        await server._release_live_hold(s, "turn_end")
        await _receipts(s, sock)
    _run(drive())
    assert texts(sock) == ["B", "C"], "the older clip first, each of them once"
    assert not s.lane_held.get("magnus"), "and nothing is left waiting"


def _held(s, lane="magnus"):
    return [(c.get("header") or {}).get("text") for c in s.lane_held.get(lane, [])]


def test_a_reply_said_while_the_older_clip_is_still_rendering_waits_behind_it(st, monkeypatch):  # noqa: F811
    """A streamed clip goes back whole, so it reaches the hold only after its last piece: the longest of the gaps."""
    s, sock = st
    s.stream_clients.add(sock)
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)
    second, last, made = threading.Event(), threading.Event(), []

    def pieces(text, voice=None, speed=None, pause=None):
        made.append(text + "1")
        yield text.encode() + b"1|", 22050
        if text == "B":
            second.wait(10)
            yield b"B2|", 22050
            last.wait(10)
            yield b"B3|", 22050
    monkeypatch.setattr(server.tts, "synthesize_stream", pieces)
    log = {}

    async def drive():
        await server._speak(s, "A", None, lane="magnus")
        await s._clip_lock.acquire()
        b = asyncio.create_task(server._speak(s, "B", None, lane="magnus"))
        await _until(lambda: any(c.get("sent") is False for c in s.lane_inflight.get("magnus", [])), "B waits to be sent")
        await _barge(s)
        sock.headers.clear()
        sock.blobs.clear()
        s._clip_lock.release()                                 # B finds itself handed back, and renders its rest
        await _he_stops(s, "finishes")
        c = asyncio.create_task(server._speak(s, "C", None, lane="magnus"))
        await asyncio.sleep(0.1)
        second.set()                                           # C's first piece renders between two of B's
        await _until(lambda: "C1" in made, "C has its first piece, enough to be sent on")
        await asyncio.sleep(0.2)
        log["sent"] = texts(sock)
        last.set()
        await asyncio.gather(b, c)
        await _receipts(s, sock)
    _run(drive())
    assert log["sent"] == [], "C waits while B is still rendering"
    assert texts(sock) == ["B", "C"]
    assert sock.blobs[0] == b"B1|B2|B3|", "and B is whole"


def test_a_clip_whose_later_piece_fails_on_its_way_back_is_held_with_what_there_is(st, monkeypatch):  # noqa: F811
    s, sock = st
    s.stream_clients.add(sock)
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)

    def pieces(text, voice=None, speed=None, pause=None):
        yield text.encode() + b"1|", 22050
        if text == "B":
            raise server.tts.TTSError("the engine died")
    monkeypatch.setattr(server.tts, "synthesize_stream", pieces)

    async def drive():
        await server._speak(s, "A", None, lane="magnus")
        await s._clip_lock.acquire()
        b = asyncio.create_task(server._speak(s, "B", None, lane="magnus"))
        await _until(lambda: any(c.get("sent") is False for c in s.lane_inflight.get("magnus", [])), "B waits to be sent")
        await _barge(s)
        s._clip_lock.release()
        await b
    _run(drive())
    assert _held(s) == ["B"] and s.lane_held["magnus"][0]["pcm"] == b"B1|", "not lost"
    assert not server._parking(s, "magnus"), "and nothing waits behind it any more"


def test_a_hold_he_comes_back_to_muted_goes_on_once_the_older_clip_is_on_it(st):  # noqa: F811
    """He mutes, looks at another lane and comes back, all before the older clip reaches the hold. His mute is only his
    microphone, so the whole hold plays, and the arrival of that clip is what starts it: nothing else would."""
    s, sock = st

    async def drive():
        await server._speak(s, "A", None, lane="magnus")
        await s._clip_lock.acquire()
        b = asyncio.create_task(server._speak(s, "B", None, lane="magnus"))
        await _until(lambda: any(c.get("sent") is False for c in s.lane_inflight.get("magnus", [])), "B waits to be sent")
        await _barge(s)
        sock.headers.clear()
        await _he_stops(s, "finishes")
        await server._speak(s, "C", None, lane="magnus")
        s.muted = True
        await server._set_lane(s, "codex", why="tap")
        await server._set_lane(s, "magnus", why="tap")
        s._clip_lock.release()
        await b
        await _receipts(s, sock)
    _run(drive())
    assert texts(sock) == ["B", "C"], "in order, and without waiting for his unmute"


def test_a_sender_that_never_comes_back_does_not_silence_the_lane(st, monkeypatch):  # noqa: F811
    s, sock = st
    s.parking.append({"lane": "magnus", "id": "gone", "at": server.time.monotonic()})
    asyncio.run(server._speak(s, "C", None, lane="magnus"))
    assert (texts(sock), _held(s)) == ([], ["C"]), "it waits behind the clip on its way back"
    asyncio.run(server._speak(s, "D", None, lane="codex"))
    assert _held(s, "codex") == ["D"] and not server._parking(s, "codex"), "and only its own lane waits"
    asyncio.run(server._return_overdue(s))
    assert texts(sock) == [], "the sweep leaves it alone inside the limit"
    monkeypatch.setattr(server.config, "PARK_MAX_S", 0.0)
    asyncio.run(server._return_overdue(s))                     # the sweep, every two seconds; he does nothing
    assert texts(sock) == ["C"] and not s.parking


def test_a_clip_a_session_switch_caught_while_rendering_still_goes_first(st, monkeypatch):  # noqa: F811
    """He switches away just as the clip is put in flight, and is back before its last piece: its own sender takes it
    out of flight there, not the switch."""
    s, sock = st
    s.stream_clients.add(sock)
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)
    here = [True]
    monkeypatch.setattr(type(s), "is_active", property(lambda _self: here[0]))
    second, last, made = threading.Event(), threading.Event(), []

    def pieces(text, voice=None, speed=None, pause=None):
        made.append(text + "1")
        yield text.encode() + b"1|", 22050
        if text == "B":
            second.wait(10)
            yield b"B2|", 22050
            last.wait(10)
            yield b"B3|", 22050
    monkeypatch.setattr(server.tts, "synthesize_stream", pieces)
    real_cue, log = server._push_cue, {}

    async def cue(state, name, **kw):
        if name == "speaking" and made == ["B1"]:              # the last await before the sender looks again
            here[0] = False
        await real_cue(state, name, **kw)
    monkeypatch.setattr(server, "_push_cue", cue)

    async def drive():
        b = asyncio.create_task(server._speak(s, "B", None, lane="magnus"))
        await _until(lambda: not here[0], "he has switched away")
        await asyncio.sleep(0.05)
        here[0] = True                                         # back, with B still rendering
        c = asyncio.create_task(server._speak(s, "C", None, lane="magnus"))
        await asyncio.sleep(0.1)
        second.set()
        await _until(lambda: "C1" in made, "C has its first piece")
        await asyncio.sleep(0.2)
        log["sent"] = texts(sock)
        last.set()
        await asyncio.gather(b, c)
        await _receipts(s, sock)
    _run(drive())
    assert log["sent"] == [], "C waits while B is still rendering"
    assert texts(sock) == ["B", "C"]
