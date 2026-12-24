"""His voice still stops a reply after the page's connection dropped and came back.

The page plays on over a drop, but the server forgets who is speaking when its last page goes (`_drop_client`), so the
barge gate was shut for the rest of that reply: he talked and it talked over him. Only the page knows it is still
playing, so its hello says which clip. A hello that says nothing leaves the gate shut: a reconnect with nothing playing
must not take his first words for an interruption. Nor may the end of a reply cut in half, which gets no receipt.

Drives the real `_speak`, `_drop_client`, hello and `_maybe_barge`; no server is started. The page's half is in
test_page_lost_connection.py.
"""
import asyncio
import json
import threading
import time

import numpy as np
import pytest

from command_bridge import server
from tests.test_barge_empty_return import LONG, _Sock, st, texts, utterance  # noqa: F401


def _held(s, lane="magnus"):
    return [c["header"]["text"] for c in s.lane_held.get(lane, [])]


async def send(s, sock, **msg):
    await server._on_control(s, json.dumps(msg), sock)


async def reconnect(s, old, **hello):
    """The page's socket dies and it opens another, whose hello says what it is still playing."""
    await server._drop_client(s, old)
    assert s.clients or s.speaking_lane is None, "precondition: the server forgot who was speaking"
    return await connect(s, **hello)


async def connect(s, **hello):
    new = _Sock()
    s.clients.add(new)
    s.awaiting_hello[new] = asyncio.get_running_loop().create_task(asyncio.sleep(60))
    await send(s, new, type="hello", sample_rate=48000, streams=True, **hello)
    return new


async def he_talks(s):
    before = s.barges
    s.user_speaking = True
    need = int(server.config.TARGET_SR * server.config.BARGE_IN_MIN_MS / 1000)
    await server._maybe_barge(s, np.zeros(need, dtype=np.float32))
    s.user_speaking = False
    return s.barges > before


def stops(sock):
    return [h for h in sock.headers if h.get("type") == "stop_playback"]


async def playing(s):
    await server._speak(s, LONG, None, lane="magnus")
    return s.playing_clip


def test_he_can_stop_a_reply_the_page_kept_playing_over_a_drop(st, monkeypatch):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        assert texts(new) == [], "it has it"
        assert not s.barged_inflight and not _held(s) and s.playing_clip == cid, "in one place only"
        assert await he_talks(s) and stops(new), "his voice stops it"
        await send(s, new, type="played", id=cid, cut="barge_in", heard_s=1, duration_s=2)
        await utterance(s, monkeypatch, "wait")
        await server._release_live_hold(s, "turn_end")
        assert texts(new) == [] and not _held(s), "he cut it, so it doesn't come back"
        assert [r["clip"] for r in s.lane_played["magnus"]] == [cid], "its agent is told, once"

    asyncio.run(drive())


def test_a_sound_that_stops_it_gives_it_back_whole(st, monkeypatch):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        assert await he_talks(s)
        await send(s, new, type="played", id=cid, cut="barge_in", heard_s=1, duration_s=2)
        await utterance(s, monkeypatch, "")
        await server._release_live_hold(s, "turn_end")
        assert texts(new) == [LONG]

    asyncio.run(drive())


