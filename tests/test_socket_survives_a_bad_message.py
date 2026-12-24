"""One bad control message never ends a socket.

The socket loop (`_read_frames`) guards each control message: the exception is stamped (`control_failed`, its type and the
message's kind, never its text) and the next message on the same socket is read as usual.

Drives the real `_read_frames` and `_on_control` with a fake socket, as test_two_pages_one_room does.
"""
import asyncio
import json

import pytest
from aiohttp import WSMsgType

from command_bridge import native, server


class _Msg:
    def __init__(self, text: str):
        self.type = WSMsgType.TEXT
        self.data = text


class _Sock:
    def __init__(self, texts: list[str]):
        self.texts = texts
        self.sent: list[dict] = []

    async def send_json(self, obj):
        self.sent.append(obj)

    async def __aiter__(self):
        for t in self.texts:
            yield _Msg(t)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("t", token=None)


def _stamps(tmp_path, stage):
    log = next(tmp_path.rglob("t.timing.jsonl"), None)
    if log is None:
        return []
    return [r for r in (json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()) if r.get("stage") == stage]


HELLO = json.dumps({"type": "hello", "sample_rate": 16000, "native": {"protocol": 1, "ops": ["audio"]}})
SECRET = "do not log this text"


def _read(state, ws):
    return asyncio.run(server._read_frames(state, ws, asyncio.new_event_loop()))


def test_a_raising_handler_does_not_end_the_socket(state, tmp_path, monkeypatch):
    def boom(client, msg):
        raise ValueError(SECRET)
    monkeypatch.setattr(native, "apply_report", boom)
    ws = _Sock([HELLO, json.dumps({"type": "native_state", "call": True, "note": SECRET}),
                json.dumps({"type": "hello", "sample_rate": 16000})])
    state.clients.add(ws)
    _read(state, ws)
    acks = [m for m in ws.sent if m.get("type") == "hello_ack"]
    assert len(acks) == 2, "the message after the bad one was never read"
    failed = _stamps(tmp_path, "control_failed")
    assert len(failed) == 1 and failed[0]["error"] == "ValueError" and failed[0]["kind"] == "native_state"
    text = next(tmp_path.rglob("t.timing.jsonl")).read_text(encoding="utf-8")
    assert SECRET not in text, "the message's text or the error's text reached the log"


def test_a_kind_the_server_does_not_know_is_never_logged(state, tmp_path, monkeypatch):
    """The type is the sender's text: a token-shaped one (32 hex) is logged as no kind at all."""
    token_shaped = "0123456789abcdef0123456789abcdef"

    async def boom(*_a, **_k):
        raise RuntimeError("x")
    monkeypatch.setattr(server, "_on_control", boom)
    ws = _Sock([json.dumps({"type": token_shaped}), json.dumps({"type": "played"})])
    state.clients.add(ws)
    _read(state, ws)
    failed = _stamps(tmp_path, "control_failed")
    assert [f["kind"] for f in failed] == [None, "played"]
    assert token_shaped not in next(tmp_path.rglob("t.timing.jsonl")).read_text(encoding="utf-8")


def test_the_known_kinds_are_the_ones_the_server_dispatches():
    """CONTROL_KINDS is read from _on_control's own branches, so a new message type is logged by name once it is
    added there and here, and a name that is no longer dispatched leaves the set."""
    import inspect
    import re as _re
    src = inspect.getsource(server._on_control)
    dispatched = set(_re.findall(r'kind == "([a-z_]+)"', src))
    assert dispatched == set(server.CONTROL_KINDS)


def test_a_message_that_is_not_json_is_still_read_past(state, tmp_path, monkeypatch):
    """Whatever the handler does with garbage today, the socket goes on reading."""
    ws = _Sock(["{not json", HELLO])
    state.clients.add(ws)
    _read(state, ws)
    assert any(m.get("type") == "hello_ack" for m in ws.sent)


def test_a_cancelled_reader_still_stops(state, monkeypatch):
    """The guard catches errors, never a cancellation: a server stopping must still end the loop."""
    async def cancel(*_a, **_k):
        raise asyncio.CancelledError
    monkeypatch.setattr(server, "_on_control", cancel)
    ws = _Sock([HELLO, HELLO])
    with pytest.raises(asyncio.CancelledError):
        _read(state, ws)
