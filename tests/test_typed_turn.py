"""A line he TYPES on his page lands as his turn on the lane he is on.

The ask: a way to type a message when he cannot speak. It rides the page's existing socket as one control message
(`{"type": "typed", "text": ...}`), so its auth is the websocket handshake's and there is no new HTTP door. From the
log on it is a turn like a spoken one (addressed, on a lane, unread until a watch returns it), marked `typed` in
`reason`, `source` and `heard_via`, so an agent can tell it from speech. It never passes the recognizer, the wake gate,
the echo guard or the voiceprint.

Two product rules are one named constant each in `config`, and both values are driven here:
`TYPED_MOVES_LANE` (does a typed "hey <lane>" move him) and `TYPED_WHILE_MUTED_OR_OFF` (is a typed line taken while he
is muted or the orb is off).

Drives the real `_on_control`; no server, no browser, no model.
"""
import asyncio
import json

import pytest

from command_bridge import cli, config, heard_via, server, store, timing, voiceprint
from command_bridge import owed as owed_mod


class _Sock:
    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)

    def of(self, kind):
        return [m for m in self.sent if m.get("type") == kind]


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.muted = False
    st.channel_open = True
    st.liaisons = {}
    return st


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: got.append({"stage": stage, **f}))
    return got


def _ctl(state, ws, msg):
    asyncio.run(server._on_control(state, json.dumps(msg), ws))  # type: ignore[arg-type]


def _page(state, **hello):
    ws = _Sock()
    state.clients.add(ws)
    state.client_net[ws] = {"path": "this_machine", "front": None}
    _ctl(state, ws, {"type": "hello", "sample_rate": 16000, "streams": True, **hello})
    ws.sent.clear()
    return ws


def _type(state, ws, text, **extra):
    _ctl(state, ws, {"type": "typed", "text": text, **extra})


def _log(state):
    return store.read_turns(state.session)


# --- the turn ----------------------------------------------------------------------------------------

def test_a_typed_line_is_logged_as_his_turn_on_the_lane_he_is_on(state, stamps):
    ws = _page(state, mobile=False)
    live = state.lanes.current
    _type(state, ws, "Stop the poller.")
    turns = _log(state)
    assert len(turns) == 1
    turn = turns[0]
    assert turn["text"] == "Stop the poller."
    assert turn["addressed"] is True and turn["final"] is True
    assert turn["lane"] == live
    assert turn["reason"] == "typed" and turn["source"] == "typed"


def test_the_lanes_watch_gets_it_and_can_tell_it_from_speech(state, stamps):
    ws = _page(state, mobile=False)
    _type(state, ws, "Do the fixes yourself.")
    got, cursor = store.turns_since(state.session, -1, addressed_only=True, lane=state.lanes.current,
                                    default_lane=state.lanes.default)
    assert cursor == got[0]["id"]
    assert [t["text"] for t in got] == ["Do the fixes yourself."]
    slim = cli._slim_turn(got[0], state.lanes.current)
    assert slim["source"] == "typed" and slim["reason"] == "typed"
    assert slim["heard_via"] == "laptop_browser, typed, this_machine, canvas yes, visibility unknown"


def test_it_is_unread_on_that_lane_until_a_watch_returns_it(state, stamps):
    ws = _page(state)
    _type(state, ws, "one")
    turn = _log(state)[-1]
    assert state.lane_awaiting_read[state.lanes.current] == turn["id"]
    assert state.pending_turns(turn["id"]) == 1


def test_every_page_is_told_the_turn_and_the_sender_gets_its_id(state, stamps):
    ws, other = _page(state), _page(state)
    _type(state, ws, "hello", ref="k7")
    turn = _log(state)[-1]
    for sock in (ws, other):
        assert [m["id"] for m in sock.of("turn")] == [turn["id"]]
        assert sock.of("consumed")
    assert ws.of("typed_ack") == [{"type": "typed_ack", "id": turn["id"], "lane": turn["lane"], "ref": "k7"}]
    assert other.of("typed_ack") == []


def test_the_text_is_kept_as_typed_but_for_the_space_around_it(state, stamps):
    ws = _page(state)
    _type(state, ws, "  line one\nline two: `rm -rf ~`  ")
    assert _log(state)[-1]["text"] == "line one\nline two: `rm -rf ~`"


def test_a_question_typed_to_a_lead_is_owed_an_answer(state, stamps, monkeypatch):
    recorded = []
    monkeypatch.setattr(owed_mod, "record", lambda session, kind, **f: recorded.append((kind, f)))
    state.liaisons = {state.lanes.current: []}
    ws = _page(state)
    _type(state, ws, "What time is the meeting?")
    turn = _log(state)[-1]
    assert recorded == [("question", {"turn": turn["id"], "lane": turn["lane"]})]


