"""heard_via: where he is speaking from, on every turn, say and status.

JJ, 2026-11-15 11:32:15: "I would actually expect Command Bridge to give you all this telemetry. You should know. How
am I speaking to you?" · 11:32:27: "like through the phone or the computer or, you know, my headset or the speaker
phone or whatever. Over the internet or the Wi-Fi, you should have all that telemetry."

vela, 11:35: where no real signal exists the field is unknown or null, never a guess, and every route read from a
label keeps `source`. Drives the real `_on_control` / `_on_audio` / `_emit`; only the recognizer is stood in for.
"""
import asyncio
import json

import numpy as np
import pytest

from command_bridge import cli, heard_via, native, server, store


class _Sock:
    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-voiceprint-model.onnx")   # never load the real one
    return st


def _via(state, ws) -> dict:
    via = server._via_of(state, ws)
    assert via is not None
    return via


def _ctl(state, ws, msg):
    asyncio.run(server._on_control(state, json.dumps(msg), ws))  # type: ignore[arg-type]


def _page(state, *, net=("lan", None), key=None, **hello):
    ws = _Sock()
    state.clients.add(ws)
    state.client_net[ws] = {"path": net[0], "front": net[1]}
    if key:
        state.client_key[ws] = key
    _ctl(state, ws, {"type": "hello", "sample_rate": 16000, "streams": True, **hello})
    return ws


def _app(state, *, device=native.BLUETOOTH_SCO, call=True, key: str | None = "k1", net=("lan", None)):
    ws = _Sock()
    state.clients.add(ws)
    state.client_net[ws] = {"path": net[0], "front": net[1]}
    if key:
        state.client_key[ws] = key
    _ctl(state, ws, {"type": "hello", "sample_rate": 16000,
                     "native": {"protocol": 1, "ops": ["audio"], "app": "0.9.2"}})
    _ctl(state, ws, {"type": "native_state", "devices": [native.SPEAKER, native.BLUETOOTH_SCO],
                     "mic": call, "call": call, "device": device})
    return ws


# --- the classifier: real signals only ---------------------------------------------------------------

@pytest.mark.parametrize("device,route", [
    (native.BLUETOOTH_SCO, "bluetooth"), (native.BLE_HEADSET, "bluetooth"), (native.WIRED_HEADSET, "wired"),
    (native.WIRED_HEADPHONES, "wired"), (native.USB_HEADSET, "usb"), (native.SPEAKER, "speakerphone"),
    (native.EARPIECE, "earpiece"), (None, "unknown"), (999, "unknown"), (True, "unknown"),
])
def test_the_apps_device_type_names_the_route(device, route):
    assert heard_via.route_from_type(device) == route


@pytest.mark.parametrize("label,route", [
    ("Bluetooth headset", "bluetooth"),
    ("Headset (Jabra Evolve2 65) Hands-Free", "bluetooth"),
    ("Solocast (USB Audio)", "usb"),
    ("Speakerphone", "speakerphone"),
    ("Microphone Array (Realtek(R) Audio)", "builtin"),
    ("Headset earpiece", "unknown"),          # names two things at once: not guessed
    ("Default", "unknown"),
    ("", "unknown"),
    (None, "unknown"),
    ("Headset Microphone (Jabra Link 380)", "headset"),
    ("Wired earbuds", "wired"),               # mizar 2026-11-15: 'buds' must not win over 'wired'
    ("Galaxy Buds2 Pro", "bluetooth"),
])
def test_a_browser_label_gives_a_route_only_from_the_words_it_contains(label, route):
    assert heard_via.route_from_label(label) == route


def test_the_network_path_comes_from_where_the_server_accepted_it():
    assert heard_via.network(True, False, "192.168.1.10:8766") == {"path": "lan", "front": None}
    assert heard_via.network(False, True, "127.0.0.1:8765") == {"path": "this_machine", "front": None}
    assert heard_via.network(False, False, "box.tail1234.ts.net") == {"path": "front", "front": "tailscale"}
    assert heard_via.network(False, False, "abc.ngrok-free.app") == {"path": "front", "front": "ngrok"}
    assert heard_via.network(False, False, "cb.example.com") == {"path": "front", "front": "other"}


def test_a_page_that_does_not_say_phone_or_laptop_is_a_browser_not_a_guess():
    via = heard_via.build(net={"path": "front", "front": "tailscale"}, mic={"device": "Default"})
    assert via["client"] == "browser"
    assert via["mic"] == {"route": "unknown", "label": "Default", "source": "label"}
    assert via["network"]["transport"] is None
    assert via["canvas"] == {"can_show": None, "visible": None}


