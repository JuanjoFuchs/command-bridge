"""A live-lane reply streams piece by piece; a held one is still sent whole (JJ).

The whole clip used to wait on its last synthesized piece — 1-6 s — before he heard its first,
which alone takes ~0.2 s. These drive `handle_say`, the real path, and read what went on the wire.
"""
import asyncio
import json

import pytest

from command_bridge import server


class _Sock:
    def __init__(self):
        self.frames = []

    async def send_json(self, payload):
        self.frames.append(("json", payload))

    async def send_bytes(self, data):
        self.frames.append(("bytes", data))


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self.headers = {}
        self.query = {}
        self.remote = "127.0.0.1"
        self._body = body

    async def json(self):
        return self._body


PIECES = [b"\x01\x00" * 10, b"\x02\x00" * 20, b"\x03\x00" * 30]


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("kepler")
    st.channel_open = True
    st.cues_enabled = False
    st.sock = _Sock()
    st.clients.add(st.sock)
    st.stream_clients.add(st.sock)   # this page's `hello` said `streams: true`
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    calls = []

    def stream(text, voice=None, speed=None, pause=None):
        calls.append(text)
        for p in PIECES:
            yield p, 24000

    monkeypatch.setattr(server.tts, "synthesize_stream", stream)
    monkeypatch.setattr(server.tts, "synthesize",
                        lambda text, voice=None, speed=None, pause=None: (b"".join(PIECES), 24000))
    st.stream_calls = calls
    return st


def say(state, lane, text="Hello there. How are you?"):
    resp = asyncio.run(server.handle_say(_Req(state, {"text": text, "lane": lane})))
    return json.loads(resp.body.decode("utf-8"))


def _audio_frames(sock):
    """The frames of the reply clip only (cues are off in this fixture)."""
    out = []
    for kind, payload in sock.frames:
        if kind == "json" and payload.get("type") not in ("audio_header", "audio_end"):
            continue
        out.append((kind, payload))
    return out


def test_a_live_reply_goes_out_header_then_each_piece_then_end(state):
    out = say(state, "magnus")
    assert out["delivered"] is True
    frames = _audio_frames(state.sock)
    kinds = [k for k, _ in frames]
    assert kinds == ["json", "bytes", "bytes", "bytes", "json"]
    header, end = frames[0][1], frames[-1][1]
    assert header["type"] == "audio_header" and header["streamed"] is True
    assert [p for k, p in frames if k == "bytes"] == PIECES
    assert end == {"type": "audio_end", "id": header["id"]}


def test_the_in_flight_record_holds_the_whole_clip(state):
    """A clip handed back on reconnect or barge is re-sent from here, so it must be complete."""
    out = say(state, "magnus")
    clip = state.lane_inflight["magnus"][-1]
    assert clip["header"]["id"] == out["id"]
    assert clip["pcm"] == b"".join(PIECES)


def test_the_spoken_log_records_the_streamed_reply(state, tmp_path):
    say(state, "magnus", "Streamed and logged.")
    said = (tmp_path / "t.said.jsonl").read_text(encoding="utf-8")
    assert "Streamed and logged." in said


def test_a_page_that_never_declared_streams_gets_the_whole_clip(state):
    """An older shell still open in a tab would play only the first piece of a streamed clip, so
    one undeclared page anywhere sends every clip whole.

    **Verify by mutation:** drop the `stream_clients` check in `_speak_now` and this goes red."""
    old = _Sock()
    state.clients.add(old)
    say(state, "magnus")
    frames = _audio_frames(state.sock)
    assert [k for k, _ in frames] == ["json", "bytes"]
    assert not frames[0][1].get("streamed")
    assert frames[1][1] == b"".join(PIECES)


