"""A reply typed into the phone's notification reaches the agent that spoke, and the app knows whether he is muted.

JJ: "I'd like to be able to type replies or hit unmute or mute from the notification I get when you speak". The
server's half: a typed line may name its agent, a notification says which agent it is from, and a connecting app is
told his mute. The app's half is android/ (ProtocolTest, PrimitivesTest).
"""
import asyncio
import json

import pytest

from command_bridge import native, server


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
    st.consumed_cursor, st.liaisons = -1, {}
    for name in ("magnus", "vela"):
        st.lanes.add(name)
    st.lanes.current = "magnus"
    return st


@pytest.fixture
def ws(state):
    sock = _Sock()
    state.clients.add(sock)
    state.client_net[sock] = {"path": "lan", "front": None}
    return sock


def _type(state, ws, text="on it", **more):
    ws.sent.clear()
    asyncio.run(server._on_control(state, json.dumps({"type": "typed", "text": text, "ref": "1", **more}), ws))
    return next(m for m in ws.sent if m["type"] in ("typed_ack", "typed_refused"))


def test_a_reply_goes_to_the_agent_it_names_and_moves_him_nowhere(state, ws):
    ack = _type(state, ws, lane="vela")
    assert (ack["type"], ack["lane"]) == ("typed_ack", "vela")
    assert state.lanes.current == "magnus" and not ws.of("lane")
    assert [t["lane"] for t in ws.of("turn")] == ["vela"] and state.lane_awaiting_read["vela"] == ack["id"]


def test_a_line_that_names_nobody_goes_to_the_agent_he_is_on(state, ws):
    assert _type(state, ws)["lane"] == "magnus"


@pytest.mark.parametrize("lane", ["nobody", "everyone", "", 5, ["vela"]])
def test_a_name_that_is_no_agent_is_refused_and_reaches_no_one(state, ws, lane):
    got = _type(state, ws, lane=lane)
    assert (got["type"], got["code"], got["ref"]) == ("typed_refused", "unknown_lane", "1") and not ws.of("turn")


def test_the_same_word_to_two_agents_at_once_is_two_turns(state, ws):
    first, second = _type(state, ws, "yes", lane="vela"), _type(state, ws, "yes", lane="magnus", ref="2")
    assert first["id"] != second["id"] and second["lane"] == "magnus" and not second.get("duplicate")
    assert _type(state, ws, "yes", lane="magnus", ref="3")["duplicate"], "to the same agent it is the double press"


def _client(*ops):
    return native.NativeClient(protocol=1, ops=set(ops))


def _said(client, header):
    return native.on_broadcast({"type": "audio_header", **header}, client, channel_open=True, picked=None)


SAID = {"lane": "vela", "text": "The build passed."}


def test_a_notification_says_which_agent_it_is_from_and_each_agent_has_its_own():
    one = _said(_client("notify", "reply"), SAID)
    other = _said(_client("notify", "reply"), {**SAID, "lane": "magnus"})
    assert (one[0]["lane"], one[0]["key"], one[0]["title"]) == ("vela", "speak:vela", "Vela")
    assert other[0]["key"] != one[0]["key"]


def test_an_app_that_takes_no_replies_gets_the_notification_it_always_got():
    assert _said(_client("notify"), SAID) == [
        {"type": "native", "op": "notify", "key": "speak", "style": "alert", "title": "Vela", "text": SAID["text"]}]


def test_a_clip_from_no_agent_takes_no_reply():
    got = _said(_client("notify", "reply"), {"text": "hello"})
    assert "lane" not in got[0] and got[0]["key"] == "speak"


@pytest.mark.parametrize("muted", [True, False])
def test_a_connecting_app_is_told_whether_he_is_muted(state, ws, muted):
    state.muted = muted
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000,
                                                      "native": {"protocol": 1, "ops": ["notify"]}}), ws))
    assert ws.of("hello_ack")[-1]["muted"] is muted
