"""The /tni/ proxy passes an event stream through as a stream: no compression, no total timeout, each piece on arrival.

So the colony can push each world to its tab (one stream) instead of the tab polling four times a second. Compressing
a text/event-stream held the events in the compressor until its buffer filled, and the proxy's 30 s total timeout cut
every stream at 30 s. A faked upstream session, as test_tni_validators: no socket, no server. The real-socket check
(events spaced past the total timeout, each arriving at once) is tests/test_tni_sse_stream.py.
"""
import asyncio
from typing import Any

from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from multidict import CIMultiDict

from command_bridge import server


class _Content:
    def __init__(self, pieces: list[bytes]):
        self.pieces = pieces
        self.how = None

    async def iter_any(self):
        self.how = "any"
        for p in self.pieces:
            yield p

    async def iter_chunked(self, n):
        self.how = "chunked"
        yield b"".join(self.pieces)


class _Up:
    def __init__(self, status, headers, pieces):
        self.status, self.headers, self.content = status, CIMultiDict(headers), _Content(pieces)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    def __init__(self, reply: _Up):
        self.reply = reply
        self.asked: list[dict[str, Any]] = []

    def request(self, method, url, headers=None, **kw):
        self.asked.append({"method": method, "url": str(url), "headers": dict(headers or {}), **kw})
        return self.reply


EVENTS = [b"event: world\ndata: {\"seq\": 1}\n\n", b"event: world\ndata: {\"seq\": 2}\n\n"]


def _proxy(monkeypatch, reply: _Up, headers: dict[str, str]):
    app = web.Application()
    session = _Session(reply)
    app["state"], app["tni_http"] = object(), session
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    monkeypatch.setattr(server.config, "tni_url", lambda: "http://127.0.0.1:1")
    writes: list[bytes] = []
    real_write = web.StreamResponse.write

    async def write(self, data):
        writes.append(bytes(data))
        return await real_write(self, data)
    monkeypatch.setattr(web.StreamResponse, "write", write)
    req = make_mocked_request("GET", "/tni/world/stream", headers=headers, app=app)
    resp: Any = asyncio.run(server.handle_tni(req))
    return resp, session, writes


SSE_UP = {"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"}


def test_an_event_stream_is_not_compressed_and_each_event_is_written_as_it_comes(monkeypatch):
    reply = _Up(200, SSE_UP, EVENTS)
    resp, _, writes = _proxy(monkeypatch, reply, {"Accept": "text/event-stream", "Accept-Encoding": "gzip, br"})
    assert resp.compression is False and "Content-Encoding" not in resp.headers
    assert reply.content.how == "any", "pieces as they arrive, not filled 64 KB chunks"
    assert [w for w in writes if w] == EVENTS, "one write per piece, in order"
    assert resp.headers["Cache-Control"] == "no-store" and resp.headers["X-Accel-Buffering"] == "no"


def test_an_event_stream_has_no_total_timeout_but_a_bound_between_events(monkeypatch):
    _, session, _ = _proxy(monkeypatch, _Up(200, SSE_UP, EVENTS), {"Accept": "text/event-stream"})
    t = session.asked[0]["timeout"]
    assert t.total is None and t.sock_read == server.config.TNI_STREAM_IDLE_S
    assert t.sock_connect == server.config.TNI_CONNECT_TIMEOUT_S


def test_anything_else_keeps_the_session_timeout_and_compression(monkeypatch):
    reply = _Up(200, {"Content-Type": "application/json"}, [b'{"a": 1}'])
    resp, session, _ = _proxy(monkeypatch, reply, {"Accept": "application/json", "Accept-Encoding": "gzip"})
    assert "timeout" not in session.asked[0], "the session's 30 s total stands"
    assert resp.compression is True and reply.content.how == "chunked"


def test_the_idle_bound_is_minutes_not_the_total():
    assert server.config.TNI_STREAM_IDLE_S >= 60 and server.config.TNI_STREAM_IDLE_S > server.config.TNI_TOTAL_TIMEOUT_S
