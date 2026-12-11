"""Two pages in one room hear the same line: it is one turn, not two (mizar's live run of one-mic-floor).

mizar's rig (floor_live.py, on 56ca820): two capturing pages, each with its own faint room hum (A 300 Hz, B 2000 Hz).
Ten lines alternate A, B, A, ...; the speaking page carries the line at full level, and the other page hears it too,
40 ms later at a quarter level, as two mics in one room do. 10 lines came back as 17 turns: every line after the first
twice, once from each page. The floor (one socket per utterance) keeps each line whole but did not stop the other
page's copy from becoming a turn of its own.

ROOT CAUSE (mizar's kept rig log on d7296a2): the server had fallen behind (nothing stamped for 57 s, then
5 lines in 9 s), and the socket reader drained each page's queued frames as one batch, because `async for msg in ws`
does not suspend while frames are queued. Page A's whole line closed before page B's copy of it was read. The fix is
in `server._read_frames`: yield after every audio frame, so two backlogged sockets are read in turns.

This replays that rig in-process: the real `_on_audio` and the real `UtteranceBuffer` (energy segmentation, no turn
model), `_emit` counted, the side paths stood in for, as tests/test_one_mic_floor.py does. `_play` interleaves frames
in time, as a server keeping up reads them; `_drain` gives the REAL reader two sockets whose every frame is already
queued, as a server that fell behind finds them. No server, no model.
"""
import asyncio

import numpy as np
import pytest
from aiohttp import WSMsgType

from command_bridge import asr as asr_mod
from command_bridge import config, server

SR = config.TARGET_SR
FRAME = SR // 50                                   # 20 ms, the unit the streams are built in
DELAY = 2                                          # frames: the other page hears the line 40 ms later
HUM = {"A": 300.0, "B": 2000.0}
LINES = ["A", "B", "A", "B", "A", "B"]


class _Sock:
    def __init__(self, name):
        self.name = name
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)


class _Msg:
    def __init__(self, data: bytes):
        self.type = WSMsgType.BINARY
        self.data = data


class _Backlog(_Sock):
    """A socket whose every frame is already queued: iterating it never suspends, as aiohttp's reader doesn't while
    its queue holds messages (a server that fell behind)."""
    def __init__(self, name, frames: list[bytes]):
        super().__init__(name)
        self.frames = frames

    async def __aiter__(self):
        for f in self.frames:
            yield _Msg(f)


class _VoiceCheck:
    def never_voiced(self, _b): return False
    def update(self, _b): return None
    def verdict(self, _b): return True
    def voice_stopped(self, _b): return None


def _speech(n: int, seed: int) -> np.ndarray:
    """n frames of a speech-like signal: a voiced tone with syllable bursts and short gaps (energy segmentation)."""
    # Each seed is a different line, as two utterances differ: its own pitch, pitch movement, syllable rate and phase
    # (the same seed is the same waveform, which is what a second mic hears).
    rng = np.random.default_rng(seed)
    t = np.arange(n * FRAME) / SR
    rate, f0, glide, ph = rng.uniform(2.5, 4.0), rng.uniform(140, 240), rng.uniform(20, 60), rng.uniform(0, 2 * np.pi)
    env = (np.sin(2 * np.pi * rate * t + ph) > -0.3).astype(np.float32)   # syllables with brief dips
    tone = np.sin(2 * np.pi * (f0 + glide * np.sin(2 * np.pi * 0.7 * t + ph)) * t)
    return (0.35 * env * tone + 0.01 * rng.standard_normal(t.size)).astype(np.float32)


def _room(name: str, n: int) -> np.ndarray:
    t = np.arange(n * FRAME) / SR
    return (0.004 * np.sin(2 * np.pi * HUM[name] * t)).astype(np.float32)


