"""A clip counts as heard only when a receipt says so; one sent and never confirmed comes back as unheard.

JJ: "I didn't hear this last turn. I don't know why he didn't play." the trace (clip
clip-1794786982997-1, via vela 18:59): G1, on a reopen the server flushed the held clips BEFORE broadcasting
channel=true, so the app (its channel still false) dropped the audio with no receipt, and the WebView drops clip
audio by design; G2, a flushed clip counted as delivered at send and nothing waited for a played receipt, so it was
never reported unheard; G3, the flush logged only a count. Fix, red first: (1) the channel state goes out before the
flush; (2) a sent clip stays awaiting its receipt until played / clip_played, and past its duration plus a margin
with none it returns to its lane's hold (the hand goes up, its lane's next watch reports it unheard), deduped by id
so a late receipt can't make him hear it twice; (3) every send and flush stamps the sockets it went to.
"""
import asyncio
import json
import time
from typing import Any

import pytest

from command_bridge import config, server

RATE = 24000


class _Sock:
    def __init__(self):
        self.sent: list = []

    async def send_json(self, obj):
        self.sent.append(("json", obj))

    async def send_bytes(self, b):
        self.sent.append(("bytes", len(b)))


def _clip(cid: str, seconds: float, lane: str) -> dict:
    n = int(seconds * RATE) * 2
    return {"header": {"type": "audio_header", "id": cid, "sample_rate": RATE, "bytes": n, "text": "hi " + cid,
                       "lane": lane},
            "pcm": b"\x00" * n, "at": time.time() - 30, "lane": lane, "session": "t"}


@pytest.fixture
def st(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: stamps.append((stage, kw)))
    s = server.TunnelState("t", token=None)
    sock = _Sock()
    s.clients.add(sock)
    s.channel_open = False
    s.stamps, s.sock = stamps, sock          # for the tests' eyes only
    return s


def _reopen(st):
    asyncio.run(server._on_control(st, json.dumps({"type": "channel", "value": True}), st.sock))


def test_the_channel_goes_out_before_the_flushed_audio(st):
    """G1: the app drops audio it gets while its channel still reads false."""
    lane = st.lanes.current
    st.undelivered.append(_clip("c1", 2.0, lane))
    _reopen(st)
    kinds = [(k, o.get("type") if k == "json" else None) for k, o in st.sock.sent]
    assert ("json", "channel") in kinds and ("json", "audio_header") in kinds
    assert kinds.index(("json", "channel")) < kinds.index(("json", "audio_header")), kinds


def test_a_flushed_clip_awaits_its_receipt(st):
    """G2: it was delivered at send; now it is in flight until a receipt retires it."""
    lane = st.lanes.current
    st.undelivered.append(_clip("c1", 2.0, lane))
    _reopen(st)
    inflight = [(c["header"]["id"], c.get("due")) for c in st.lane_inflight.get(lane, [])]
    assert inflight and inflight[0][0] == "c1" and inflight[0][1] is not None


def test_no_receipt_past_its_length_and_margin_puts_it_back_as_unheard(st):
    lane = st.lanes.current
    st.undelivered.append(_clip("c1", 2.0, lane))
    _reopen(st)
    due = st.lane_inflight[lane][0]["due"]
    assert asyncio.run(server._return_overdue(st, now=due - 1)) == []
    assert asyncio.run(server._return_overdue(st, now=due + 1)) == ["c1"]
    assert [c["header"]["id"] for c in st.lane_held.get(lane, [])] == ["c1"], "back on its hold: the hand goes up"
    assert not st.lane_inflight.get(lane)
    unheard = [kw for stage, kw in st.stamps if stage == "clip_unheard"]
    assert unheard and unheard[0]["id"] == "c1" and unheard[0]["lane"] == lane
    assert any(o.get("type") == "lane_waiting" and o.get("lane") == lane for k, o in st.sock.sent if k == "json")


def test_a_receipt_in_time_keeps_it_heard(st):
    lane = st.lanes.current
    st.undelivered.append(_clip("c1", 2.0, lane))
    _reopen(st)
    due = st.lane_inflight[lane][0]["due"]
    server._clip_played(st, "c1")
    assert asyncio.run(server._return_overdue(st, now=due + 60)) == []
    assert not st.lane_held.get(lane)


def test_a_late_receipt_retires_the_returned_copy_so_he_never_hears_it_twice(st):
    lane = st.lanes.current
    st.undelivered.append(_clip("c1", 2.0, lane))
    _reopen(st)
    asyncio.run(server._return_overdue(st, now=st.lane_inflight[lane][0]["due"] + 1))
    server._clip_played(st, "c1")                       # the receipt arrives after all
    assert not st.lane_held.get(lane)


