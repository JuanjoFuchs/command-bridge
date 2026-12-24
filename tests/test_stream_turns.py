"""Who renders next while a reply streams, and what a cut leaves behind.

Two faults of streaming on an engine that costs a quarter of a second per second of speech: another lane's clip
rendered whole in the middle of the live reply (a long silence), and a reply he cut went on rendering while
the next one waited for it. These drive `_speak` with a stand-in voice that records what it renders.
"""
import asyncio
import json
import threading

import pytest

from command_bridge import server


class _Sock:
    def __init__(self):
        self.wire = []          # ("start", text) | ("bytes", data) | ("end", id)
        self.ids = {}

    async def send_json(self, p):
        if p.get("type") == "audio_header":
            self.ids[p["text"]] = p["id"]
            self.wire.append(("start", p["text"]))
        elif p.get("type") == "audio_end":
            self.wire.append(("end", p["id"]))

    async def send_bytes(self, d):
        self.wire.append(("bytes", d))


@pytest.fixture
def st(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(server.config, "tts_stream", lambda: True)
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    monkeypatch.setattr(server, "_SYNTH_GATE", server._SynthGate())
    s = server.TunnelState("t", token=None, gate_enabled=False)
    s.lanes = server.lanes_mod.LaneRegistry("magnus")
    s.lanes.add("kepler")
    s.channel_open, s.cues_enabled = True, False
    s.sock = _Sock()
    s.clients.add(s.sock)
    s.stream_clients.add(s.sock)
    s.rendered, s.block = [], {}

    def stream(text, voice=None, speed=None, pause=None):
        for i in range(4):
            name = f"{text}{i}"
            if name in s.block:
                assert s.block[name].wait(5), f"{name} was never let go"
            s.rendered.append(name)
            yield name.encode(), 24000

    monkeypatch.setattr(server.tts, "synthesize_stream", stream)
    return s


async def until(ok, what):
    for _ in range(500):
        if ok():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never happened: {what}")


def run(coro):
    async def bounded():
        await asyncio.wait_for(coro, 15)
    asyncio.run(bounded())


async def cut(s, text):
    await server._on_control(s, json.dumps({"type": "played", "id": s.sock.ids[text], "cut": "barge_in",
                                            "heard_s": 0.5, "duration_s": 9}), s.sock)


def test_the_live_reply_renders_through_while_another_lanes_clip_waits(st):
    async def drive():
        st.block["off0"] = threading.Event()
        off = asyncio.create_task(server._speak(st, "off", None, lane="kepler"))
        await asyncio.sleep(0.05)                                   # kepler's first piece holds the gate
        live = asyncio.create_task(server._speak(st, "live", None, lane="magnus"))
        await asyncio.sleep(0.05)
        st.block["off0"].set()
        await asyncio.gather(live, off)

    run(drive())
    assert st.rendered == ["off0", "live0", "live1", "live2", "live3", "off1", "off2", "off3"]
    assert st.lane_held["kepler"][0]["pcm"] == b"off0off1off2off3", "held whole, in order"


def test_a_live_intent_still_streams_when_a_reply_arrives_behind_it(st):
    """The intent holds the clip lock the reply waits for; the reply's kept place must not starve the intent."""
    async def drive():
        st.block["intent1"] = threading.Event()
        first = asyncio.create_task(server._speak(st, "intent", None, lane="magnus", intent=True))
        await until(lambda: ("start", "intent") in st.sock.wire, "the intent starts")
        reply = asyncio.create_task(server._speak(st, "reply", None, lane="magnus"))
        await asyncio.sleep(0.05)
        st.block["intent1"].set()
        await asyncio.gather(first, reply)

    run(drive())
    assert [w[1] for w in st.sock.wire if w[0] == "start"] == ["intent", "reply"]
    assert st.rendered.count("intent3") == 1


def test_a_reply_waiting_for_him_to_finish_lets_other_lanes_render(st):
    async def drive():
        talking = [True]
        st.reply_held = lambda: talking[0]
        live = asyncio.create_task(server._speak(st, "live", None, lane="magnus"))
        await until(lambda: "live0" in st.rendered, "the first piece renders")
        await asyncio.sleep(0.05)
        await server._speak(st, "off", None, lane="kepler")         # hangs if the waiting reply keeps the gate
        assert "live1" not in st.rendered
        talking[0] = False
        await live

    run(drive())
    assert st.rendered[-3:] == ["live1", "live2", "live3"]


def test_a_reply_that_waited_for_him_keeps_its_place_again_once_it_starts(st):
    async def drive():
        talking = [True]
        st.reply_held = lambda: talking[0]
        live = asyncio.create_task(server._speak(st, "live", None, lane="magnus"))
        await until(lambda: "live0" in st.rendered, "the first piece renders")
        await asyncio.sleep(0.05)
        st.block["off0"] = threading.Event()
        off = asyncio.create_task(server._speak(st, "off", None, lane="kepler"))
        await asyncio.sleep(0.05)                                   # kepler is mid-piece when he stops talking
        talking[0] = False
        await until(lambda: ("bytes", b"live0") in st.sock.wire, "the reply starts")
        st.block["off0"].set()
        await asyncio.gather(live, off)

    run(drive())
    assert st.rendered == ["live0", "off0", "live1", "live2", "live3", "off1", "off2", "off3"]


def test_the_next_reply_does_not_wait_for_the_rest_of_one_he_cut(st):
    async def drive():
        st.block["old1"] = threading.Event()
        old = asyncio.create_task(server._speak(st, "old", None, lane="magnus"))
        await until(lambda: ("bytes", b"old0") in st.sock.wire, "the old reply starts")
        await cut(st, "old")
        new = asyncio.create_task(server._speak(st, "new", None, lane="magnus"))
        await asyncio.sleep(0.05)
        st.block["old1"].set()                                      # the one piece already rendering when he cut it
        await asyncio.gather(old, new)

    run(drive())
    assert [r for r in st.rendered if r.startswith("old")] == ["old0", "old1"], "nobody will hear the rest"
    assert ("bytes", b"old1") not in st.sock.wire
    assert [w for w in st.sock.wire if w[0] == "bytes"][-4:] == [("bytes", b"new%d" % i) for i in range(4)]
    assert ("end", st.sock.ids["old"]) in st.sock.wire, "the page is told the cut clip is over"


def test_a_cut_still_undecided_renders_its_rest_behind_the_next_reply(st):
    """Until his words decide the barge the clip may be replayed, so its rest is rendered, but last."""
    async def drive():
        st.block["old1"] = threading.Event()
        old = asyncio.create_task(server._speak(st, "old", None, lane="magnus"))
        await until(lambda: ("bytes", b"old0") in st.sock.wire, "the old reply starts")
        rec = st.lane_inflight["magnus"][0]
        st.barge_cut = {"lane": "magnus", "rec": rec, "at": 0.0}
        await cut(st, "old")
        new = asyncio.create_task(server._speak(st, "new", None, lane="magnus"))
        await asyncio.sleep(0.05)
        st.block["old1"].set()
        await asyncio.gather(old, new)
        assert rec["pcm"] == b"old0old1old2old3", "whole, should it be given back"

    run(drive())
    assert st.rendered.index("new3") < st.rendered.index("old3")


def test_a_cut_clip_back_on_a_hold_goes_out_only_once_whole(st):
    """He talked to another lane over it, then came back before its rest was rendered."""
    async def drive():
        st.block["old1"] = threading.Event()
        old = asyncio.create_task(server._speak(st, "old", None, lane="magnus"))
        await until(lambda: ("bytes", b"old0") in st.sock.wire, "the old reply starts")
        await server._return_inflight(st, keep_playing=False, track="barge")
        st.sock.wire.clear()
        assert await server._flush_lane_held(st, "magnus") == 0, "still rendering: not sent"
        assert ("start", "old") not in st.sock.wire
        st.block["old1"].set()
        await old

    run(drive())
    assert ("bytes", b"old0old1old2old3") in st.sock.wire, "sent whole, by itself, once it was"
    assert not st.lane_held.get("magnus")


def test_a_page_leaving_does_not_cut_the_reply_for_the_page_still_playing_it(st):
    async def drive():
        st.block["old1"] = threading.Event()
        old = asyncio.create_task(server._speak(st, "old", None, lane="magnus"))
        await until(lambda: ("bytes", b"old0") in st.sock.wire, "the old reply starts")
        await server._return_inflight(st, track="disconnect")
        st.block["old1"].set()
        await old

    run(drive())
    assert ("bytes", b"old3") in st.sock.wire


def test_a_clip_to_everyone_still_streams_when_a_live_reply_arrives_behind_it(st):
    """Its lane is not the live one, but it streams under the clip lock the reply waits for."""
    async def drive():
        st.block["all1"] = threading.Event()
        everyone = asyncio.create_task(server._speak(st, "all", None, lane=server.lanes_mod.BROADCAST))
        await until(lambda: ("start", "all") in st.sock.wire, "the clip to everyone starts")
        reply = asyncio.create_task(server._speak(st, "reply", None, lane="magnus"))
        await asyncio.sleep(0.05)
        st.block["all1"].set()
        await asyncio.gather(everyone, reply)

    run(drive())
    assert [w[1] for w in st.sock.wire if w[0] == "start"] == ["all", "reply"]


def test_a_reply_whose_first_piece_fails_gives_its_place_up(st, monkeypatch):
    """Nothing after the failure in `_speak_now` runs, so its place would block every other lane for good."""
    ok = server.tts.synthesize_stream

    def stream(text, **kw):
        if text == "broken":
            raise server.tts.TTSError("no voice")
        yield from ok(text, **kw)
    monkeypatch.setattr(server.tts, "synthesize_stream", stream)

    async def drive():
        with pytest.raises(server.tts.TTSError):
            await server._speak(st, "broken", None, lane="magnus")
        await server._speak(st, "off", None, lane="kepler")

    run(drive())
    assert st.lane_held["kepler"][0]["pcm"] == b"off0off1off2off3"


def test_an_edited_clip_lets_the_live_reply_go_first_between_its_pieces(st):
    class Req:
        app, headers, query, remote = {"state": st}, {}, {}, "127.0.0.1"

        async def json(self):
            return {"lane": "kepler", "clip": st.lane_held["kepler"][0]["header"]["id"], "text": "edit"}

    async def drive():
        await server._speak(st, "off", None, lane="kepler")
        st.block["edit0"] = threading.Event()
        edit = asyncio.create_task(server.handle_edit(Req()))
        await asyncio.sleep(0.05)
        live = asyncio.create_task(server._speak(st, "live", None, lane="magnus"))
        await asyncio.sleep(0.05)
        st.block["edit0"].set()
        assert (await edit).status == 200
        await live

    run(drive())
    assert st.rendered[4:] == ["edit0", "live0", "live1", "live2", "live3", "edit1", "edit2", "edit3"]
    assert st.lane_held["kepler"][0]["pcm"] == b"edit0edit1edit2edit3"


def test_a_page_leaving_mid_render_returns_the_clip_whole_not_its_first_pieces(st):
    async def drive():
        st.block["old1"] = threading.Event()
        old = asyncio.create_task(server._speak(st, "old", None, lane="magnus"))
        await until(lambda: ("bytes", b"old0") in st.sock.wire, "the old reply starts")
        await server._return_inflight(st, track="disconnect")
        late = server.time.time() + 3600
        assert await server._return_overdue(st, now=late) == [], "still rendering"
        st.block["old1"].set()
        await old
        st.channel_open = False                                     # nobody there: it stays on its hold
        assert len(await server._return_overdue(st, now=late)) == 1

    run(drive())
    assert st.lane_held["magnus"][0]["pcm"] == b"old0old1old2old3"


def test_his_words_are_transcribed_while_a_reply_is_still_rendering(st, monkeypatch):
    """The "working on your words" cue waited for the clip lock, which a streamed reply holds until its last sentence is
    rendered, so a turn he said just after a reply began became text late."""
    reached = []

    async def transcribe(*_a, **_k):
        reached.append("words")
        return ""

    monkeypatch.setattr(server, "_transcribe_turn", transcribe)
    monkeypatch.setattr(server.config, "transcribing_cue_enabled", lambda: True)

    async def drive():
        st.cues_enabled = True
        st.block["live2"] = threading.Event()
        live = asyncio.create_task(server._speak(st, "live", None, lane="magnus"))
        await until(lambda: "live1" in st.rendered and st._clip_lock.locked(), "the reply is on its way")
        turn = asyncio.create_task(server._emit_turn(
            st, (server.np.zeros(16000, dtype="float32"), 0.0, 1.0), asyncio.get_running_loop(), None,
            {"via": None, "socket": {}}))
        try:
            await asyncio.wait_for(until(lambda: reached, "his words reach the recognizer"), 2)
            assert "live2" not in st.rendered, "while the reply still renders"
        finally:
            st.block["live2"].set()
            await asyncio.gather(live, turn, return_exceptions=True)

    run(drive())


@pytest.mark.parametrize("name", ["transcribing", "heard", "thinking"])
def test_a_cue_for_a_moment_plays_then_or_not_at_all(st, name):
    async def drive():
        st.cues_enabled = True
        sent = []
        real = st.sock.send_json

        async def note(p):
            sent.append(p.get("cue"))
            await real(p)

        st.sock.send_json = note
        async with st._clip_lock:
            await asyncio.wait_for(server._push_cue(st, name, now=True), 1)
        assert name not in sent
        await server._push_cue(st, name, now=True)
        assert name in sent, "with no clip on its way it plays"

    run(drive())
