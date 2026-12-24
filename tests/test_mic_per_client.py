"""`capturing` is true only while some connected client has its own microphone on, and never false while audio arrives.

One flag for every client was set by whoever spoke last and cleared when the last one left: the app let its microphone go,
an idle page stayed connected, and status said it was on. The real `_on_control`, `_on_audio` and `_drop_client`, with
made-up sockets and a clock the test moves.
"""
import asyncio
import json
import pathlib
import shutil
import subprocess
import wave

import numpy as np
import pytest

from command_bridge import cli, config, mics, native, server


class Sock:
    closed = False
    close_code = 1000

    async def send_json(self, *_a, **_k):
        pass

    send_bytes = send_str = close = send_json


@pytest.fixture
def clock(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: t[0])
    return t


@pytest.fixture
def room(tmp_path, monkeypatch, clock):
    """(state, the app, a page), both connected, the orb on."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState(session="mic", token=None, gate_enabled=False)
    st.channel_open = True
    app, page = Sock(), Sock()
    st.clients.update({app, page})
    st.native_clients[app] = native.NativeClient(protocol=1, ops={"audio"}, app="0.0.1")
    return st, app, page


def tell(st, ws, **msg):
    asyncio.run(server._on_control(st, json.dumps(msg), ws))


def audio(st, ws, clock, seconds, every=0.5):
    async def go():
        for _ in range(int(seconds / every)):
            clock[0] += every
            await server._on_audio(st, np.zeros(160, dtype=np.int16).tobytes(), asyncio.get_running_loop(), ws)
    asyncio.run(go())


def test_the_app_lets_go_while_a_page_stays_connected(room):
    st, app, page = room
    tell(st, app, type="capturing", value=True)
    tell(st, app, type="native_state", mic=True, call=True)
    assert st.capturing and st.snapshot()["mic_held_by"] == ["android_app"]
    tell(st, app, type="native_state", mic=False, call=False)
    assert st.capturing is False and st.snapshot()["mic_held_by"] == []


def test_a_page_goes_off_while_the_app_is_on(room):
    st, app, page = room
    tell(st, app, type="native_state", mic=True)
    tell(st, page, type="capturing", value=True)
    assert len(st.snapshot()["mic_held_by"]) == 2
    tell(st, page, type="capturing", value=False)
    assert st.capturing and st.snapshot()["mic_held_by"] == ["android_app"]


def test_a_report_that_says_nothing_of_the_microphone_changes_nothing(room):
    st, app, _ = room
    tell(st, app, type="native_state", mic=True)
    tell(st, app, type="native_state", foreground=True)
    assert st.capturing


@pytest.mark.parametrize("leave", ["drop", "replace"])
def test_a_client_that_goes_mid_capture_takes_its_answer_with_it(room, leave):
    st, app, page = room
    tell(st, page, type="capturing", value=True)
    st.user_speaking = st.barge_open = leave == "drop"
    asyncio.run(server._drop_client(st, page) if leave == "drop" else server._replace_socket(st, page, "i"))
    assert st.clients == {app} and st.capturing is False
    assert not st.user_speaking and not st.barge_open, "with no microphone on, nobody is speaking"


def test_the_page_letting_go_leaves_the_apps_sentence_open(room, monkeypatch):
    """Only the client whose sentence is open closes it; the last microphone going off always does."""
    st, app, page = room
    flushed = []

    async def flush(*_a):
        flushed.append(1)
    monkeypatch.setattr(server, "_flush", flush)
    for ws in (app, page):
        tell(st, ws, type="capturing", value=True)
    st.floor_ws, st.user_speaking = app, True
    tell(st, page, type="capturing", value=False)
    assert not flushed and st.user_speaking
    tell(st, app, type="native_state", mic=False)
    assert flushed == [1] and not st.user_speaking


def test_a_sentence_closes_when_its_client_lets_go_though_another_is_on(room, monkeypatch):
    st, app, page = room
    flushed = []

    async def flush(*_a):
        flushed.append(1)
    monkeypatch.setattr(server, "_flush", flush)
    for ws in (app, page):
        tell(st, ws, type="capturing", value=True)
    st.floor_ws = app
    tell(st, app, type="native_state", mic=False)
    assert flushed == [1] and st.capturing


@pytest.mark.parametrize("his, speaking", [(True, False), (False, True)])
def test_the_client_he_is_speaking_into_drops_while_another_microphone_is_on(room, his, speaking):
    st, app, page = room
    for ws in (app, page):
        tell(st, ws, type="capturing", value=True)
    st.floor_ws, st.user_speaking, st.barge_open = (app if his else page), True, True
    asyncio.run(server._drop_client(st, app))
    assert st.capturing and (st.user_speaking, st.barge_open) == (speaking, speaking)


def test_the_recording_goes_on_while_a_microphone_is_on(room, clock, tmp_path):
    """Opened again it starts from nothing, so a client that leaves must not close it under another."""
    st, app, page = room
    tell(st, page, type="capturing", value=True)
    audio(st, page, clock, 2.0)

    async def gone(ws):
        await server._client_gone(st, ws, asyncio.get_running_loop())
    asyncio.run(gone(app))
    audio(st, page, clock, 1.0)
    asyncio.run(gone(page))
    assert st._wav is None, "nobody is left to record"
    with wave.open(str(next(tmp_path.rglob("mic.wav"))), "rb") as w:
        assert w.getnframes() == 6 * 160


def test_each_session_records_what_was_said_in_it(room, clock, tmp_path):
    """There and back: nothing goes into the other one's file, and coming back goes on where it was."""
    st, app, page = room
    tell(st, page, type="capturing", value=True)
    for name, seconds in (("mic", 2.0), ("demo", 1.5), ("mic", 1.0)):
        asyncio.run(server.switch_session(st, name))
        audio(st, page, clock, seconds)

    async def gone():
        await server._client_gone(server._active(st), page, asyncio.get_running_loop())
    asyncio.run(gone())
    assert [s._wav for s in st.hub.sessions.values()] == [None, None], "nobody records: both are closed"
    frames = {}
    for name in ("mic", "demo"):
        with wave.open(str(next(tmp_path.rglob(f"{name}.wav"))), "rb") as w:
            frames[name] = w.getnframes() / 160
    assert frames == {"mic": 6, "demo": 3}