def test_clips_sent_together_are_due_one_after_another(st):
    """The page plays one at a time, so the second can't have ended before the first."""
    lane = st.lanes.current
    st.undelivered.extend([_clip("c1", 2.0, lane), _clip("c2", 3.0, lane)])
    _reopen(st)
    # one at a time since the clip queue: c2 goes on c1's receipt, which here lands before c1's audio could end
    d1 = st.lane_inflight[lane][0]["due"]
    server._clip_played(st, "c1")
    asyncio.run(server._release_next(st, "played"))
    d2 = st.lane_inflight[lane][0]["due"]
    assert 2.9 <= d2 - d1 <= 3.1
    assert config.RECEIPT_MARGIN_S == 8.0


def test_every_send_and_flush_names_the_sockets_it_went_to(st):
    """G3: the flush logged only a count."""
    lane = st.lanes.current
    st.undelivered.append(_clip("c1", 2.0, lane))
    _reopen(st)
    sent = [kw for stage, kw in st.stamps if stage == "clip_sent"]
    assert sent and sent[0]["id"] == "c1" and len(sent[0]["to"]) == 1 and sent[0]["to"][0]["client"] == "page"
    flushed = [kw for stage, kw in st.stamps if stage == "undelivered_flushed"]
    assert flushed and flushed[0]["ids"] == ["c1"]


def test_a_barge_while_a_flushed_clip_waits_for_the_lock_parks_it_once_and_never_sends_it(st):
    """mizar's F1 (vela 09:57): the undelivered flush's in-flight record had no `sent=False` and its send no
    `inflight=`, so a barge while it waited for the clip lock put it back on the hold AND it was still sent:
    heard twice. Main's pattern for the other two senders: unsent until the lock, parked on False, due only on True."""
    lane = st.lanes.current
    st.channel_open = True
    playing = st.hand_to_client(_clip("c0", 3.0, lane))    # on the speaker, already sent
    playing["sent"] = True
    st.lane_inflight.setdefault(lane, []).append(playing)
    st.undelivered.append(_clip("c1", 2.0, lane))

    async def go():
        await st._clip_lock.acquire()                     # c0's send still holds the lock
        flush = asyncio.create_task(server._flush_undelivered(st))
        for _ in range(10):
            await asyncio.sleep(0)                        # the flush is now waiting for the lock
        await server._return_inflight(st)                 # he barges in
        st._clip_lock.release()
        await flush

    asyncio.run(go())
    sends = [o["id"] for k, o in st.sock.sent if k == "json" and o.get("type") == "audio_header"]
    held = [c["header"]["id"] for c in st.lane_held.get(lane, [])]
    assert sends.count("c1") + held.count("c1") == 1, (sends, held)
    # Since the clip queue (one at a time) c1 never reaches the lock while c0 is on the air: it waits on the hold, so
    # the barge has nothing of it to hand back and it can't be both parked and sent.
    assert "c1" not in sends and held == ["c1"], ("it waits in the server behind the clip on the air", sends, held)
    inflight = [c for c in st.lane_inflight.get(lane, []) if c["header"]["id"] == "c1"]
    assert all(c.get("sent") for c in inflight), "an unsent record is never left in flight"
    assert not [c for c in inflight if c.get("due") is not None and not c.get("sent")]


def test_the_play_timeline_is_the_pages_not_the_sessions(st):
    """mizar's F2: one page plays every session's clips one at a time, so a clip sent for session u right after a
    long one for session t can't end before t's does. Per-session `air_until` made u's deadline too early, and a clip
    he was about to hear came back unheard and played twice."""
    other = server.TunnelState("u", token=None, hub=st.hub)
    lane = st.lanes.current
    a = _clip("a", 20.0, lane)
    b = _clip("b", 2.0, other.lanes.current)
    server._mark_due(st, a)
    server._mark_due(other, b)
    assert b["due"] - a["due"] >= 2.0 - 0.1, (a["due"], b["due"])
    assert other.air_until == st.air_until