def test_a_page_served_straight_from_this_machine_runs_on_it():
    via = heard_via.build(net={"path": "this_machine", "front": None}, mic={"device": "Solocast (USB)"})
    assert via["client"] == "laptop_browser"


def test_a_transport_the_client_made_up_is_dropped():
    via = heard_via.build(net={"path": "lan", "front": None}, page={"mobile": True, "connection": "wimax"})
    assert via["client"] == "phone_browser" and via["network"]["transport"] is None


# --- through the server: a page ------------------------------------------------------------------------

def test_a_phone_page_reports_its_mic_output_network_and_canvas(state):
    ws = _page(state, net=("front", "tailscale"), mobile=True, connection="cellular", visible=True,
               mic={"device": "Bluetooth headset"})
    via = _via(state, ws)
    assert via == {"client": "phone_browser",
                   "mic": {"route": "bluetooth", "label": "Bluetooth headset", "source": "label"},
                   "output": {"route": "unknown", "label": None, "source": "label"},
                   "network": {"path": "front", "front": "tailscale", "transport": "cellular"},
                   "canvas": {"can_show": True, "visible": True}}


def test_a_new_output_keeps_the_mic_and_a_wrong_type_is_dropped(state):
    ws = _page(state, mobile=False, mic={"device": "Solocast (USB)"})
    _ctl(state, ws, {"type": "client_info", "mic": {"output": "Speakers (Realtek)"}, "visible": "yes",
                     "mobile": "true"})
    via = _via(state, ws)
    assert via["mic"]["label"] == "Solocast (USB)", "an output change must not forget the mic"
    assert via["output"]["label"] == "Speakers (Realtek)"
    assert via["client"] == "laptop_browser", "a string 'true' is not a boolean signal"
    assert via["canvas"]["visible"] is None


def test_a_devicechange_resend_replaces_the_cached_answer(state):
    ws = _page(state, mobile=True, mic={"device": "Speakerphone"})
    assert _via(state, ws)["mic"]["route"] == "speakerphone"
    _ctl(state, ws, {"type": "client_info", "reason": "devicechange", "mic": {"device": "Bluetooth headset"}})
    assert _via(state, ws)["mic"]["route"] == "bluetooth"


def test_the_apps_webview_and_a_spectator_are_not_counted_as_browsers(state):
    view = _page(state, role="app_view", mobile=True, visible=True)
    spy = _page(state, role="spectate", mobile=False)
    assert _via(state, view)["client"] == "android_app_view"
    assert _via(state, spy)["client"] == "spectator"


# --- through the server: the app ---------------------------------------------------------------------

def test_the_app_names_its_version_route_and_its_own_screen(state):
    app = _app(state, key="k1")
    view = _page(state, key="k1", role="app_view", mobile=True, visible=False)
    via = _via(state, app)
    assert via["client"] == "android_app" and via["app_version"] == "0.9.2"
    assert via["mic"] == {"route": "bluetooth", "label": "Bluetooth", "source": "app"}
    assert via["output"] == via["mic"], "in call mode one communication device carries both"
    assert via["canvas"] == {"can_show": True, "visible": False}
    _ctl(state, view, {"type": "client_info", "visible": True})
    assert _via(state, app)["canvas"]["visible"] is True, "its screen's change reaches the app's answer"


def test_the_app_with_no_screen_open_cannot_show_the_canvas(state):
    app = _app(state, key="k1")
    _page(state, key="other-device", role=None, mobile=True)
    assert _via(state, app)["canvas"] == {"can_show": False, "visible": False}


def test_an_app_with_no_paired_key_does_not_guess_about_its_screen(state):
    app = _app(state, key=None)
    assert _via(state, app)["canvas"] == {"can_show": None, "visible": None}


def test_the_app_off_a_call_has_no_route_and_its_transport_rides_when_sent(state):
    app = _app(state, call=False)
    assert _via(state, app)["mic"]["route"] == "unknown"
    _ctl(state, app, {"type": "native_state", "call": True, "mic": True, "device": native.SPEAKER,
                      "network": "wifi"})
    via = _via(state, app)
    assert via["mic"]["route"] == "speakerphone"
    assert via["network"]["transport"] == "wifi"


# --- every turn carries it ---------------------------------------------------------------------------

