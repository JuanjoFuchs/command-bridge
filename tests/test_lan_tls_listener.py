"""One app, two listeners on one port: loopback in plain http, the home address in https with the kept certificate.

Real sockets on an isolated port, never 8765: 127.0.0.1 stands for loopback and 127.0.0.2 for the Wi-Fi address
(both are loopback on Windows and Linux, so nothing leaves the machine). The client checks what the app checks:
the certificate it is shown has the pin, and a certificate with another pin is not that server.
"""
import asyncio
import hashlib
import socket
import ssl
import urllib.request

import pytest
from aiohttp import web

from command_bridge import lan_tls, server

LOOP_HOST, WIFI_HOST = "127.0.0.1", "127.0.0.2"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind((LOOP_HOST, 0))
        return s.getsockname()[1]


def _shown_pin(host: str, port: int) -> str:
    """The SHA-256 of the certificate the listener shows: what the app compares with its pin."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE           # trust is the pin's job, compared below, as in the app
    with socket.create_connection((host, port), timeout=5) as raw, ctx.wrap_socket(raw) as tls:
        return hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()


async def _ok(_request: web.Request) -> web.Response:
    return web.Response(text="ok")


@pytest.fixture
def split(tmp_path):
    try:
        with socket.socket() as s:
            s.bind((WIFI_HOST, 0))
    except OSError:
        pytest.skip("127.0.0.2 cannot be bound here")
    tls = lan_tls.ensure(str(tmp_path))
    app = web.Application()
    app.router.add_get("/health", _ok)
    port = _free_port()
    loop = asyncio.new_event_loop()
    task = loop.create_task(server._serve_split(app, LOOP_HOST, WIFI_HOST, port, lan_tls.server_context(tls)))
    loop.run_until_complete(asyncio.sleep(0.5))
    yield loop, port, tls
    task.cancel()
    loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
    loop.close()


def _get(loop, url, **kw):
    return loop.run_until_complete(asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=5, **kw).read()))


def test_loopback_stays_plain_http(split):
    loop, port, _ = split
    assert _get(loop, f"http://{LOOP_HOST}:{port}/health") == b"ok"


def test_the_wifi_address_is_https_with_the_kept_certificate(split):
    loop, port, tls = split
    assert loop.run_until_complete(asyncio.to_thread(_shown_pin, WIFI_HOST, port)) == tls["pin"]
    ctx = ssl.create_default_context(cafile=tls["cert"])
    ctx.check_hostname = False                # the certificate names no address, on purpose
    assert _get(loop, f"https://{WIFI_HOST}:{port}/health", context=ctx) == b"ok"


def test_plain_http_to_the_wifi_address_gets_nothing(split):
    loop, port, _ = split
    # The TLS listener drops a plain request: a reset, a closed connection, or a status line that is not HTTP.
    import http.client
    with pytest.raises((OSError, http.client.HTTPException)):
        _get(loop, f"http://{WIFI_HOST}:{port}/health")


def test_another_certificate_is_not_this_server(split, tmp_path):
    loop, port, tls = split
    other = lan_tls.ensure(str(tmp_path / "another-device"))
    assert other["pin"] != tls["pin"]
    assert loop.run_until_complete(asyncio.to_thread(_shown_pin, WIFI_HOST, port)) != other["pin"]