def _session(lines: list[str], line_frames: int = 150, heard_by_other: bool = True) -> dict[str, np.ndarray]:
    """Each page's own stream: its room, plus every line, at full level on the speaking page and (when
    `heard_by_other`, one room) a quarter level, DELAY frames later, on the other. 1.5 s of quiet before, 2.5 s after
    each line (well past END_OF_UTTERANCE_MS)."""
    pre, post = 75, 125
    total = len(lines) * (pre + line_frames + post) + DELAY
    out = {p: _room(p, total) for p in ("A", "B")}
    at = 0
    for i, speaker in enumerate(lines):
        at += pre
        s = _speech(line_frames, i)
        other = "B" if speaker == "A" else "A"
        a0 = at * FRAME
        out[speaker][a0:a0 + s.size] += s
        if heard_by_other:
            b0 = (at + DELAY) * FRAME
            out[other][b0:b0 + s.size] += 0.25 * s
        at += line_frames + post
    return out


def _pcm(x: np.ndarray) -> bytes:
    return (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()


@pytest.fixture
def room(monkeypatch, tmp_path):
    """(state, sockets, turns): each turn is the page whose socket held the floor when it closed."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.channel_open = True
    st.buffer = asr_mod.UtteranceBuffer(turn_detector=None)
    st.voice_check = _VoiceCheck()
    monkeypatch.setattr(st, "capture", lambda _s: None)
    turns: list = []
    pages: dict = {}

    async def emit(state, _completed, _loop, _pieces=None, opened=None):
        opened = opened or server._closed_turn(state)
        turns.append(pages.get(opened["socket"].get("socket"), "?"))

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(server, "_emit", emit)
    monkeypatch.setattr(server, "_maybe_barge", nothing)
    monkeypatch.setattr(server, "_release_live_hold", nothing)
    monkeypatch.setattr(server, "_maybe_commit", lambda *_a: None)
    monkeypatch.setattr(server, "_maybe_partial", lambda *_a: None)
    monkeypatch.setattr(config, "voice_close_enabled", lambda: False)
    monkeypatch.setattr(server.timing, "stamp", lambda *_a, **_k: None)

    def connect(ws, sr=SR):
        st.clients.add(ws)
        st.client_srs[ws] = sr
        pages[server._socket_tag(st, ws)["socket"]] = ws.name
    socks = {p: _Sock(p) for p in ("A", "B")}
    for ws in socks.values():
        connect(ws)
    st.connect = connect
    return st, socks, turns


def _play(st, socks, streams):
    """A server keeping up: both pages send every 20 ms and each frame is read as it arrives, A then B."""
    n = min(s.size for s in streams.values()) // FRAME

    async def go():
        loop = asyncio.get_running_loop()
        for i in range(n):
            for p in ("A", "B"):
                await server._on_audio(st, _pcm(streams[p][i * FRAME:(i + 1) * FRAME]), loop, socks[p])
        await server._turns_settled(st)                # closed turns are logged by the session's worker
    asyncio.run(go())


def _frames(x: np.ndarray, ms: int, sr: int) -> list[bytes]:
    """A page's stream cut into `ms` messages at its own rate (48 kHz for a browser page, 16 kHz for the app)."""
    if sr != SR:
        x = np.interp(np.arange(round(x.size * sr / SR)) * SR / sr, np.arange(x.size), x).astype(np.float32)
    step = sr * ms // 1000
    return [_pcm(x[i:i + step]) for i in range(0, x.size - step + 1, step)]


def _drain(st, streams, ms=None, srs=None) -> float:
    """A server that fell behind: every frame of both pages is already queued when the REAL reader (`_read_frames`)
    starts on each socket, both readers running at once. Returns the largest gap, in seconds of audio, between how far
    the two pages had been read at any moment (how far the reading order strays from the order they were spoken)."""
    ms = ms or {"A": 40, "B": 40}
    srs = srs or {"A": SR, "B": SR}
    socks = {p: _Backlog(p, _frames(streams[p], ms[p], srs[p])) for p in ("A", "B")}
    for p, ws in socks.items():
        st.connect(ws, srs[p])
    read = {"A": 0.0, "B": 0.0}
    left = {p: len(ws.frames) for p, ws in socks.items()}
    skew = [0.0]
    on_audio = server._on_audio

    async def counted(state, raw, loop, ws):
        await on_audio(state, raw, loop, ws)
        read[ws.name] += ms[ws.name] / 1000
        left[ws.name] -= 1
        if all(left.values()):                     # while both still have frames queued
            skew[0] = max(skew[0], abs(read["A"] - read["B"]))

    async def go():
        server._on_audio = counted
        try:
            loop = asyncio.get_running_loop()
            await asyncio.gather(*(server._read_frames(st, ws, loop) for ws in socks.values()))
            await server._turns_settled(st)
        finally:
            server._on_audio = on_audio
    asyncio.run(go())
    return skew[0]


def test_one_page_alone_one_turn_per_line(room):
    st, socks, turns = room
    streams = _session(["A", "A", "A"])
    streams["B"] = np.zeros_like(streams["B"])       # B is not there: no frames would come; silence stands in
    _play(st, socks, streams)
    assert turns == ["A", "A", "A"], turns


def test_the_stamps_say_which_page(monkeypatch, tmp_path):
    """For mizar's two-page rerun (vela): utterance_end, floor_taken and turn-closing stamps carry the socket's
    tag and mic label, because two pages on one machine share `client` and `peer`. Runs the REAL `_emit` up to its
    transcription (stubbed to return nothing, so no model loads and it stops before logging a turn)."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.channel_open = True
    st.buffer = asr_mod.UtteranceBuffer(turn_detector=None)
    st.voice_check = _VoiceCheck()
    monkeypatch.setattr(st, "capture", lambda _s: None)
    stamps: list = []

    async def nothing(*_a, **_k):
        return None

    async def no_text(*_a, **_k):
        return ""
    for name in ("_maybe_barge", "_release_live_hold", "_set_agent_state"):
        monkeypatch.setattr(server, name, nothing)
    monkeypatch.setattr(server, "_transcribe_turn", no_text)
    monkeypatch.setattr(server, "_keep_empty_audio", lambda *_a: None)
    monkeypatch.setattr(server, "_maybe_commit", lambda *_a: None)
    monkeypatch.setattr(server, "_maybe_partial", lambda *_a: None)
    monkeypatch.setattr(config, "voice_close_enabled", lambda: False)
    monkeypatch.setattr(config, "transcribing_cue_enabled", lambda: False)
    monkeypatch.setattr(server.timing, "stamp", lambda _s, stage, **kw: stamps.append((stage, kw)))
    socks = {p: _Sock(p) for p in ("A", "B")}
    for p, ws in socks.items():
        st.clients.add(ws)
        st.client_srs[ws] = SR
        st.client_devices[ws] = f"stub {p}"
    _play(st, socks, _session(["A", "B"]))
    ends = [kw for stage, kw in stamps if stage == "utterance_end"]
    assert [e["mic"] for e in ends] == ["stub A", "stub B"], ends
    assert ends[0]["socket"] != ends[1]["socket"] and all(e["socket"] for e in ends), ends
    taken = [kw for stage, kw in stamps if stage == "floor_taken"]
    assert {t["mic"] for t in taken} >= {"stub A", "stub B"}, taken


def test_two_pages_in_one_room_read_in_time_give_one_turn_per_line(room):
    """mizar's rig, read as it arrives: each line is one turn, from the page that said it."""
    st, socks, turns = room
    _play(st, socks, _session(LINES))
    assert turns == LINES, turns


# ---- the server fell behind: the real reader on two backlogged sockets (vela) -----------------------------------

def test_two_backlogged_pages_in_one_room_give_one_turn_per_line(room):
    """Every frame of both pages already queued (mizar's 57 s stall): one turn per line, none lost, each from the page
    that said it. Without the yield the reader drains page A whole, then page B: 6 lines came back as 7 turns."""
    st, _socks, turns = room
    skew = _drain(st, _session(LINES))
    assert turns == LINES, (f"{len(LINES)} lines came back as {len(turns)} turns", turns)
    assert skew < 0.041, skew                       # one 40 ms frame


def test_two_backlogged_pages_in_two_rooms_lose_no_line(room):
    """Each page says its own lines and does not hear the other's: every line is a turn, from its own page."""
    st, _socks, turns = room
    _drain(st, _session(LINES, heard_by_other=False))
    assert turns == LINES, turns


def test_the_app_and_a_browser_page_backlogged_stay_in_time_order(room):
    """The app sends 40 ms at 16 kHz (Protocol.FRAME_SAMPLES), a browser page 40 ms at 48 kHz (shell.html's
    batchSize): different message sizes, the same 40 ms. Read in turns they stay within one frame of each other."""
    st, _socks, turns = room
    skew = _drain(st, _session(LINES), srs={"A": 16000, "B": 48000})
    assert turns == LINES, turns
    assert skew < 0.041, skew


@pytest.mark.parametrize("emit_s", [0.0, 0.05])
def test_two_backlogged_pages_stay_in_time_order_while_a_turn_is_transcribed(room, monkeypatch, emit_s):
    """RED on 11c8556 (mizar's cold live run, 13:54: 10 lines gave 17 turns, about one line out of order). `_on_audio`
    awaits `_emit`, the transcription, inside the socket's reader. While page A's reader waits on its turn, page B's
    reader keeps draining its backlog, much faster than real time, and gets about a line ahead in AUDIO time, so the
    floor goes by arrival order, not by when each line was spoken. The yield cannot help: it evens the reads only
    while neither reader is waiting. 0.05 s stands in for a transcription (0.3-0.6 s live). 0.0 is the control."""
    st, _socks, turns = room
    instant = server._emit

    async def transcribing(state, completed, loop, pieces=None, opened=None):
        await instant(state, completed, loop, pieces, opened)   # records the turn's page first, as `_emit` reads it first
        await asyncio.sleep(emit_s)
    monkeypatch.setattr(server, "_emit", transcribing)
    skew = _drain(st, _session(LINES))
    assert skew < 0.041, f"the two pages' reads drifted {skew:.2f} s apart in audio time (turns {turns})"
    assert turns == LINES, turns


def test_turns_reach_the_log_in_the_order_they_closed(room, monkeypatch):
    """One worker per session (vela): a long first line still being transcribed when a short second one closes
    must not be overtaken by it. Here the first turn's transcription takes 0.2 s and every later one none."""
    st, socks, turns = room
    instant = server._emit
    calls = {"n": 0}

    async def slow_first(state, completed, loop, pieces=None, opened=None):
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(0.2)
        await instant(state, completed, loop, pieces, opened)   # logs the page AFTER its transcription
    monkeypatch.setattr(server, "_emit", slow_first)
    _play(st, socks, _session(LINES, heard_by_other=False))
    assert turns == LINES, turns


def test_pages_sending_different_frame_lengths_drift_apart_when_backlogged(room):
    """How close alternation gets to time order when the two pages' messages are NOT the same length (20 ms vs 40 ms,
    which no current client sends): one message each in turn reads B twice as fast as A, so the reading order strays
    from the order spoken by half of what was queued. Recorded, not fixed (measured: skew 7.0 s of 14.0 s
    queued; 2 lines came back as 3 turns, the first from the page that only heard it)."""
    st, _socks, turns = room
    lines = ["A", "B"]
    skew = _drain(st, _session(lines), ms={"A": 20, "B": 40})
    total = _session(lines)["A"].size / SR
    assert skew >= 0.4 * total, (skew, total)       # B is read about twice as far as A while both have frames left
    print(f"20 ms vs 40 ms: skew {skew:.2f} s of {total:.2f} s queued; turns {turns}")
