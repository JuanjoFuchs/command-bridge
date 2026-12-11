"""The /tni/ proxy carries HTTP validators both ways, so a file TNI didn't change comes back as a 304, not 1.2 MB again.

(procyon, from 67 colony_switch stamps): 57 of 67 switches into the colony were cold, every cold one a new UI page
re-fetching TNI's app.js and cast. handle_tni sent upstream only Content-Type, Content-Length and Accept, and passed
back only Cache-Control and Vary, so an ETag from TNI (regulus's static.ts work) could never reach the browser and the
browser's If-None-Match could never reach TNI. A faked upstream session: no socket, no server.
"""
import asyncio
from typing import Any

from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from multidict import CIMultiDict

from command_bridge import server


class _Content:
    def __init__(self, body: bytes):
        self.body = body

    async def iter_chunked(self, n):
        if self.body:
            yield self.body


class _Up:
    def __init__(self, status, headers, body=b""):
        self.status, self.headers, self.content = status, CIMultiDict(headers), _Content(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    """Answers every request with one canned upstream reply, and keeps what was asked."""

    def __init__(self, reply: _Up):
        self.reply = reply
        self.asked: list[dict[str, Any]] = []

    def request(self, method, url, headers=None, **kw):
        self.asked.append({"method": method, "url": str(url), "headers": dict(headers or {})})
        return self.reply


def _proxy(monkeypatch, reply: _Up, headers: dict[str, str]):
    app = web.Application()
    session = _Session(reply)
    app["state"], app["tni_http"] = object(), session
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    monkeypatch.setattr(server.config, "tni_url", lambda: "http://127.0.0.1:1")
    req = make_mocked_request("GET", "/tni/app.js", headers=headers, app=app)
    resp = asyncio.run(server.handle_tni(req))
    return resp, session


ETAG = '"app-5c1f"'
MODIFIED = "Sat, 28 Nov 2026 16:00:00 GMT"


def test_the_browsers_validators_reach_tni(monkeypatch):
    _, session = _proxy(monkeypatch, _Up(304, {"ETag": ETAG}),
                        {"If-None-Match": ETAG, "If-Modified-Since": MODIFIED})
    sent = session.asked[0]["headers"]
    assert sent.get("If-None-Match") == ETAG and sent.get("If-Modified-Since") == MODIFIED


def test_tnis_validators_reach_the_browser(monkeypatch):
    resp, _ = _proxy(monkeypatch, _Up(200, {"Content-Type": "text/javascript", "ETag": ETAG,
                                            "Last-Modified": MODIFIED, "Cache-Control": "no-cache"}, b"x" * 10), {})
    assert resp.status == 200
    assert resp.headers.get("ETag") == ETAG and resp.headers.get("Last-Modified") == MODIFIED
    assert resp.headers.get("Cache-Control") == "no-cache"


def test_a_304_goes_through_as_a_304_with_its_etag(monkeypatch):
    # As a real browser asks (every one offers gzip), and as TNI may answer: a 304 that still names its file's type.
    # mizar's Z-V9 on fca08de: without the 304 guard on compression, this lost its ETag and the test stayed green.
    resp, _ = _proxy(monkeypatch, _Up(304, {"ETag": ETAG, "Cache-Control": "no-cache", "Content-Type": "text/javascript",
                                            "Vary": "Accept-Encoding"}),
                     {"If-None-Match": ETAG, "Accept-Encoding": "gzip, deflate, br"})
    assert resp.status == 304 and resp.headers.get("ETag") == ETAG and not resp.compression
    assert "Content-Type" not in resp.headers and "Content-Encoding" not in resp.headers   # no body, nothing to type


def test_a_body_cb_compresses_itself_never_carries_tnis_plain_tag(monkeypatch):
    """regulus: TNI's tag is one per version AND encoding (the gzip one ends -gz). When TNI answers plain and CB
    gzips the body for the phone, the plain tag would label a gzip body, so it is not passed on."""
    resp, _ = _proxy(monkeypatch, _Up(200, {"Content-Type": "text/javascript", "ETag": ETAG}, b"x" * 10),
                     {"Accept-Encoding": "identity"})
    assert resp.headers.get("ETag") == ETAG                  # nothing compressed: the tag is TNI's and true
    resp, _ = _proxy(monkeypatch, _Up(200, {"Content-Type": "text/javascript", "ETag": ETAG}, b"x" * 10),
                     {"Accept-Encoding": "gzip"})
    assert resp.compression and "ETag" not in resp.headers
    # (mizar's Z-V6: a client offering only deflate gets a deflated body too, so the plain tag goes there as well)
    resp, _ = _proxy(monkeypatch, _Up(200, {"Content-Type": "text/javascript", "ETag": ETAG}, b"x" * 10),
                     {"Accept-Encoding": "deflate"})
    assert resp.compression and "ETag" not in resp.headers


def test_nothing_else_of_the_browsers_goes_upstream(monkeypatch):
    """Only the validators join the list: the cookie that carries his token stays here."""
    _, session = _proxy(monkeypatch, _Up(200, {"Content-Type": "text/plain"}, b"ok"),
                        {"If-None-Match": ETAG, "Cookie": "cb_tni=secret", "Authorization": "Bearer secret"})
    sent = session.asked[0]["headers"]
    assert "Cookie" not in sent and "Authorization" not in sent