class _Buffer:
    """The segmenter, stood in for: speech starts when the test says, and nothing ever completes."""
    def __init__(self):
        self.speech_active = False
        self.utterance_open = False
        self.utterance_id = 0
        self.last_end_reason = "test"
        self.next_active = False

    def feed(self, _samples):
        # The real segmenter moves to speaking INSIDE feed, after `_on_audio` read the state before it, and its
        # utterance is open from his first syllable (one-mic-floor holds the floor while it is).
        self.speech_active = self.next_active
        self.utterance_open = self.utterance_open or self.next_active
        return None


class _VoiceCheck:
    def never_voiced(self, _b): return False
    def update(self, _b): return None
    def verdict(self, _b): return True
    def voice_stopped(self, _b): return None


def _frame(state, ws, *, speaking):
    """A 20 ms frame from `ws`: his voice when `speaking` (one-mic-floor decides who holds the floor from each
    socket's own audio level), else silence."""
    state.buffer.next_active = speaking
    pcm = (np.full(320, 8000) if speaking else np.zeros(320)).astype(np.int16)
    asyncio.run(server._on_audio(state, pcm.tobytes(), asyncio.new_event_loop(), ws))


@pytest.fixture
def capturing(state, monkeypatch):
    state.channel_open = True
    state.buffer = _Buffer()
    state.voice_check = _VoiceCheck()
    monkeypatch.setattr(server, "_maybe_commit", lambda *_a: None)
    monkeypatch.setattr(server, "_maybe_partial", lambda *_a: None)
    state.recognizer.transcribe = lambda _s: "hey claude are you there"   # no ASR model, ever
    return state


def _emit_turn(state):
    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), 0.0, 1.5), asyncio.get_running_loop())
    asyncio.run(go())
    return store.read_turns("t")[-1]


def test_the_turn_is_stamped_with_the_socket_that_carried_the_audio(capturing):
    state = capturing
    ws = _page(state, net=("front", "tailscale"), mobile=True, mic={"device": "Bluetooth headset"})
    _frame(state, ws, speaking=True)
    turn = _emit_turn(state)
    assert turn["heard_via"]["client"] == "phone_browser"
    assert turn["heard_via"]["network"] == {"path": "front", "front": "tailscale", "transport": None}
    assert "hey claude" not in json.dumps(turn["heard_via"]), "no words in it"
    assert state.utterance_via is None, "taken by its turn, so the next one starts clean"


def test_with_two_sockets_capturing_the_one_that_opened_the_utterance_wins(capturing):
    """mizar, 2026-11-15, on 3d95a4b: the last frame's socket is whichever sent last, not the one he spoke into."""
    state = capturing
    app = _app(state)
    laptop = _page(state, net=("this_machine", None), mobile=False, mic={"device": "Solocast (USB)"})
    _frame(state, laptop, speaking=False)          # the laptop tab is sending silence
    _frame(state, app, speaking=True)              # his voice opens the utterance on the app
    _frame(state, laptop, speaking=True)           # the laptop's frames keep arriving mid-utterance
    _frame(state, laptop, speaking=True)
    assert _emit_turn(state)["heard_via"]["client"] == "android_app"


def test_an_incomplete_verdict_reopening_the_edge_keeps_the_first_socket(capturing):
    """mizar, on f190be8: smart-turn 'incomplete' pulls the trailing silence back, so the silence-to-speech edge fires
    again INSIDE the same utterance (same utterance_id), here from the laptop's frame."""
    state = capturing
    app = _app(state)
    laptop = _page(state, net=("this_machine", None), mobile=False)
    _frame(state, app, speaking=True)               # he opens it on the app
    _frame(state, laptop, speaking=False)           # a pause; smart-turn says incomplete, the buffer is kept
    _frame(state, laptop, speaking=True)            # the edge again, same utterance, from the laptop
    assert _emit_turn(state)["heard_via"]["client"] == "android_app"


def test_a_new_utterance_on_another_socket_is_stamped_with_that_one(capturing):
    state = capturing
    app = _app(state)
    laptop = _page(state, net=("this_machine", None), mobile=False)
    _frame(state, app, speaking=True)
    assert _emit_turn(state)["heard_via"]["client"] == "android_app"
    state.buffer.utterance_id += 1                  # the buffer starts the next utterance
    _frame(state, laptop, speaking=False)
    _frame(state, laptop, speaking=True)
    assert _emit_turn(state)["heard_via"]["client"] == "laptop_browser"


