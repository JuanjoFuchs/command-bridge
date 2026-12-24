"""A clip goes to the phone app only once its player can be heard.

The app plays through a call route the server drives (spec 044): an `audio` directive puts it in call mode on the
output the policy picks, and the app's `native_state` report says what it holds. That pick needs the app's device
list, which arrives only in its first report; the app re-asserts the open channel in the same breath as its hello,
before any report. So on an orb-on flush the server used to send a directive naming no output and the held clip right
behind it, to a player that had no route yet. The app's track ran to its end and it receipted `played`, and he heard
nothing.

The rule: while a driven app's report does not yet show the call held on the output the policy wants, nothing starts;
the report that shows it releases what waited, in order. A player that never gets there is given up on after
`NATIVE_READY_BOUND_S`, so a broken report can delay his replies but never lose them.

Drives the real `_on_control` (hello, channel, native_state), `_speak`, `_flush_undelivered` and the receipt sweep's
bound check.
"""
import asyncio
import json

import pytest

from command_bridge import native, server

OPS = ["audio", "notify", "notify_cancel", "awake"]


class _Sock:
    def __init__(self):
        self.sent = []
        self.blobs = []

    async def send_json(self, obj):
        self.sent.append(obj)

    async def send_bytes(self, data):
        self.blobs.append(data)

    def clips(self):
        return [m["text"] for m in self.sent if m.get("type") == "audio_header" and not m.get("cue")]

    def directives(self, op):
        return [m for m in self.sent if m.get("type") == "native" and m.get("op") == op]


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.cues_enabled = False
    return st


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize",
                        lambda text, voice=None, speed=None, pause=None: (text.encode("utf-8") * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def _ctl(state, ws, msg):
    asyncio.run(server._on_control(state, json.dumps(msg), ws))  # type: ignore[arg-type]


def _say(state, text):
    asyncio.run(server._speak(state, text, None, lane="magnus"))


def _app_connects(state, ops=OPS):
    """The app's socket opens: hello, then the channel re-asserted, before any report (VoiceService.onOpen)."""
    ws = _Sock()
    state.clients.add(ws)
    _ctl(state, ws, {"type": "hello", "sample_rate": 16000, "streams": True,
                     "native": {"protocol": 1, "ops": list(ops), "app": "0.9.2"}})
    _ctl(state, ws, {"type": "channel", "value": True})
    return ws


def _report(state, ws, device, devices=(native.SPEAKER, native.EARPIECE), call=True):
    _ctl(state, ws, {"type": "native_state", "foreground": True, "devices": list(devices),
                     "mic": True, "call": call, "device": device})


def test_a_held_clip_waits_for_the_app_to_report_its_route(state):
    """A clip sent before the app names its route may not be heard.
    Mutation: drop the warming check from `_flush_lane_held` and this goes red."""
    state.channel_open = False
    _say(state, "good morning")
    assert len(state.undelivered) == 1, "the precondition: said with the orb off"
    ws = _app_connects(state)
    assert ws.clips() == [], "sent to an app that had reported no route yet"
    _report(state, ws, native.SPEAKER)
    assert ws.clips() == ["good morning"]


def test_a_route_on_the_wrong_output_is_not_ready(state):
    """Call mode alone is not enough: on the earpiece he would not hear it from the speakerphone either."""
    state.channel_open = False
    _say(state, "good morning")
    ws = _app_connects(state)
    _report(state, ws, native.EARPIECE)
    assert ws.clips() == []
    assert ws.directives("audio")[-1]["device"] == native.SPEAKER, "the server corrects the route"
    _report(state, ws, native.SPEAKER)
    assert ws.clips() == ["good morning"]


def test_a_live_say_while_the_player_warms_up_waits_and_keeps_its_order(state):
    """A clip said during the wait plays after the held one, never ahead of it."""
    state.channel_open = False
    _say(state, "first")
    ws = _app_connects(state)
    _say(state, "second")
    assert ws.clips() == []
    _report(state, ws, native.SPEAKER)
    assert ws.clips() == ["first"]
    clip_id = state.lane_inflight["magnus"][0]["header"]["id"]
    _ctl(state, ws, {"type": "played", "id": clip_id})
    assert ws.clips() == ["first", "second"]


def test_a_player_that_never_gets_ready_is_given_up_on_after_the_bound(state):
    """A report stuck on another output must not hold his replies forever: after the bound they go, stamped."""
    state.channel_open = False
    _say(state, "good morning")
    ws = _app_connects(state)
    _report(state, ws, native.EARPIECE)
    assert ws.clips() == []
    client = state.native_clients[ws]
    later = client.warm_since + server.config.NATIVE_READY_BOUND_S + 0.1
    asyncio.run(server._native_ready_bound(state, now=later))
    assert ws.clips() == ["good morning"]


def test_inside_the_bound_the_sweep_sends_nothing(state):
    state.channel_open = False
    _say(state, "good morning")
    ws = _app_connects(state)
    client = state.native_clients[ws]
    asyncio.run(server._native_ready_bound(state, now=client.warm_since + 0.1))
    assert ws.clips() == []


def test_a_browser_page_is_never_held_for_a_player(state):
    state.channel_open = False
    _say(state, "good morning")
    page = _Sock()
    state.clients.add(page)
    _ctl(state, page, {"type": "hello", "sample_rate": 16000, "streams": True})
    _ctl(state, page, {"type": "channel", "value": True})
    assert page.clips() == ["good morning"]


def test_an_app_the_server_does_not_route_is_never_held(state):
    """No `audio` op: the app routes itself, and the server has no report to wait for."""
    state.channel_open = False
    _say(state, "good morning")
    ws = _app_connects(state, ops=["notify", "awake"])
    assert ws.clips() == ["good morning"]


def test_the_ready_rule_is_one_pure_function():
    c = native.NativeClient(protocol=1, ops={"audio"})
    assert native.player_ready(True, c, None) is False, "no report yet"
    native.apply_report(c, {"devices": [native.SPEAKER, native.EARPIECE], "call": True, "device": native.EARPIECE})
    assert native.player_ready(True, c, None) is False, "the wrong output"
    native.apply_report(c, {"device": native.SPEAKER})
    assert native.player_ready(True, c, None) is True
    assert native.player_ready(True, c, native.EARPIECE) is False, "his pick is the earpiece"
    assert native.player_ready(False, c, None) is True, "with the orb off nothing plays, so nothing waits on it"
    assert native.player_ready(True, native.NativeClient(protocol=1, ops={"notify"}), None) is True


def test_every_report_is_stamped(state, tmp_path):
    """Each report reaches the timing log, so when the route was known can be read there."""
    ws = _app_connects(state)
    _report(state, ws, native.SPEAKER)
    log = (tmp_path / "sessions" / "t.timing.jsonl")
    if not log.exists():
        log = next(tmp_path.rglob("t.timing.jsonl"))
    stages = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    reports = [s for s in stages if s.get("stage") == "native_report"]
    assert reports and reports[-1]["call"] is True and reports[-1]["device"] == native.SPEAKER
    assert any(s.get("stage") == "native_player_ready" for s in stages)


# --- the order of the hello, the report and the first say ------------------------------------

def _stages(tmp_path, name):
    log = next(tmp_path.rglob("t.timing.jsonl"), None)
    if log is None:
        return []
    return [s for s in (json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()) if s.get("stage") == name]


def test_a_live_say_right_after_the_hello_waits_for_the_report(state):
    """The other order of the hello clip: hello, channel, then the say, then the report. Mutation: drop the warming
    check from `_speak`'s `deliverable` and this goes red (the live-say test above can't see it: its say queued
    with the held clip either way)."""
    ws = _app_connects(state)
    assert state.channel_open
    _say(state, "hello there")
    assert ws.clips() == [], "the live say went out before the app reported its route"
    _report(state, ws, native.SPEAKER)
    assert ws.clips() == ["hello there"]


def test_the_bound_fires_once(state, tmp_path):
    state.channel_open = False
    _say(state, "good morning")
    ws = _app_connects(state)
    _report(state, ws, native.EARPIECE)
    client = state.native_clients[ws]
    later = client.warm_since + server.config.NATIVE_READY_BOUND_S + 0.1
    for extra in (0, 1, 2):
        asyncio.run(server._native_ready_bound(state, now=later + extra))
    assert ws.clips() == ["good morning"]
    assert len(_stages(tmp_path, "native_ready_bound")) == 1


def test_a_repeat_hello_keeps_the_report(state):
    """Mutation: drop the carry-over of the report on a repeat hello and this goes red."""
    ws = _app_connects(state)
    _report(state, ws, native.SPEAKER)
    _ctl(state, ws, {"type": "hello", "sample_rate": 16000, "streams": True,
                     "native": {"protocol": 1, "ops": OPS, "app": "0.9.2"}})
    _say(state, "still here")
    assert ws.clips() == ["still here"], "a repeat hello made a reported player wait again"


def test_the_orb_back_on_long_after_connect_waits_for_the_new_route(state):
    """Connected and ready, orb off (the app drops its call), long after, orb on: the flush waits for the report.
    Mutation: drop the re-warm on the channel opening and this goes red."""
    ws = _app_connects(state)
    _report(state, ws, native.SPEAKER)
    _ctl(state, ws, {"type": "channel", "value": False})
    _report(state, ws, None, call=False)
    _say(state, "while you were away")
    assert ws.clips() == []
    state.native_clients[ws].warm_since -= 600      # the connect was ten minutes ago
    _ctl(state, ws, {"type": "channel", "value": True})
    assert ws.clips() == [], "the orb-on flush went out before the app took its call route again"
    _report(state, ws, native.SPEAKER)
    assert ws.clips() == ["while you were away"]


def test_the_bound_rearms_when_the_orb_reopens(state):
    """Given up on once, then the orb closes and reopens: the new wait holds again."""
    ws = _app_connects(state)
    _report(state, ws, native.EARPIECE)
    client = state.native_clients[ws]
    asyncio.run(server._native_ready_bound(state, now=client.warm_since + server.config.NATIVE_READY_BOUND_S + 0.1))
    assert client.bound_spent
    _ctl(state, ws, {"type": "channel", "value": False})
    _ctl(state, ws, {"type": "channel", "value": True})
    assert not client.bound_spent
    _say(state, "again")
    assert ws.clips() == [], "after a reopen the spent bound let a clip go to the wrong output"