def test_it_is_stamped_in_the_timing_log_with_who_sent_it(state, stamps):
    ws = _page(state)
    server._client_connected(state, ws, peer="127.0.0.1")
    _type(state, ws, "x" * 200)
    rec = [s for s in stamps if s["stage"] == "turn_logged"][-1]
    assert rec["typed"] is True and rec["turn"] == _log(state)[-1]["id"]
    assert rec["addressed"] is True and rec["text"] == "x" * 80
    assert rec["client"] == "page" and rec["peer"] == "127.0.0.1"


def test_the_voiceprint_never_learns_from_a_typed_line(state, stamps, monkeypatch):
    calls = []
    monkeypatch.setattr(voiceprint, "enroll", lambda *a, **k: calls.append(a) or {"count": 1})
    ws = _page(state)
    _type(state, ws, f"hey {state.lanes.current} remember this")
    assert _log(state) and calls == []


# --- what is refused ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text, code", [
    ("", "empty"), ("   \n\t ", "empty"), (None, "bad_text"), (42, "bad_text"), (["a"], "bad_text"),
])
def test_nothing_to_send_is_refused_and_nothing_is_logged(state, stamps, text, code):
    ws = _page(state)
    _type(state, ws, text, ref="r1")
    assert _log(state) == []
    refused = ws.of("typed_refused")
    assert len(refused) == 1 and refused[0]["code"] == code and refused[0]["ref"] == "r1"
    assert refused[0]["error"]
    assert ws.of("turn") == [] and ws.of("typed_ack") == []
    assert state.lane_awaiting_read == {}


def test_the_length_limit_is_the_literal_decided_and_is_inclusive(state, stamps):
    assert config.TYPED_TURN_MAX_CHARS == 4000
    ws = _page(state)
    _type(state, ws, "a" * 4001)
    assert _log(state) == [] and ws.of("typed_refused")[0]["code"] == "too_long"
    assert ws.of("typed_refused")[0]["max_chars"] == 4000
    _type(state, ws, "a" * 4000)
    assert len(_log(state)) == 1 and len(_log(state)[0]["text"]) == 4000


def test_a_read_only_page_cannot_type_for_him(state, stamps):
    ws = _page(state, role="spectate")
    _type(state, ws, "I am not him")
    assert _log(state) == []
    assert ws.of("typed_refused")[0]["code"] == "read_only_page"


def test_a_refusal_is_stamped_without_his_words(state, stamps, monkeypatch):
    monkeypatch.setattr(config, "TYPED_WHILE_MUTED_OR_OFF", False)     # the rule that refuses it, pinned here
    state.muted = True
    ws = _page(state)
    _type(state, ws, "secret words")
    rec = [s for s in stamps if s["stage"] == "typed_refused"][-1]
    assert rec["code"] == "muted" and rec["chars"] == len("secret words")
    assert "secret" not in json.dumps(rec)


# --- call: is a typed line taken while he is muted, or with the orb off -------------------------------

def test_the_shipped_rule_is_taken_while_muted_or_off():
    assert config.TYPED_WHILE_MUTED_OR_OFF is True


@pytest.mark.parametrize("muted, channel_open, code", [
    (True, True, "muted"), (False, False, "orb_off"), (True, False, "muted"),
])
def test_refused_while_muted_or_with_the_orb_off(state, stamps, monkeypatch, muted, channel_open, code):
    monkeypatch.setattr(config, "TYPED_WHILE_MUTED_OR_OFF", False)
    state.muted, state.channel_open = muted, channel_open
    ws = _page(state)
    _type(state, ws, "can you hear this")
    assert _log(state) == []
    assert ws.of("typed_refused")[0]["code"] == code
    assert state.muted is muted and state.channel_open is channel_open


@pytest.mark.parametrize("muted, channel_open", [(True, True), (False, False), (True, False)])
def test_taken_while_muted_or_off_when_the_rule_says_so(state, stamps, monkeypatch, muted, channel_open):
    monkeypatch.setattr(config, "TYPED_WHILE_MUTED_OR_OFF", True)
    state.muted, state.channel_open = muted, channel_open
    ws = _page(state)
    _type(state, ws, "can you read this")
    assert [t["text"] for t in _log(state)] == ["can you read this"]
    assert ws.of("typed_ack") and ws.of("typed_refused") == []
    # typing changes neither switch: he is still muted, the orb is still off
    assert state.muted is muted and state.channel_open is channel_open


# --- call: does a typed "hey <lane>" move him --------------------------------------------------------

def test_the_shipped_rule_is_typed_text_never_moves_him():
    assert config.TYPED_MOVES_LANE is False


