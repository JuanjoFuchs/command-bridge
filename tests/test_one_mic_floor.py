"""Two pages capturing into one session: one spoken line must stay one turn.

mizar's live two-socket run, 2026-11-15 ~18:11 (vela 18:12, owned by procyon 2026-11-18 11:19): page A looped one ~9 s
line on a fake mic, page B sent silence, and the line came back as two identical turns 2 s apart, both stamped A.
`_on_audio` feeds every capturing socket's frames into the ONE hub segmenter, so B's silence lands between A's frames:
in samples every pause in his line doubles, a 0.9 s breath reads as 1.8 s, past END_OF_UTTERANCE_MS, and the line
closes mid-sentence; the rest becomes a second turn.

vela 11:27:55: one capturing socket holds the floor from the frame that opens the utterance until it closes; the other
sockets' frames are dropped meanwhile, and the drop is stamped (how many, which socket) so heard_via stays honest.

Drives the real `_on_audio` and the real `UtteranceBuffer` (energy segmentation, no turn model); `_emit` is replaced by
a counter, and the barge, capture, partial and commit side paths are stood in for. No server, no model.
"""
import asyncio

import numpy as np
import pytest

from command_bridge import asr as asr_mod
from command_bridge import config, server

SR = config.TARGET_SR
FRAME = SR // 50                                   # 20 ms, as a page sends


class _Sock:
    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)


class _VoiceCheck:
    def never_voiced(self, _b): return False
    def update(self, _b): return None
    def verdict(self, _b): return True
    def voice_stopped(self, _b): return None
    def reset(self): return None


def _line() -> list[np.ndarray]:
    """One spoken line in 20 ms frames: 2 s of speech, a 0.9 s breath (under END_OF_UTTERANCE_MS), 2 s more, 3 s quiet."""
    t = np.arange(FRAME) / SR
    speech = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    quiet = np.zeros(FRAME, dtype=np.float32)
    return [speech] * 100 + [quiet] * 45 + [speech] * 100 + [quiet] * 150