def test_a_report_with_the_microphone_off_then_on_then_audio_is_no_error(room, clock):
    """The app reports after every step that opens its microphone, so an off just before it is up is put right."""
    st, app, _ = room
    tell(st, app, type="capturing", value=True)
    tell(st, app, type="native_state", mic=False)
    audio(st, app, clock, 0.5)
    tell(st, app, type="native_state", mic=True)
    audio(st, app, clock, 5.0)
    assert st.capturing and not st.errors


@pytest.mark.parametrize("orb, muted", [(True, False), (True, True), (False, False)])
def test_audio_from_a_client_that_says_nothing_is_a_microphone_and_is_reported(room, clock, monkeypatch, orb, muted):
    st, app, page = room
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda _s, stage, **k: stamps.append((stage, k)))
    st.channel_open = orb
    st.hub.muted = muted
    audio(st, page, clock, 1.0)
    assert st.capturing and "mic_unclaimed" not in st.errors, "it counts at once; reported only when it lasts"
    audio(st, page, clock, 4.0)
    assert st.capturing and len(st.snapshot()["mic_held_by"]) == 1
    assert "audio arrived from" in st.errors["mic_unclaimed"]
    told = [k for stage, k in stamps if stage == "mic_unclaimed"]
    assert len(told) == 1 and told[0]["channel_open"] is orb and told[0]["muted"] is muted, "once a stretch"
    clock[0] += mics.UNCLAIMED_S + 0.1
    assert st.capturing is False, "the audio stopped"


def test_the_last_frames_after_letting_go_are_no_microphone_but_more_are(room, clock):
    st, app, page = room
    tell(st, page, type="capturing", value=True)
    tell(st, page, type="capturing", value=False)
    audio(st, page, clock, 1.5)
    assert st.capturing is False and not st.errors
    audio(st, page, clock, 4.0)
    assert st.capturing and "mic_unclaimed" in st.errors


def test_the_report_goes_when_the_client_says_it_or_leaves(room, clock):
    st, app, page = room
    audio(st, page, clock, 5.0)
    assert "mic_unclaimed" in st.errors
    tell(st, page, type="capturing", value=True)
    assert "mic_unclaimed" not in st.errors and st.capturing
    audio(st, app, clock, 5.0)
    assert "mic_unclaimed" in st.errors
    asyncio.run(server._drop_client(st, app))
    assert "mic_unclaimed" not in st.errors


def test_the_age_of_the_last_audio_counts_dropped_frames_too(room, clock):
    st, app, page = room
    assert st.snapshot()["seconds_since_audio"] is None
    st.channel_open = False
    audio(st, page, clock, 0.5)
    clock[0] += 7
    assert st.snapshot()["seconds_since_audio"] == 7.0


def test_the_plain_status_says_who_and_how_long_ago():
    assert {"capturing", "mic_held_by", "seconds_since_audio"} <= set(cli.STATUS_SUMMARY_KEYS)
    returns = cli.DESCRIBE["commands"]["status"]["returns"]
    assert "mic_held_by" in returns and "seconds_since_audio" in returns


def test_audio_on_a_closed_conversation_is_dropped_and_counted(room, clock):
    st, app, page = room
    assert st.snapshot()["frames_refused_closed"] is None
    st.channel_open = False
    for st.hub.muted in (False, True):
        audio(st, page, clock, 1.0)
    assert st.snapshot()["frames_refused_closed"] == 4 and st.frames_received == 0 and st.mute_buffer is None


SHELL = (pathlib.Path(server.__file__).parent / "web" / "shell.html").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
@pytest.mark.parametrize("muted, is_open, sent", [(False, True, 1), (True, True, 1), (False, False, 0), (True, False, 0)])
def test_nothing_leaves_the_page_while_the_conversation_is_closed(muted, is_open, sent):
    """The page's own onChunk. Muted with the conversation open still sends: the voice unmute listens for it."""
    start = SHELL.index("    const onChunk = (ch) => {")
    body = SHELL[start:SHELL.index("\n    };\n", start) + len("\n    };\n")]
    prog = f"""
const WebSocket = {{ OPEN: 1 }}, diag = {{ framesSent: 0, peakRms: 0 }}, speech = {{}};
let out = 0, levelTarget = 1, audioUpAt = 0, speakingSignal = false, cueGateUntil = 0;
const ws = {{ readyState: 1, send() {{ out++; }} }}, muted = {json.dumps(muted)}, channelOpen = {json.dumps(is_open)};
const CUE_GATE_ENABLED = false, echoGuard = false;
const rmsOf = () => 0.1, chunkIsSpeech = () => false, reportSpeaking = () => {{}}, floatToPCM16 = (c) => c;
{body}
onChunk(new Float32Array(8));
console.log(JSON.stringify([out, diag.framesSent, levelTarget > 0]));
"""
    got = json.loads(subprocess.run(["node", "-e", prog], capture_output=True, text=True, check=True, timeout=30).stdout)
    assert got == [sent, sent, is_open and not muted]