def test_talking_to_another_agent_stops_it_and_it_comes_back(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        s.lanes.switch("codex")
        assert await he_talks(s) and stops(new)
        await send(s, new, type="played", id=cid, cut="barge_in", heard_s=1, duration_s=2)
        assert _held(s) == [LONG], "he answered somebody else, so it still waits for him"

    asyncio.run(drive())


def test_the_gate_shuts_when_the_reply_ends(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        assert s.speaking_lane == "magnus" and s.lane_states["magnus"] == "speaking"
        await send(s, new, type="played", id=cid)
        assert s.speaking_lane is None and s.lane_states["magnus"] == "idle" and not await he_talks(s)
        assert not _held(s) and not s.lane_inflight and not s.barged_inflight

    asyncio.run(drive())


def test_a_half_reply_shuts_the_gate_at_its_last_sound_and_comes_again_whole(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await send(s, new, type="half_ended", id=cid)
        assert s.speaking_lane is None and not await he_talks(s), "his words interrupt nobody now"
        await server._return_overdue(s, now=time.time() + 0.01)
        assert texts(new) == [LONG], "at the next sweep, not at a deadline"
        assert s.playing_clip == cid and s.speaking_lane == "magnus"

    asyncio.run(drive())


def test_a_half_reply_comes_again_on_a_clock_that_has_not_moved(st, monkeypatch):  # noqa: F811
    """On Windows before Python 3.13 the clock moves every 16 ms: the hello and his coming back read the same time."""
    s, sock = st
    began = time.time()
    monkeypatch.setattr(server.time, "time", lambda: began)

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await send(s, new, type="half_ended", id=cid)
        await server._return_overdue(s, now=began + 0.01)
        assert texts(new) == [LONG]

    asyncio.run(drive())


def test_a_half_reply_that_sounds_again_is_half_no_longer(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await send(s, new, type="half_ended", id=cid)
        assert s.barged_inflight[cid]["clip"]["half"]
        await reconnect(s, new, playing=cid)
        assert "half" not in server._sent_clip(s, cid)[1]

    asyncio.run(drive())


def test_a_half_reply_still_rendering_comes_again_only_once_it_is_whole(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        clip = s.lane_inflight["magnus"][0]
        clip["streaming"] = True
        clip.pop("due")
        clip.pop("sent_at")
        new = await reconnect(s, sock, playing=cid)
        assert clip.get("due") is None, "no deadline until it is whole"
        await send(s, new, type="half_ended", id=cid)
        await server._return_overdue(s, now=time.time() + 60)
        assert texts(new) == [], "never its first pieces"
        del clip["streaming"]
        await server._return_overdue(s, now=time.time() + 60)
        assert texts(new) == [LONG], "and without waiting for his next turn"

    asyncio.run(drive())


# THE AGENT'S NEXT REPLY, said while the page plays on over the drop. Only the page knows whether it has all of the first.

NEXT = "And the next thing it has to say."


@pytest.mark.parametrize("beside", [False, True], ids=["one page", "a silent page beside it"])
def test_the_next_reply_waits_for_the_half_to_come_again_whole(st, beside):  # noqa: F811
    s, sock = st

    async def drive():
        if beside:                                   # it keeps the reply in flight through the drop
            await connect(s, sound=False)
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await server._speak(s, NEXT, None, lane="magnus")
        assert texts(new) == [], "sent now, it would play after the half, and its receipt would retire the first"
        await send(s, new, type="half_ended", id=cid)
        await server._return_overdue(s, now=time.time() + 0.01)
        assert texts(new) == [LONG], "the first again, whole"
        await send(s, new, type="played", id=cid)
        assert texts(new) == [LONG, NEXT] and not s.lane_played.get("magnus", [{}])[0].get("cut")

    asyncio.run(drive())


@pytest.mark.parametrize("said", ["while the line is down", "once it is back"])
def test_a_streamed_reply_cut_in_half_comes_again_before_the_next(st, monkeypatch, said):  # noqa: F811
    """The line drops in the middle of the stream, as in a real browser: the rest is made for nobody."""
    s, sock = st
    rest = threading.Event()

    def stream(text, voice=None, speed=None, pause=None):
        yield b"\1\0" * 100, 22050
        if text == LONG:
            rest.wait(10)
        yield b"\2\0" * 100, 22050

    monkeypatch.setattr(server.tts, "synthesize_stream", stream)
    s.stream_clients.add(sock)

    async def drive():
        first = asyncio.create_task(server._speak(s, LONG, None, lane="magnus"))
        for _ in range(1000):
            if texts(sock):
                break
            await asyncio.sleep(0.005)
        cid = s.playing_clip
        assert cid and s.lane_inflight["magnus"][0].get("streaming"), "precondition: half of it is out"
        await server._drop_client(s, sock)
        rest.set()
        if said == "while the line is down":
            await server._speak(s, NEXT, None, lane="magnus")
        new = await connect(s, playing=cid)
        if said == "once it is back":
            await server._speak(s, NEXT, None, lane="magnus")
        await first
        assert texts(new) == []
        await send(s, new, type="half_ended", id=cid)
        await server._return_overdue(s, now=time.time() + 0.01)
        assert texts(new) == [LONG]
        await send(s, new, type="played", id=cid)
        assert texts(new) == [LONG, NEXT]

    asyncio.run(drive())


def test_the_next_reply_follows_a_first_that_was_whole(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await server._speak(s, NEXT, None, lane="magnus")
        await send(s, new, type="played", id=cid)
        assert texts(new) == [NEXT] and not s.lane_held.get("magnus")

    asyncio.run(drive())


def test_once_sent_again_it_holds_the_next_reply_back_no_more(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await server._return_inflight(s, keep_playing=False)       # he talked to another lane over it
        await server._flush_lane_held(s, "magnus")
        assert texts(new) == [LONG], "precondition: it went out again, whole"
        await server._speak(s, NEXT, None, lane="magnus")
        assert texts(new) == [LONG, NEXT], "queued on the page behind it, as any next reply is"

    asyncio.run(drive())


# TWO PAGES OPEN, his laptop's and his phone's: every clip goes to both.

def test_a_half_ending_here_is_not_the_end_of_it_on_the_other_page(st):  # noqa: F811
    """The other page never dropped and plays all of it: he can still stop it there, and its receipt ends it."""
    s, sock = st

    async def drive():
        other = await connect(s, sound=True)
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await send(s, new, type="half_ended", id=cid)
        assert s.speaking_lane == "magnus" and s.playing_clip == cid
        await send(s, other, type="played", id=cid)
        assert s.speaking_lane is None and not s.lane_inflight and cid not in s.clip_on

    asyncio.run(drive())


def test_both_drop_and_the_gate_shuts_at_the_last_ones_end(st):  # noqa: F811
    s, sock = st

    async def drive():
        other = await connect(s, sound=True)
        cid = await playing(s)
        await server._drop_client(s, sock)
        await server._drop_client(s, other)
        one, two = await connect(s, playing=cid), await connect(s, playing=cid)
        assert s.playing_clip == cid
        await send(s, one, type="half_ended", id=cid)
        assert s.speaking_lane == "magnus", "it still sounds on the other"
        await send(s, two, type="half_ended", id=cid)
        assert s.speaking_lane is None and not await he_talks(s), "his words interrupt nobody"
        await server._return_overdue(s, now=time.time() + 0.01)
        assert texts(one) == texts(two) == [LONG], "and the reply comes again, whole"

    asyncio.run(drive())


@pytest.mark.parametrize("drops", ["the one that plays", "both"])
def test_a_silent_page_does_not_keep_the_gate_open(st, drops):  # noqa: F811
    """A page he never started, or the phone app's own: it is sent every clip and plays none."""
    s, sock = st

    async def drive():
        silent = await connect(s, sound=False)
        cid = await playing(s)
        assert texts(silent) == [LONG], "precondition: it was sent the clip"
        if drops == "both":
            await server._drop_client(s, silent)
        new = await reconnect(s, sock, sound=True, playing=cid)
        if drops == "both":
            silent = await connect(s, sound=False, playing=None)
        assert s.speaking_lane == "magnus"
        await send(s, new, type="half_ended", id=cid)
        assert s.speaking_lane is None and not await he_talks(s)

    asyncio.run(drive())


def test_a_page_he_starts_counts_from_then_on(st):  # noqa: F811
    s, sock = st

    async def drive():
        page = await connect(s, sound=False)
        await send(s, page, type="hello", sample_rate=48000, streams=True, sound=True)
        cid = await playing(s)
        new = await reconnect(s, sock, playing=cid)
        await send(s, new, type="half_ended", id=cid)
        assert s.speaking_lane == "magnus", "it may be playing it"

    asyncio.run(drive())


def test_what_sounds_where_is_kept_for_a_bounded_number_of_clips(st):  # noqa: F811
    s, sock = st
    for i in range(200):
        server._sounds_on(s, f"c{i}", [sock])
    assert len(s.clip_on) == 64 and "c199" in s.clip_on


@pytest.mark.parametrize("hello", [{}, {"playing": None}, {"playing": "no-such-clip"}, {"playing": ["x"]}, {"playing": 7}])
def test_a_page_playing_nothing_leaves_the_gate_shut(st, hello):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        new = await reconnect(s, sock, **hello)
        assert not await he_talks(s) and cid in s.barged_inflight
        for bad in ("no-such-clip", ["x"], None):
            await send(s, new, type="half_ended", id=bad)
        assert cid in s.barged_inflight

    asyncio.run(drive())


def test_a_whole_reply_still_playing_is_not_called_late_before_it_can_end(st):  # noqa: F811
    s, sock = st

    async def drive():
        cid = await playing(s)
        clip = s.lane_inflight["magnus"][0]
        clip["pcm"] = b"\0" * 22050 * 2 * 30          # half a minute of it
        await reconnect(s, sock, playing=cid)
        await server._return_overdue(s, now=time.time() + server.config.RECEIPT_MARGIN_S + 5)
        assert s.playing_clip == cid
        await server._return_overdue(s, now=clip["due"] + 0.01)
        assert clip not in s.lane_inflight.get("magnus", []), "but it is given up on in the end"

    asyncio.run(drive())


def test_after_a_restart_too_and_the_clip_is_not_sent_again(st):  # noqa: F811
    """The restored clips are on their hold, and the page is still playing the first."""
    s, sock = st

    async def drive():
        s.lane_held["magnus"] = [
            {"header": {"type": "audio_header", "id": cid, "text": text, "lane": "magnus", "sample_rate": 22050},
             "pcm": b"\0" * 400, "at": time.time(), "unheard": True} for cid, text in (("c1", LONG), ("c2", "the next"))]
        new = await reconnect(s, sock, playing="c1")
        assert texts(new) == [], "it has the first, and the next waits for its end"
        assert _held(s) == ["the next"] and s.lane_states["magnus"] == "speaking"
        await send(s, new, type="played", id="c1")
        assert texts(new) == ["the next"]
        assert await he_talks(s) and stops(new)

    asyncio.run(drive())