def test_a_flushed_clip_the_app_drops_comes_back_unheard(st):
    """The backstop behind the hello flush: an app that drops a flushed clip anyway (its channel still reads closed,
    VoiceService.kt `audio_header`) sends no receipt. That clip must not count as heard: it is in flight with a
    deadline, and past it, back on its lane's hold."""
    lane = st.lanes.current
    st.channel_open = True                                # the server's channel; the app's is stale
    st.undelivered.append(_clip("c1", 2.0, lane))
    assert asyncio.run(server._flush_undelivered(st)) == 1
    rec = [c for c in st.lane_inflight.get(lane, []) if c["header"]["id"] == "c1"]
    assert rec and rec[0].get("sent") is True and rec[0].get("due") is not None
    assert asyncio.run(server._return_overdue(st, now=rec[0]["due"] + 1)) == ["c1"]
    assert [c["header"]["id"] for c in st.lane_held.get(lane, [])] == ["c1"]


def _hello(st):
    return server._on_control(st, json.dumps({"type": "hello", "sample_rate": 16000, "streams": True}), st.sock)


def test_the_held_replies_go_out_after_the_hello_ack_that_carries_the_channel(st):
    """vela 10:04 (mizar's G1, the reconnect edge): the connect flush ran right after `ready`, before the app's hello,
    so an app still reading its channel closed dropped the clips. Now they go on the hello, after its ack."""
    lane = st.lanes.current
    st.channel_open = True
    st.undelivered.append(_clip("c1", 2.0, lane))

    async def go():
        st.awaiting_hello[st.sock] = asyncio.create_task(server._flush_if_no_hello(st, st.sock))
        fallback = st.awaiting_hello[st.sock]
        await _hello(st)
        await asyncio.sleep(0)
        return fallback

    fallback = asyncio.run(go())
    kinds = [o.get("type") for k, o in st.sock.sent if k == "json"]
    assert "hello_ack" in kinds and "audio_header" in kinds, kinds
    assert kinds.index("hello_ack") < kinds.index("audio_header"), kinds
    assert fallback.cancelled(), "the hello replaces the no-hello fallback"
    assert st.sock not in st.awaiting_hello
    assert not [kw for stage, kw in st.stamps if stage == "undelivered_flush_no_hello"]


def _connect(st, monkeypatch, script):
    """A real socket on an in-process server running `handle_ws` (no subprocess, no browser): `script(ws)` drives it
    and returns what it saw."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    async def ready(_state):
        return {"type": "ready"}
    monkeypatch.setattr(server, "_ready_frame", ready)
    monkeypatch.setattr(server, "_start_activity_push", lambda _st, _ws: None)   # the fleet view shells git

    async def go():
        app = web.Application()
        app["state"] = st
        app.router.add_get("/ws", server.handle_ws)
        async with TestClient(TestServer(app)) as c:
            ws = await c.ws_connect("/ws")
            try:
                return await script(ws)
            finally:
                await ws.close()
    return asyncio.run(go())


async def _frames(ws, seconds):
    """Every text frame's type (and id) and 'bytes' for audio, until `seconds` pass with nothing new."""
    out = []
    while True:
        try:
            m = await ws.receive(timeout=seconds)
        except asyncio.TimeoutError:
            return out
        if m.type.name == "TEXT":
            o = json.loads(m.data)
            # an earcon is not a reply clip: the flush announces a reply with one since 0697812 (it marks the barge gate)
            kind = "cue" if o.get("type") == "audio_header" and o.get("cue") else o.get("type")
            out.append((kind, o.get("id"), o.get("channel")))
        elif m.type.name == "BINARY":
            out.append(("bytes", None, None))
        else:
            return out


def test_a_reconnect_sends_no_held_reply_until_the_hello_then_after_its_ack(st, monkeypatch):
    """vela 10:06: the behaviour, on a real socket. Connected, no hello: nothing but `ready`. Hello: the ack carrying
    the channel, THEN the held clip, its audio, and `resumed`."""
    st.clients.clear()
    st.channel_open = True
    st.undelivered.append(_clip("c1", 2.0, st.lanes.current))

    async def script(ws):
        before = await _frames(ws, 0.5)
        await ws.send_str(json.dumps({"type": "hello", "sample_rate": 16000, "streams": True}))
        return before, await _frames(ws, 0.5)

    before, after = _connect(st, monkeypatch, script)
    assert [f[0] for f in before] == ["ready"], before
    kinds = [f[0] for f in after]
    assert kinds[0] == "hello_ack" and after[0][2] is True, after
    assert kinds.index("audio_header") > 0 and kinds.count("audio_header") == 1, after
    assert kinds.index("resumed") > kinds.index("audio_header"), "resumed moves with the flush"