def test_a_streamed_reply_sent_again_whole_is_not_announced_as_a_stream(state):
    """A streamed reply that comes back from the page (barge-in returns it to its hold) is sent again
    WHOLE, by `_send_clip`: one header, one bytes frame, no `audio_end`. If that header still says
    `streamed: true`, the page opens a stream, plays the one piece, then waits forever for the rest:
    no `played` receipt, and every clip queued behind it never plays.

    Measured 2026-11-17: magnus's streamed clip 111 went back to the hold at 15:20:59 and was flushed
    at 15:26:16. He heard it (15:26:38, *"I don't understand where this turn is coming from."*), the
    page never receipted it, and clip 123 queued behind it never played."""
    say(state, "magnus", "First, the reply he barges into.")
    first_id = [p for k, p in _audio_frames(state.sock) if k == "json"][0]["id"]
    asyncio.run(server._return_inflight(state, keep_playing=False))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == [first_id], "precondition"
    state.sock.frames.clear()

    asyncio.run(server._flush_lane_held(state, "magnus"))

    frames = _audio_frames(state.sock)
    assert [k for k, _ in frames] == ["json", "bytes"]
    assert frames[0][1]["id"] == first_id
    assert not frames[0][1].get("streamed"), "a header announcing a stream needs an audio_end that never comes"
    assert frames[1][1] == b"".join(PIECES)


def test_a_stream_handed_back_while_waiting_for_the_lock_is_parked_whole_and_never_sent(state):
    """Barge-in while a streamed reply waits for the clip lock: it never reached the page, so it goes to
    the hold WHOLE (every piece, not just the first) and its sender does not stream it afterwards."""
    async def _run():
        await state._clip_lock.acquire()
        task = asyncio.create_task(server.handle_say(_Req(state, {"text": "Queued behind.", "lane": "magnus"})))
        for _ in range(1000):
            await asyncio.sleep(0.005)   # real time: it renders on another thread
            if state.lane_inflight.get("magnus"):
                break
        else:
            raise AssertionError("precondition: the reply never reached the lock")
        await server._return_inflight(state)
        state._clip_lock.release()
        await task

    asyncio.run(_run())
    # Nothing holds it once parked (he is not talking, no turn of his is waiting), so the release sends it at
    # once: exactly one header, NOT a stream, and every piece in one frame.
    frames = _audio_frames(state.sock)
    assert [k for k, _ in frames] == ["json", "bytes"], "sent once, whole"
    assert not frames[0][1].get("streamed")
    assert frames[1][1] == b"".join(PIECES)
    assert not state.lane_held.get("magnus")


def _in_the_gap(state, monkeypatch, during):
    """Flush one held clip, and run `during()` where the flush first awaits: the clip is off its hold, not yet sent."""
    say(state, "magnus", "The older one.")
    asyncio.run(server._return_inflight(state, keep_playing=False))
    [older] = [c["header"]["id"] for c in state.lane_held["magnus"]]
    state.sock.frames.clear()
    real, ran = server._set_agent_state, []

    async def paused(st, value, lane):
        if value == "speaking" and not ran:
            ran.append(True)
            await during()
        await real(st, value, lane)

    monkeypatch.setattr(server, "_set_agent_state", paused)
    asyncio.run(server._flush_lane_held(state, "magnus"))
    assert ran, "precondition: the flush reached its first await"
    return older


def _headers(state):
    return [p["text"] for k, p in _audio_frames(state.sock) if k == "json" and p["type"] == "audio_header"]


def test_a_clip_off_its_hold_is_on_the_air_before_the_flush_awaits_anything(state, monkeypatch):
    """Mutation: put it in flight after the agent state and the cue, and this goes red."""
    seen = []

    async def during():
        seen.append((server._on_air(state), await server._flush_lane_held(state, "magnus")))

    _in_the_gap(state, monkeypatch, during)
    assert seen == [(True, 0)] and _headers(state) == ["The older one."]


def test_a_reply_ready_while_a_held_clip_is_going_out_waits_behind_it(state, monkeypatch):
    """It took the clip lock first: it played ahead of the older clip, which waited for its whole render. Mutation: let
    `behind` read only the hold, and this goes red."""
    async def during():
        await server._speak(state, "The newer one.", None, lane="magnus")

    older = _in_the_gap(state, monkeypatch, during)
    assert _headers(state) == ["The older one."]
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": older}), state.sock))
    assert _headers(state) == ["The older one.", "The newer one."], "and the first one's receipt sends it"