def test_a_noise_burst_the_buffer_discarded_does_not_stamp_the_next_turn(capturing):
    """An edge with no turn (the buffer drops it as noise and starts over: a new utterance_id) must not leave its
    socket on the next real utterance."""
    state = capturing
    app = _app(state)
    laptop = _page(state, net=("this_machine", None), mobile=False)
    _frame(state, laptop, speaking=True)            # a cough at the laptop opens an utterance...
    _frame(state, laptop, speaking=False)
    state.buffer.utterance_id += 1                  # ...that the buffer discards, starting over
    _frame(state, app, speaking=True)               # his real utterance, on the app
    assert _emit_turn(state)["heard_via"]["client"] == "android_app"


def test_append_turn_writes_heard_via_only_when_known(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    plain = store.append_turn("t", "a", 0, 1, True)
    stamped = store.append_turn("t", "b", 1, 2, True, heard_via={"client": "android_app"})
    assert "heard_via" not in plain
    assert stamped["heard_via"] == {"client": "android_app"}
    assert store.read_turns("t")[-1]["heard_via"] == {"client": "android_app"}


APP_BT = {"client": "android_app", "app_version": "0.9.3",
          "mic": {"route": "bluetooth", "label": "Bluetooth", "source": "app"},
          "output": {"route": "bluetooth", "label": "Bluetooth", "source": "app"},
          "network": {"path": "lan", "front": None, "transport": "wifi"},
          "canvas": {"can_show": True, "visible": True}}


def test_the_watch_carries_one_line_and_the_log_keeps_the_dict():
    """vela 11:53: ~350 chars a socket on every turn is too much; one line, the dict in the log."""
    slim = cli._slim_turn({"id": 3, "text": "x", "wall": "2026-11-15T11:40:00-05:00", "heard_via": APP_BT})
    assert slim["heard_via"] == "android_app 0.9.3, bluetooth, lan wifi, canvas yes"


def test_the_line_says_what_it_does_not_know_and_where_a_route_came_from():
    page = {"client": "phone_browser", "mic": {"route": "bluetooth", "label": "Bluetooth headset", "source": "label"},
            "output": {"route": "speakerphone", "label": "Speaker", "source": "label"},
            "network": {"path": "front", "front": "tailscale", "transport": None},
            "canvas": {"can_show": True, "visible": False}}
    assert heard_via.compact(page) == ("phone_browser, bluetooth (label), out speakerphone, front tailscale, "
                                       "canvas hidden")
    bare = {"client": "browser", "mic": {"route": "unknown", "label": None, "source": "label"},
            "network": {"path": "unknown"}, "canvas": {"can_show": None, "visible": None}}
    assert heard_via.compact(bare) == "browser, unknown, unknown, canvas unknown"
    assert heard_via.compact(None) is None


# --- say and played ----------------------------------------------------------------------------------

def test_a_delivered_say_names_where_it_was_sent_never_where_it_played(state):
    """mizar, 2026-11-15: a clip goes to every socket, but the app's WebView drops clip audio (spec 032)."""
    page = _page(state, mobile=True, mic={"device": "Speakerphone"})
    app = _app(state)
    sent = server._sent_to(state, {"spoke": True})
    assert sent == [heard_via.compact(_via(state, page)), heard_via.compact(_via(state, app))] or \
        sent == [heard_via.compact(_via(state, app)), heard_via.compact(_via(state, page))]
    assert server._sent_to(state, {"spoke": True, "delivered": False, "reason": "channel_closed"}) is None
    assert server._sent_to(state, {"spoke": False}) is None


def test_the_played_receipt_names_the_device_that_played_it(state):
    page = _page(state, net=("front", "tailscale"), mobile=True, mic={"device": "Speakerphone"})
    _app(state)
    state.clip_owner["c1"] = "magnus"
    _ctl(state, page, {"type": "played", "id": "c1"})
    [entry] = state.lane_played["magnus"]
    assert entry["played_on"] == heard_via.compact(_via(state, page))
    assert cli._slim_played(entry)["played_on"] == entry["played_on"], "the watch keeps it"


def test_status_carries_one_per_socket_and_keeps_the_client_count(state):
    _page(state, mobile=True)
    _app(state)
    snap = state.snapshot()
    assert snap["clients"] == 2, "the count other code reads is untouched"
    assert sorted(v["client"] for v in snap["heard_via"]) == ["android_app", "phone_browser"]
    assert "heard_via" in cli.STATUS_SUMMARY_KEYS