def test_a_client_that_never_says_hello_gets_its_clips_once_and_a_late_hello_sends_nothing_more(st, monkeypatch):
    monkeypatch.setattr(config, "HELLO_FLUSH_BOUND_S", 0.3)
    st.clients.clear()
    st.channel_open = True
    st.undelivered.append(_clip("c1", 2.0, st.lanes.current))

    async def script(ws):
        first = await _frames(ws, 0.8)                           # past the bound, no hello
        await ws.send_str(json.dumps({"type": "hello", "sample_rate": 16000, "streams": True}))
        return first, await _frames(ws, 0.5)

    first, after = _connect(st, monkeypatch, script)
    assert [f[0] for f in first].count("audio_header") == 1, first
    assert [f[0] for f in after] == ["hello_ack"], ("the late hello must not send it again", after)
    stamp = [kw for stage, kw in st.stamps if stage == "undelivered_flush_no_hello"]
    assert len(stamp) == 1 and stamp[0]["bound_s"] == 0.3


def test_a_clip_is_marked_started_when_its_first_audio_goes_out_not_after_its_last(st):
    """`clip_sent` on a streamed clip comes after its last piece, so `synthesized -> clip_sent` read as a new wait when
    it was the rest of the synthesis. `clip_started` is stamped with the first piece on the wire, before the rest is
    even asked for; a clip sent whole is marked started as it is sent."""
    header = {"type": "audio_header", "id": "s2", "lane": st.lanes.current, "sample_rate": RATE, "text": "hi"}
    seen_when_rest_asked: list = []

    def rest():
        seen_when_rest_asked.append([stage for stage, _ in st.stamps])
        yield (b"\x00" * 960,)
    asyncio.run(server._send_streamed(st, header, b"\x00" * 960, rest(), 0))
    started = [kw for stage, kw in st.stamps if stage == "clip_started"]
    assert started == [{"id": "s2", "lane": st.lanes.current, "streamed": True}]
    assert "clip_started" in seen_when_rest_asked[0] and "clip_sent" not in seen_when_rest_asked[0]
    order = [stage for stage, _ in st.stamps if stage in ("clip_started", "clip_sent")]
    assert order == ["clip_started", "clip_sent"]

    st.stamps.clear()
    st.undelivered.append(_clip("w1", 1.0, st.lanes.current))
    _reopen(st)
    order = [(stage, kw.get("id")) for stage, kw in st.stamps if stage in ("clip_started", "clip_sent")]
    assert order == [("clip_started", "w1"), ("clip_sent", "w1")]


def test_a_streamed_clip_names_the_sockets_it_went_to(st):
    """mizar's N1: only whole clips stamped `clip_sent`; a streamed one, the common case, left no trace."""
    header = {"type": "audio_header", "id": "s1", "lane": st.lanes.current, "sample_rate": RATE, "text": "hi"}
    pcm = asyncio.run(server._send_streamed(st, header, b"\x00" * 960, iter([(b"\x00" * 960,)]), 0))
    sent = [kw for stage, kw in st.stamps if stage == "clip_sent"]
    assert pcm and len(sent) == 1 and sent[0]["id"] == "s1" and sent[0]["streamed"] is True
    assert len(sent[0]["to"]) == 1 and sent[0]["to"][0]["client"] == "page"


def test_a_barge_brings_the_play_clock_back_down(st):
    """mizar's N2: the barge empties the page's queue, so the next clip's deadline can't count from the dropped
    clips' end."""
    lane = st.lanes.current
    st.channel_open = True
    st.undelivered.extend([_clip("c1", 30.0, lane), _clip("c2", 30.0, lane)])
    asyncio.run(server._flush_undelivered(st))
    assert st.air_until > time.time() + 25       # c1 on the air; c2 waits in the server (one at a time)
    asyncio.run(server._return_inflight(st))
    assert st.air_until <= time.time() + 0.01
    nxt = _clip("c3", 2.0, lane)
    server._mark_due(st, nxt)
    assert nxt["due"] <= time.time() + 2.0 + config.RECEIPT_MARGIN_S + 0.1


def test_a_second_hello_flushes_nothing(st):
    """A page re-announces its rate with another hello (shell.html); the connect flush is once per socket."""
    lane = st.lanes.current
    st.channel_open = True

    async def go():
        st.awaiting_hello[st.sock] = asyncio.create_task(server._flush_if_no_hello(st, st.sock))
        await _hello(st)
        st.undelivered.append(_clip("c2", 2.0, lane))
        await _hello(st)

    asyncio.run(go())
    assert not [o for k, o in st.sock.sent if k == "json" and o.get("id") == "c2"]


