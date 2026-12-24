"""A clip he barged over always ends with a fate: heard (a receipt), or cut with nothing heard and its agent told.

Found by the clip-queue monitor (rule 1: every clip ends heard, taken back, or reported dropped): a streamed reply
that had just started when he barged in got no receipt and was never reported, seen twice live. Two holes made it:
the barge treated the clip it took as playing as heard and stopped tracking every clip in flight, so the receipt
sweep could never see it again; and the page sent no receipt for a stream cut before its first piece began. The
ruled fate of such a clip: retire it as cut with nothing heard and tell the agent, so it answers what he said since
and re-says only if it still matters.
In process with fake sockets (the server half) and node (the page half); no server, no browser.
"""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from command_bridge import config, server

SHELL = (Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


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
    stamps = []
    real = server.timing.stamp
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: (stamps.append((stage, kw)),
                                                                            real(session, stage, **kw))[-1])
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("atlas")
    st.channel_open = True
    st.cues_enabled = False
    st.stamps = stamps
    return st


@pytest.fixture
def sock(state):
    s = _Sock()
    state.clients.add(s)
    return s


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode("utf-8") * 800, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


@pytest.fixture
def his_voice(state, monkeypatch):
    monkeypatch.setattr(type(state.embedder), "available", property(lambda _s: True))
    monkeypatch.setattr(state.embedder, "embed", lambda _s: [0.1] * 192)
    monkeypatch.setattr(server.voiceprint, "match", lambda _e: ("me", 0.99))
    monkeypatch.setattr(server.config, "barge_in_enabled", lambda: True)
    monkeypatch.setattr(server.config, "barge_in_threshold", lambda: 0.15)


def _loud():
    return np.ones(int(16000 * 1.5), dtype=np.float32) * 0.2


def _speak_and_barge(state):
    """magnus speaks one reply on his live lane, and he barges in over it."""
    state.lanes.switch("magnus")
    asyncio.run(server._speak(state, "the reply he talked over", None, lane="magnus"))
    clip = state.lane_inflight["magnus"][0]["header"]["id"]
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    assert state.barges == 1, "the barge must actually have fired, or this proves nothing"
    return clip


def _tracked(state, clip):
    rec = state.barged_inflight.get(clip)
    return [rec["clip"]] if rec else []


def test_the_clip_he_barged_over_stays_tracked_until_its_receipt(state, sock, his_voice):
    clip = _speak_and_barge(state)
    kept = _tracked(state, clip)
    assert kept, "a barge must not stop tracking the clip it took as playing: its receipt (or its absence) is its fate"
    assert kept[0].get("barged") is True and state.barged_inflight[clip]["lane"] == "magnus"


def test_but_nothing_stays_on_the_air(state, sock, his_voice):
    """Tracked apart from `lane_inflight`: nothing may read the barged clip as still playing, or a hold released at
    his turn's end would wait behind it (the cloud run of the first version: test_live_hold_barge, test_lane_hold)."""
    clip = _speak_and_barge(state)
    assert not state.lane_inflight.get("magnus")
    assert state.playing_clip != clip


def test_its_deadline_runs_from_the_barge_and_moves_no_play_clock(state, sock, his_voice):
    clip = _speak_and_barge(state)
    c = _tracked(state, clip)[0]
    assert c["due"] <= __import__("time").time() + config.RECEIPT_MARGIN_S + 0.5
    before, due = state.air_until, c["due"]
    server._mark_due(state, c)                      # the stream ending after the barge
    assert (state.air_until, c["due"]) == (before, due)


def test_no_receipt_by_its_deadline_retires_it_as_cut_with_nothing_heard_and_tells_the_agent(state, sock, his_voice):
    clip = _speak_and_barge(state)
    due = _tracked(state, clip)[0]["due"]
    assert asyncio.run(server._return_overdue(state, now=due + 1)) == []
    assert not _tracked(state, clip)
    assert not state.lane_held.get("magnus"), "fate B: not replayed"
    played = [kw for stage, kw in state.stamps if stage == "played" and kw.get("clip") == clip]
    assert played and played[-1]["cut"] == "barge_in" and played[-1]["heard_s"] == 0.0
    assert played[-1].get("no_receipt") is True
    told = [p for p in state.lane_played.get("magnus", []) if p["clip"] == clip]
    assert told and told[0]["cut"] == "barge_in" and told[0]["heard_s"] == 0.0, "its agent is told"
    assert state.lane_states.get("magnus") != "speaking" and state.speaking_lane != "magnus"


def test_a_cut_receipt_retires_it_like_any_receipt(state, sock, his_voice):
    clip = _speak_and_barge(state)
    due = _tracked(state, clip)[0]["due"]
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip, "cut": "barge_in",
                                                      "heard_s": 0.6, "duration_s": 3.0}), sock))
    assert not _tracked(state, clip)
    assert asyncio.run(server._return_overdue(state, now=due + 60)) == []
    played = [kw for stage, kw in state.stamps if stage == "played" and kw.get("clip") == clip]
    assert len(played) == 1 and played[0]["heard_s"] == 0.6