@pytest.fixture
def two_lanes(state):
    state.lanes.add("rigel")
    return state.lanes.current, "rigel"


def test_a_typed_name_does_not_move_him_and_the_lane_he_is_on_gets_it(state, stamps, monkeypatch, two_lanes):
    monkeypatch.setattr(config, "TYPED_MOVES_LANE", False)
    live, other = two_lanes
    ws = _page(state)
    _type(state, ws, f"hey {other} what is the status")
    turn = _log(state)[-1]
    assert turn["lane"] == live and turn["addressed"] is True
    assert turn["text"] == f"hey {other} what is the status"
    assert state.lanes.current == live
    assert ws.of("lane") == []
    assert other not in state.lane_awaiting_read


def test_a_typed_bare_name_is_still_a_turn_for_the_lane_he_is_on(state, stamps, monkeypatch, two_lanes):
    monkeypatch.setattr(config, "TYPED_MOVES_LANE", False)
    live, other = two_lanes
    ws = _page(state)
    _type(state, ws, f"hey {other}")
    turn = _log(state)[-1]
    assert turn["lane"] == live and turn["addressed"] is True and turn["reason"] == "typed"


def test_a_typed_name_moves_him_when_the_rule_says_so(state, stamps, monkeypatch, two_lanes):
    monkeypatch.setattr(config, "TYPED_MOVES_LANE", True)
    live, other = two_lanes
    ws = _page(state)
    _type(state, ws, f"hey {other} what is the status")
    turn = _log(state)[-1]
    assert turn["lane"] == other and turn["addressed"] is True and turn["reason"] == "typed"
    assert state.lanes.current == other
    assert state.lane_awaiting_read == {other: turn["id"]}
    assert ws.of("typed_ack")[0]["lane"] == other


def test_with_that_rule_a_bare_typed_name_moves_him_and_asks_nobody(state, stamps, monkeypatch, two_lanes):
    monkeypatch.setattr(config, "TYPED_MOVES_LANE", True)
    live, other = two_lanes
    ws = _page(state)
    _type(state, ws, f"hey {other}")
    turn = _log(state)[-1]
    assert state.lanes.current == other
    assert turn["addressed"] is False and turn["reason"] == "summons" and turn["source"] == "typed"
    assert state.lane_awaiting_read == {}


def test_with_that_rule_a_bare_near_miss_goes_to_nobody_and_he_is_told(state, stamps, monkeypatch, two_lanes):
    monkeypatch.setattr(config, "TYPED_MOVES_LANE", True)
    live, other = two_lanes
    ws = _page(state)
    _type(state, ws, "hey rigal")
    assert _log(state) == []
    assert state.lanes.current == live
    refused = ws.of("typed_refused")[0]
    assert refused["code"] == "ambiguous_lane" and other in refused["candidates"]


def test_without_a_name_the_rule_changes_nothing(state, stamps, monkeypatch, two_lanes):
    live, other = two_lanes
    for moves in (False, True):
        monkeypatch.setattr(config, "TYPED_MOVES_LANE", moves)
        ws = _page(state)
        _type(state, ws, "carry on with the plan")
        assert _log(state)[-1]["lane"] == live and state.lanes.current == live


# --- heard_via ---------------------------------------------------------------------------------------

def test_the_log_keeps_where_he_typed_it_and_that_it_was_typed(state, stamps):
    ws = _page(state, mobile=True, mic={"device": "Bluetooth headset"})
    _type(state, ws, "x")
    via = _log(state)[-1]["heard_via"]
    assert via["client"] == "phone_browser" and via["input"] == "typed"
    # the socket's own cached answer is not marked: his next SPOKEN turn from this page is not typed
    assert "input" not in (server._via_of(state, ws) or {})


def test_the_line_names_typed_in_place_of_a_mic_route():
    page = {"client": "phone_browser", "input": "typed",
            "mic": {"route": "bluetooth", "label": "Bluetooth headset", "source": "label"},
            "output": {"route": "speakerphone", "label": "Speaker", "source": "label"},
            "network": {"path": "front", "front": "tailscale", "transport": None},
            "canvas": {"can_show": True, "visible": True}}
    assert heard_via.compact(page) == "phone_browser, typed, front tailscale, canvas yes"
    spoken = {k: v for k, v in page.items() if k != "input"}
    assert heard_via.compact(spoken) == "phone_browser, bluetooth (label), out speakerphone, front tailscale, canvas yes"


def test_describe_names_the_typed_turn():
    doc = json.dumps(cli.DESCRIBE["turn_schema"])
    assert "'typed'" in doc
    assert "source" in cli.DESCRIBE["turn_schema"]
    assert "typed" in cli.HEARD_VIA_DOC
