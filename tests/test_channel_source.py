"""Every `channel` change names the client that made it.

JJ, 2026-10-21 11:51: *"even though the UI on the phone was showing that the orb was off, somehow
[it] triggered for it to listen to me."* The timing log had `channel open: false` at 10:12:59 and
`open: true` at 11:49:12, and nothing that said which client sent either. The leading suspect (vela,
2026-10-28): the app's voice service re-asserts its own channel flag on every reconnect
(`SessionFlags.onConnect`), and that flag goes stale if its socket was down when a close was
broadcast. That can only be confirmed if the stamp says who and when, so it now does: the client
kind (`native` app service / `page`), its peer address, and the seconds since that socket connected
(a re-assert lands within a second of the connect; a tap does not).
"""
import asyncio
import json

import pytest

from command_bridge import server, timing


class _WS:
    def __init__(self):
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("chan", token=None)


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: got.append({"stage": stage, **f}))
    return got


def _control(state, ws, msg):
    asyncio.run(server._on_control(state, json.dumps(msg), ws))


def test_a_page_channel_change_names_the_page(state, stamps):
    ws = _WS()
    state.clients.add(ws)
    server._client_connected(state, ws, peer="127.0.0.1")
    _control(state, ws, {"type": "channel", "value": True})
    rec = [s for s in stamps if s["stage"] == "channel"][-1]
    assert rec["open"] is True
    assert rec["client"] == "page" and rec["peer"] == "127.0.0.1"
    assert rec["since_connect_s"] >= 0


def test_an_app_reassert_on_connect_names_the_app(state, stamps):
    ws = _WS()
    state.clients.add(ws)
    server._client_connected(state, ws, peer="100.64.0.7")
    _control(state, ws, {"type": "hello", "sample_rate": 16000,
                         "native": {"protocol": 1, "ops": ["awake"], "version": "0.9.0"}})
    _control(state, ws, {"type": "channel", "value": True})
    rec = [s for s in stamps if s["stage"] == "channel"][-1]
    assert rec["client"] == "native" and rec["peer"] == "100.64.0.7"
    assert rec["since_connect_s"] < 1.0


def test_connects_and_drops_are_stamped(state, stamps):
    ws = _WS()
    server._client_connected(state, ws, peer="10.0.0.5")
    assert {"stage": "client_connected", "peer": "10.0.0.5"}.items() <= stamps[-1].items()


@pytest.mark.parametrize("open_", [False, True])
def test_the_hello_ack_carries_the_channel_so_a_reconnecting_app_adopts_it(state, stamps, open_):
    """Fix A for the orb-off-but-listening bug (magnus, 2026-10-28 11:55): on reconnect the app
    takes the server's channel instead of re-asserting a flag that may be stale. The ack is the
    first thing it hears back on its own socket, so the ack carries it."""
    state.channel_open = open_
    ws = _WS()
    state.clients.add(ws)
    _control(state, ws, {"type": "hello", "sample_rate": 16000,
                         "native": {"protocol": 1, "ops": [], "version": "0.9.1"}})
    ack = [m for m in ws.sent if m.get("type") == "hello_ack"][-1]
    assert ack["channel"] is open_


def test_an_unknown_socket_still_stamps(state, stamps):
    """A socket the server never saw connect (a test, an old path) must not break the stamp."""
    _control(state, _WS(), {"type": "channel", "value": False})
    rec = [s for s in stamps if s["stage"] == "channel"][-1]
    assert rec["open"] is False and rec["client"] == "page" and rec["peer"] is None