def test_a_client_that_never_says_hello_gets_them_after_the_bound_and_a_stamp(st, monkeypatch):
    """An older app or page with no hello must not wait forever: the fallback flushes, and says so in the log."""
    monkeypatch.setattr(config, "HELLO_FLUSH_BOUND_S", 0.01)
    lane = st.lanes.current
    st.channel_open = True
    st.undelivered.append(_clip("c1", 2.0, lane))

    async def go():
        st.awaiting_hello[st.sock] = asyncio.create_task(server._flush_if_no_hello(st, st.sock))
        await st.awaiting_hello[st.sock]

    asyncio.run(go())
    assert [o.get("id") for k, o in st.sock.sent
            if k == "json" and o.get("type") == "audio_header" and not o.get("cue")] == ["c1"]
    stamp = [kw for stage, kw in st.stamps if stage == "undelivered_flush_no_hello"]
    assert stamp and stamp[0]["bound_s"] == 0.01 and stamp[0]["client"]["client"] == "page"
    assert st.sock not in st.awaiting_hello
    assert config.HELLO_FLUSH_BOUND_S == 0.01                 # monkeypatched; the shipped value below


class _Pending:
    """Stands in for a socket's no-hello fallback task: only membership and `cancel` are read."""
    def cancel(self):
        pass


class _SayReq:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


def test_a_live_clip_said_before_the_hello_waits_and_plays_after_the_older_held_ones(st, monkeypatch):
    """mizar's N4 (vela 10:11): a socket joins the clients at connect, so a live clip said between connect and hello
    went to the app before its hello_ack (dropped while its channel read closed) and played AHEAD of the older held
    replies. A socket awaiting its hello is not listening yet: the clip waits in undelivered and goes in order."""
    monkeypatch.setattr(server.tts, "synthesize", lambda text, **k: (b"\x00\x01" * 2400, RATE))
    monkeypatch.setattr(server.config, "tts_stream", lambda: False)
    lane = st.lanes.current
    st.channel_open = True
    st.undelivered.append(_clip("old", 2.0, lane))            # said while the phone was away
    st.awaiting_hello[st.sock] = _Pending()                   # the phone just reconnected

    req: Any = _SayReq(st, {"text": "the new one", "lane": lane})
    resp: Any = asyncio.run(server.handle_say(req))
    body = json.loads(resp.body.decode())
    assert body["delivered"] is False and body["reason"] == "no_client", body
    assert not [o for k, o in st.sock.sent if k == "json" and o.get("type") == "audio_header"], "nothing before hello"
    assert not [k for k, _ in st.sock.sent if k == "bytes"]

    asyncio.run(_hello(st))
    # one at a time since the clip queue: the new one follows on the old one's receipt
    asyncio.run(server._on_control(st, json.dumps({"type": "played", "id": "old"}), st.sock))
    ids = [o.get("id") for k, o in st.sock.sent if k == "json" and o.get("type") == "audio_header" and not o.get("cue")]
    assert ids == ["old", body["id"]], ("in the order they were said", ids)


def test_a_socket_awaiting_its_hello_gets_no_audio_while_a_ready_one_does(st):
    """Another page already listening (the laptop) still hears a live clip; the reconnecting phone does not get it
    ahead of its own flush."""
    ready, waiting = st.sock, _Sock()
    st.clients.add(waiting)
    st.awaiting_hello[waiting] = _Pending()
    header = {"type": "audio_header", "id": "w1", "lane": st.lanes.current, "sample_rate": RATE, "bytes": 960}
    assert asyncio.run(server._send_clip(st, header, b"\x00" * 960)) is True
    sh = {"type": "audio_header", "id": "s1", "lane": st.lanes.current, "sample_rate": RATE, "text": "hi"}
    asyncio.run(server._send_streamed(st, sh, b"\x00" * 960, iter([(b"\x00" * 960,)]), 0))
    def got(s):
        return [o.get("id") for k, o in s.sent if k == "json" and o.get("type") in ("audio_header", "audio_end")]
    assert got(ready) == ["w1", "s1", "s1"]
    assert got(waiting) == [] and not [k for k, _ in waiting.sent if k == "bytes"], waiting.sent
    sent = {kw["id"]: kw["to"] for stage, kw in st.stamps if stage == "clip_sent"}
    assert len(sent["w1"]) == 1 and len(sent["s1"]) == 1, sent


def test_the_no_hello_bound_is_three_seconds():
    assert config.HELLO_FLUSH_BOUND_S == 3.0


def test_the_serve_sweeps_for_overdue_receipts():
    import inspect
    src = inspect.getsource(server)
    assert "app.on_startup.append(_start_receipt_sweep)" in src and "app.on_cleanup.append(_stop_receipt_sweep)" in src
    assert config.RECEIPT_SWEEP_S == 2.0