def _pcm(x: np.ndarray) -> bytes:
    return (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()


@pytest.fixture
def room(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.channel_open = True
    st.buffer = asr_mod.UtteranceBuffer(turn_detector=None)
    st.voice_check = _VoiceCheck()
    monkeypatch.setattr(st, "capture", lambda _s: None)
    closed: list = []
    stamps: list = []

    async def emit(_state, completed, _loop, _pieces=None, opened=None):
        closed.append(completed[2] - completed[1])

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(server, "_emit", emit)
    monkeypatch.setattr(server, "_maybe_barge", nothing)
    monkeypatch.setattr(server, "_release_live_hold", nothing)
    monkeypatch.setattr(server, "_maybe_commit", lambda *_a: None)
    monkeypatch.setattr(server, "_maybe_partial", lambda *_a: None)
    monkeypatch.setattr(config, "voice_close_enabled", lambda: False)
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: stamps.append((stage, kw)))
    a, b = _Sock(), _Sock()
    for ws in (a, b):
        st.clients.add(ws)
        st.client_srs[ws] = SR
    return st, a, b, closed, stamps


def _play(st, frames_by_socket):
    async def go():
        loop = asyncio.get_running_loop()
        for ws, frame in frames_by_socket:
            await server._on_audio(st, _pcm(frame), loop, ws)
        await server._turns_settled(st)                # a closed turn is logged by the session's worker
    asyncio.run(go())


def test_one_socket_speaking_alone_gives_one_turn(room):
    """The baseline: the line, from one page, is one utterance (its 0.9 s breath is inside a turn)."""
    st, a, _b, closed, _stamps = room
    _play(st, [(a, f) for f in _line()])
    assert len(closed) == 1, closed


def test_a_second_page_sending_silence_does_not_split_his_line(room):
    """mizar's 11-15 run: B's silence interleaved with A's line. One line, one turn."""
    st, a, b, closed, _stamps = room
    quiet = np.zeros(FRAME, dtype=np.float32)
    frames = []
    for f in _line():
        frames += [(a, f), (b, quiet)]
    _play(st, frames)
    assert len(closed) == 1, ("one line came back as several turns", closed)


def test_the_frames_dropped_while_another_socket_holds_the_floor_are_stamped(room):
    st, a, b, closed, stamps = room
    quiet = np.zeros(FRAME, dtype=np.float32)
    frames = []
    for f in _line():
        frames += [(a, f), (b, quiet)]
    _play(st, frames)
    held = [kw for stage, kw in stamps if stage == "floor_dropped"]
    assert held, "the drop is stamped, so heard_via can say another socket was sending"
    assert sum(kw["frames"] for kw in held) > 0 and all(kw.get("client") for kw in held), held


B_LEVEL = 0.002                                    # page B's room: under SILENCE_RMS_FLOOR, and a value A never sends


def test_his_line_is_his_page_alone_from_its_first_frame(room, monkeypatch):
    """mizar's W1 (vela 11:38): before anyone held the floor both sockets still fed the one segmenter, so the start of
    his line was diluted with the other page's room (its pre-roll interleaved, his first syllables late or clipped).
    The floor is decided from each socket's OWN frames, and the segmenter gets only the holder's audio, pre-roll
    included. B sends first here, so it is the page feeding the quiet before he speaks."""
    st, a, b, closed, _stamps = room
    got: list = []

    async def emit(_state, completed, _loop, _pieces=None, opened=None):
        got.append(completed[0].copy())
        closed.append(completed[2] - completed[1])
    monkeypatch.setattr(server, "_emit", emit)
    b_frame = np.full(FRAME, B_LEVEL, dtype=np.float32)
    frames = []
    for f in _line():
        frames += [(b, b_frame), (a, f)]
    _play(st, frames)
    assert len(got) == 1, closed
    b_value = np.float32(np.int16(B_LEVEL * 32767) / 32768.0)
    assert not np.any(np.isclose(got[0], b_value, atol=1e-6)), "page B's audio is in his line"
    speech_at = int(np.argmax(np.abs(got[0]) > 0.05))
    assert speech_at >= int(0.15 * SR), ("his own pre-roll is there before the first voiced sample", speech_at)


A_LEVEL = 0.003                                    # page A's own room before he speaks: under the floor too


def test_his_pre_roll_is_his_own_page_not_the_one_that_fed_the_quiet(room, monkeypatch):
    """W1's ring: B fed the room for a second (it sent first); A's own quiet arrived meanwhile and went to A's ring.
    When A's voice takes the floor, A's ring goes in first, so the 0.2 s before his first syllable is A's room. Without
    the ring it would be B's. Each page's quiet carries a level the other never sends."""
    st, a, b, closed, _stamps = room
    got: list = []

    async def emit(_state, completed, _loop, _pieces=None, opened=None):
        got.append(completed[0].copy())
        closed.append(completed[2] - completed[1])
    monkeypatch.setattr(server, "_emit", emit)
    b_room = np.full(FRAME, B_LEVEL, dtype=np.float32)
    a_room = np.full(FRAME, A_LEVEL, dtype=np.float32)
    frames = [(b, b_room)] * 25                                        # B alone: it is the page feeding the quiet
    frames += [x for _ in range(25) for x in ((b, b_room), (a, a_room))]   # both quiet: A's goes to its ring
    for f in _line():
        frames += [(b, b_room), (a, f)]
    _play(st, frames)
    assert len(got) == 1, closed
    head = got[0][: int(np.argmax(np.abs(got[0]) > 0.05))]
    levels = np.unique(np.round(np.abs(head), 4))
    assert head.size >= int(0.15 * SR), head.size
    assert np.isclose(levels, A_LEVEL, atol=2e-4).any(), ("his own room is the pre-roll", levels)
    assert not np.isclose(levels, B_LEVEL, atol=2e-4).any(), ("page B's room is in his pre-roll", levels)


def test_a_page_that_goes_leaves_no_ring_and_no_idle_socket_behind(room):
    """mizar on ee06bca (vela 18:05): when a socket went, floor_rings and floor_idle_ws kept it and up to 0.3 s of its
    audio, and his phone reconnects all day. _drop_client forgets both."""
    st, a, b, _closed, _stamps = room
    quiet = np.full(FRAME, 0.001, dtype=np.float32)
    _play(st, [(b, quiet), (a, quiet), (b, quiet), (a, quiet)])      # B feeds the quiet; A's quiet goes to its ring
    assert st.floor_idle_ws is b and a in st.floor_rings, "the setup: B idle, A ringed"

    async def drop(ws):
        await server._drop_client(st, ws)
    asyncio.run(drop(a))
    assert a not in st.floor_rings
    asyncio.run(drop(b))
    assert st.floor_idle_ws is None and b not in st.floor_rings


def test_after_the_line_closes_the_other_page_can_take_the_floor(room):
    """The floor is the utterance's, not the socket's: once A's line closes, B speaking opens the next one."""
    st, a, b, closed, _stamps = room
    _play(st, [(a, f) for f in _line()])
    _play(st, [(b, f) for f in _line()])
    assert len(closed) == 2, closed


QUIET_FIRST = [np.zeros(FRAME, dtype=np.float32)] * 50     # a room to measure, or the first words read as its noise


def _gone(st, ws):
    async def go():
        await server._client_gone(st, ws, asyncio.get_running_loop())
        await server._turns_settled(st)
    asyncio.run(go())


@pytest.mark.parametrize("at", [50, 120], ids=["mid-word", "in his breath"])
def test_another_device_dropping_off_leaves_his_sentence_whole(room, at):
    st, a, b, closed, _stamps = room
    line = QUIET_FIRST + _line()
    _play(st, [(a, f) for f in line[:50 + at]])
    _gone(st, b)
    assert closed == [] and st.buffer.utterance_open
    _play(st, [(a, f) for f in line[50 + at:]])
    assert len(closed) == 1 and closed[0] > 6, ("one sentence, all of it", closed)


def test_the_device_he_speaks_into_dropping_off_logs_what_he_said(room):
    """At once, though the other microphone stays on."""
    st, a, b, closed, _stamps = room
    st.mics.says(b, True, server.time.monotonic())
    _play(st, [(a, f) for f in QUIET_FIRST + _line()[:80]])
    _gone(st, a)
    assert st.capturing and len(closed) == 1 and not st.buffer.utterance_open
    assert not st.errors