def test_a_barge_while_a_held_clip_is_going_out_puts_it_back_unsent(state, monkeypatch):
    """Mutation: put it in flight after the agent state, and the barge finds nothing to hand back."""
    state.talking = False
    monkeypatch.setattr(state, "reply_held", lambda: state.talking)

    async def during():
        state.talking = True
        await server._return_inflight(state)

    older = _in_the_gap(state, monkeypatch, during)
    assert _headers(state) == [] and [c["header"]["id"] for c in state.lane_held["magnus"]] == [older]


@pytest.mark.parametrize("newer", [True, False])
@pytest.mark.parametrize("muted", [False, True])
def test_a_held_clip_whose_send_hangs_never_silences_the_lane(state, monkeypatch, newer, muted):
    """Its send never gets as far as the page. Past its deadline it goes back, both play in order, and the send that
    wakes late adds nothing. Mutation: give a released clip no deadline, and nothing is ever heard again."""
    say(state, "magnus", "The older one.")
    asyncio.run(server._return_inflight(state, keep_playing=False))
    state.lane_held["magnus"][0].pop("due", None)       # as a clip held from the start, never sent before
    state.sock.frames.clear()
    real, hung = server._set_agent_state, []

    async def _run():
        wake = asyncio.Event()

        async def hangs_once(st, value, lane):
            if value == "speaking" and not hung:
                hung.append(True)
                await wake.wait()
            await real(st, value, lane)

        monkeypatch.setattr(server, "_set_agent_state", hangs_once)
        stuck = asyncio.create_task(server._flush_lane_held(state, "magnus"))
        while not hung:
            await asyncio.sleep(0)
        [clip] = state.lane_inflight["magnus"]
        if newer:
            await server._speak(state, "The newer one.", None, lane="magnus")
        state.muted = muted                             # his microphone: it holds no clip that was on its way
        await server._return_overdue(state, now=clip["due"] - 1)
        assert _headers(state) == [], "inside its deadline the older one keeps its place"
        await server._return_overdue(state, now=clip["due"] + 1)
        assert _headers(state) == ["The older one."]
        await server._on_control(state, json.dumps({"type": "played", "id": clip["header"]["id"]}), state.sock)
        wake.set()
        await stuck

    asyncio.run(asyncio.wait_for(_run(), 20))
    assert _headers(state) == ["The older one.", "The newer one."][:1 + newer] and not state.lane_held.get("magnus")


def test_a_clip_put_back_by_a_barge_is_not_overdue_the_moment_it_goes_out_again(state, monkeypatch):
    """It still carries the deadline of its first play. Mutation: keep that one, and the sweep takes it back at once."""
    say(state, "magnus", "The older one.")
    asyncio.run(server._return_inflight(state, keep_playing=False))
    state.lane_held["magnus"][0]["due"] = 1.0
    real, seen = server._set_agent_state, []

    async def swept(st, value, lane):
        if value == "speaking" and not seen:
            seen.append(await server._return_overdue(st))
        await real(st, value, lane)

    monkeypatch.setattr(server, "_set_agent_state", swept)
    asyncio.run(server._flush_lane_held(state, "magnus"))
    assert seen == [[]]


def test_a_send_that_has_started_is_not_taken_back_for_being_slow(state, monkeypatch):
    """A long clip on a slow phone link outlasts the time it had to start. Mutation: leave that deadline on, and the
    sweep puts back a clip that is on its way, to go out twice."""
    say(state, "magnus", "The older one.")
    asyncio.run(server._return_inflight(state, keep_playing=False))
    state.sock.frames.clear()
    real, swept = state.sock.send_bytes, []

    async def slow(data):
        swept.append(await server._return_overdue(state, now=server.time.time() + 3600))
        await real(data)

    monkeypatch.setattr(state.sock, "send_bytes", slow)
    asyncio.run(server._flush_lane_held(state, "magnus"))
    assert swept == [[]] and _headers(state) == ["The older one."]


def test_an_off_lane_reply_is_held_whole_and_never_streamed(state):
    out = say(state, "kepler")
    assert out["held_off_lane"] is True
    assert _audio_frames(state.sock) == [], "nothing of it goes out while he is on another lane"
    held = state.lane_held["kepler"][-1]
    assert held["pcm"] == b"".join(PIECES)
    assert not held["header"].get("streamed")