def test_the_fate_is_one_switch(state, sock, his_voice, monkeypatch):
    """The ruling is `cut`; `return` puts it back on its hold unheard instead, like any clip with no receipt."""
    assert config.BARGE_UNHEARD_FATE == "cut"
    monkeypatch.setattr(config, "BARGE_UNHEARD_FATE", "return")
    clip = _speak_and_barge(state)
    due = _tracked(state, clip)[0]["due"]
    assert asyncio.run(server._return_overdue(state, now=due + 1)) == [clip]
    assert [c["header"]["id"] for c in state.lane_held.get("magnus", [])] == [clip]


def _speak_and_disconnect(state):
    """magnus speaks one reply on his live lane, and the page goes away mid-clip (handle_ws's close)."""
    state.lanes.switch("magnus")
    asyncio.run(server._speak(state, "a reply", None, lane="magnus"))
    clip = state.lane_inflight["magnus"][0]["header"]["id"]
    asyncio.run(server._return_inflight_on_disconnect(state))
    return clip


def test_a_disconnect_tracks_the_clip_on_the_speaker_too(state, sock):
    """A page that went away mid-clip sends no receipt, and that clip was dropped as heard, unreported
    (gap A's repro drives this path)."""
    clip = _speak_and_disconnect(state)
    assert _tracked(state, clip) and state.barged_inflight[clip]["why"] == "disconnect"
    assert not state.lane_inflight.get("magnus")


def test_with_no_receipt_after_a_disconnect_it_goes_back_on_its_hold_unheard_whatever_the_barge_fate(state, sock):
    assert config.BARGE_UNHEARD_FATE == "cut"
    clip = _speak_and_disconnect(state)
    due = _tracked(state, clip)[0]["due"]
    assert asyncio.run(server._return_overdue(state, now=due + 1)) == [clip]
    assert [c["header"]["id"] for c in state.lane_held.get("magnus", [])] == [clip]
    unheard = [kw for stage, kw in state.stamps if stage == "clip_unheard" and kw.get("id") == clip]
    assert unheard and unheard[0]["after"] == "disconnect"
    assert not [kw for stage, kw in state.stamps if stage == "played" and kw.get("clip") == clip]


def test_a_receipt_from_another_device_after_a_disconnect_retires_it(state, sock):
    clip = _speak_and_disconnect(state)
    due = _tracked(state, clip)[0]["due"]
    server._clip_played(state, clip)
    assert asyncio.run(server._return_overdue(state, now=due + 1)) == []
    assert not state.lane_held.get("magnus")


def test_a_return_with_no_reason_still_tracks_nothing(state, sock):
    """A session switch (keep_playing False) and any caller without `track` keep spec 025's behaviour."""
    state.lanes.switch("magnus")
    asyncio.run(server._speak(state, "a reply", None, lane="magnus"))
    clip = state.lane_inflight["magnus"][0]["header"]["id"]
    asyncio.run(server._return_inflight(state))
    assert not _tracked(state, clip) and not state.lane_held.get("magnus")


# ---- the page half: a stream cut before its first piece still sends its receipt -----------------------------------

def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _run_stream(script):
    """shell.html's own playStream and finishClip, with the audio stubbed: returns the receipts sent."""
    js = ("let playing = true, ctx = {}, halfClipId = null; const sent = []; const diag = { played: [] };\n"
          "const ws = { readyState: 1, send: (s) => sent.push(JSON.parse(s)) }; const WebSocket = { OPEN: 1 };\n"
          "function applyOrb() {} function ui() {} function rememberHeard() {}\n"
          "async function playClip() { return { cut: null }; }\n" +
          _block(SHELL, "async function playStream(") + "\n" + _block(SHELL, "function finishClip(") + "\n" +
          script + "\n")
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@needs_node
def test_a_stream_cut_before_its_first_piece_sends_a_cut_receipt_with_nothing_heard():
    sent = _run_stream("const s = { parts: [], done: false, cut: 'barge_in', wake: null };\n"
                       "playStream({ id: 'c1' }, s).then(() => console.log(JSON.stringify(sent)));")
    assert sent == [{"type": "played", "id": "c1", "cut": "barge_in", "heard_s": 0, "duration_s": 0}]


@needs_node
def test_a_stream_stopped_before_its_first_piece_for_any_other_reason_sends_nothing():
    """The orb off or a session switch put the clip back on its hold; a receipt would retire that copy."""
    for why in ("channel_off", "session_switch"):
        sent = _run_stream(f"const s = {{ parts: [], done: false, cut: '{why}', wake: null }};\n"
                           "playStream({ id: 'c1' }, s).then(() => console.log(JSON.stringify(sent)));")
        assert sent == [], why


@needs_node
def test_a_stream_that_played_through_sends_one_plain_receipt():
    sent = _run_stream("playClip = async (h, b, part) => { part.acc.heard += 1; part.acc.dur += 1;"
                       " if (part.last) finishClip(h, null, part.acc.heard, part.acc.dur); return { cut: null }; };\n"
                       "const s = { parts: [1, 2], done: true, cut: null, wake: null };\n"
                       "playStream({ id: 'c2' }, s).then(() => console.log(JSON.stringify(sent)));")
    assert sent == [{"type": "played", "id": "c2"}]
