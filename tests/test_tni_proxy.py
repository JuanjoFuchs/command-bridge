"""The colony tab reaches Tokens Not Included through `/tni/` (JJ: "render tokens not included
inside of Command Bridge").

Real `build_app` on a real socket, in front of a stub TNI on a real socket: this module IS the HTTP behaviour, so a
stubbed request would test nothing. TNI shows file names from private repos, and the loopback listener is what every
tunnel arrives on, so the gate is the first thing held here. And a TNI that is gone must cost one quick answer.
"""
import asyncio
import gzip
import json
import socket
import time

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import config, server

TOKEN = "probe-token"


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run(body, monkeypatch, tmp_path, up_routes=None):
    """`body(client, seen)` against the real app; `up_routes` None = TNI is down."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    seen: list = []

    async def echo(request):
        seen.append({"method": request.method, "path": request.raw_path, "body": await request.read(),
                     "headers": dict(request.headers)})
        return web.Response(text="<html>tni</html>", content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def go():
        upstream = None
        if up_routes is not False and up_routes is not None:
            up = web.Application(client_max_size=16 * 1024 * 1024)
            up.router.add_route("*", "/{tail:.*}", up_routes if callable(up_routes) else echo)
            upstream = TestServer(up)
            await upstream.start_server()
            monkeypatch.setenv("COMMAND_BRIDGE_TNI_URL", str(upstream.make_url("/")))
        else:
            monkeypatch.setenv("COMMAND_BRIDGE_TNI_URL", f"http://127.0.0.1:{_closed_port()}")
        app = server.build_app("t", token=TOKEN)
        # CookieJar(unsafe=True): the default jar drops cookies from a bare IP, which is what a test server has
        client = TestClient(TestServer(app), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await client.start_server()
        try:
            await body(client, seen)
        finally:
            await client.close()
            if upstream:
                await upstream.close()

    asyncio.run(go())


def test_without_the_token_nothing_reaches_tni(monkeypatch, tmp_path):
    """Even on loopback: that is where a tunnel's requests come from."""
    async def body(client, seen):
        for path in ("/tni/", "/tni/state", "/tni/private/colony.json"):
            assert (await client.get(path)).status == 403
        assert (await client.post("/tni/frames", data=b"[]")).status == 403
        assert (await client.get("/tni/?token=wrong")).status == 403
        assert seen == []
    _run(body, monkeypatch, tmp_path, up_routes=True)


def test_the_token_once_then_the_cookie_carries_the_relative_fetches(monkeypatch, tmp_path):
    """TNI's page fetches ./state, ./art/... with no query; a fetch can't carry what its page has no reason to know."""
    async def body(client, seen):
        r = await client.get(f"/tni/?token={TOKEN}")
        assert r.status == 200 and await r.text() == "<html>tni</html>"
        set_cookie = r.headers["Set-Cookie"]
        assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie and "Path=/tni/" in set_cookie
        for path in ("/tni/state", "/tni/app.js", "/tni/art/colony.json", "/tni/private/roster.json"):
            assert (await client.get(path)).status == 200, path
        assert [s["path"] for s in seen] == ["/", "/state", "/app.js", "/art/colony.json", "/private/roster.json"]
    _run(body, monkeypatch, tmp_path, up_routes=True)


def test_the_cookie_opens_nothing_outside_tni(monkeypatch, tmp_path):
    async def body(client, seen):
        await client.get(f"/tni/?token={TOKEN}")
        assert (await client.get("/fleet/state")).status == 403
    _run(body, monkeypatch, tmp_path, up_routes=True)


def test_the_token_never_goes_upstream_and_the_query_does(monkeypatch, tmp_path):
    async def body(client, seen):
        await client.get(f"/tni/frames?t=12.5&image=1&token={TOKEN}&session=main")
        assert seen[0]["path"] == "/frames?t=12.5&image=1"
        assert TOKEN not in str(seen[0]["headers"])
        await client.get(f"/tni/art/a%20b.webp?token={TOKEN}")     # an encoded name stays encoded
        assert seen[1]["path"] == "/art/a%20b.webp"
    _run(body, monkeypatch, tmp_path, up_routes=True)


def test_a_post_bigger_than_the_servers_body_limit_arrives_whole(monkeypatch, tmp_path):
    """TNI's page POSTs ./frames with JPEGs; `request.read()` would have refused past 1 MB."""
    big = b"x" * (3 * 1024 * 1024)

    async def body(client, seen):
        r = await client.post(f"/tni/frames?token={TOKEN}", data=big, headers={"Content-Type": "application/json"})
        assert r.status == 200
        assert seen[0]["method"] == "POST" and seen[0]["body"] == big
        assert seen[0]["headers"]["Content-Type"] == "application/json"
    _run(body, monkeypatch, tmp_path, up_routes=True)


def test_an_answer_keeps_its_status_and_type(monkeypatch, tmp_path):
    async def tni(request):
        if request.path == "/missing":
            return web.Response(status=404)
        if request.path == "/state":
            return web.json_response({"floors": []}, headers={"Cache-Control": "no-cache"})
        return web.Response(body=b"RIFFxxxxWEBP", content_type="image/webp", headers={"Cache-Control": "no-cache"})

    async def body(client, seen):
        assert (await client.get(f"/tni/missing?token={TOKEN}")).status == 404
        r = await client.get(f"/tni/state?token={TOKEN}")
        assert r.headers["Content-Type"].startswith("application/json") and r.headers["Cache-Control"] == "no-cache"
        assert await r.json() == {"floors": []}
        r = await client.get(f"/tni/art/x.webp?token={TOKEN}")
        assert r.headers["Content-Type"] == "image/webp"
        assert await r.read() == b"RIFFxxxxWEBP"
        # a return to the tab must not pull the art again; what's token-gated stays out of shared caches
        assert r.headers["Cache-Control"] == f"private, max-age={config.TNI_ART_CACHE_S}"
    _run(body, monkeypatch, tmp_path, up_routes=tni)


APP_JS = b"export const colony = 'tokens not included';\n" * 4000
# (TNI's gzip, made once with a fixed mtime: gzip stamps the second it ran into its header, so two compressions across
# a second's edge differ in that byte and the byte-for-byte check below flaked; mizar)
APP_JS_GZ = gzip.compress(APP_JS, 9, mtime=0)


async def _tni_like(request):
    """TNI's static serving: level-9 gzip when the ask offers it, the file as it is when it doesn't."""
    head = {"Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if request.path == "/app.js" and "gzip" in request.headers.get("Accept-Encoding", ""):
        return web.Response(body=APP_JS_GZ, content_type="text/javascript",
                            headers={**head, "Content-Encoding": "gzip"})
    if request.path == "/app.js":
        return web.Response(body=APP_JS, content_type="text/javascript", headers=head)
    return web.json_response({"floors": ["x" * 40] * 200})


def test_tnis_own_gzip_goes_through_as_tni_sent_it(monkeypatch, tmp_path):
    """mizar: CB offered aiohttp's own gzip, unzipped TNI's answer and compressed it again per request
    (deflate, 170 KB on the wire against TNI's 164 KB). An ask that takes gzip gets TNI's bytes, untouched."""
    async def body(client, seen):
        r = await client.get(f"/tni/app.js?token={TOKEN}", headers={"Accept-Encoding": "gzip, deflate, br"},
                             auto_decompress=False)
        assert r.status == 200
        assert r.headers["Content-Encoding"] == "gzip" and r.headers["Vary"] == "Accept-Encoding"
        assert await r.read() == APP_JS_GZ
    _run(body, monkeypatch, tmp_path, up_routes=_tni_like)


def test_an_ask_that_takes_no_encoding_gets_the_file_and_tni_is_asked_for_none(monkeypatch, tmp_path):
    async def body(client, seen):
        r = await client.get(f"/tni/app.js?token={TOKEN}", skip_auto_headers=["Accept-Encoding"],
                             auto_decompress=False)
        assert r.status == 200 and "Content-Encoding" not in r.headers
        assert await r.read() == APP_JS
    asked: list = []

    async def tni(request):
        asked.append(request.headers.get("Accept-Encoding"))
        return await _tni_like(request)
    _run(body, monkeypatch, tmp_path, up_routes=tni)
    assert asked == ["identity"]


def test_what_tni_sends_plain_cb_still_compresses_for_the_phone(monkeypatch, tmp_path):
    async def body(client, seen):
        r = await client.get(f"/tni/state?token={TOKEN}", headers={"Accept-Encoding": "gzip"}, auto_decompress=False)
        assert r.headers.get("Content-Encoding") == "gzip"
        assert json.loads(gzip.decompress(await r.read())) == {"floors": ["x" * 40] * 200}
    _run(body, monkeypatch, tmp_path, up_routes=_tni_like)


def test_the_bare_prefix_redirects_because_relative_urls_need_the_slash(monkeypatch, tmp_path):
    async def body(client, seen):
        r = await client.get(f"/tni?token={TOKEN}", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"] == f"/tni/?token={TOKEN}"
    _run(body, monkeypatch, tmp_path, up_routes=True)


def test_down_the_frame_gets_a_page_that_says_so_and_retries(monkeypatch, tmp_path):
    async def body(client, seen):
        t0 = time.monotonic()
        r = await client.get(f"/tni/?token={TOKEN}")
        took = time.monotonic() - t0
        html = await r.text()
        assert r.status == 503 and r.headers["Content-Type"].startswith("text/html")
        assert "Tokens Not Included isn't running" in html and config.TNI_START_COMMAND in html
        assert str(config.TNI_DOWN_RETRY_MS) in html and "location.reload()" in html
        assert TOKEN not in html
        assert took < config.TNI_CONNECT_TIMEOUT_S + 1.0
    _run(body, monkeypatch, tmp_path)


def test_down_a_fetch_gets_a_bare_503_not_html_to_parse(monkeypatch, tmp_path):
    async def body(client, seen):
        r = await client.get(f"/tni/state?token={TOKEN}")
        assert r.status == 503 and r.headers["Content-Type"].startswith("text/plain")
    _run(body, monkeypatch, tmp_path)


def test_a_hung_tni_cannot_hold_the_server(monkeypatch, tmp_path):
    """The event loop that serves /tni/ also serves the audio: another route answers while TNI says nothing."""
    monkeypatch.setattr(config, "TNI_TOTAL_TIMEOUT_S", 0.5)

    async def hang(request):
        await asyncio.sleep(3)
        return web.Response(text="late")

    async def body(client, seen):
        slow = asyncio.create_task(client.get(f"/tni/state?token={TOKEN}"))
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        assert (await client.get("/health")).status == 200
        assert time.monotonic() - t0 < 0.3
        assert (await slow).status == 503
    _run(body, monkeypatch, tmp_path, up_routes=hang)


def test_the_setting_is_registered_with_a_default():
    assert "COMMAND_BRIDGE_TNI_URL" in {s["key"] for s in config.SETTINGS}


def test_a_trailing_slash_in_the_setting_does_not_double(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_TNI_URL", "http://127.0.0.1:9/")
    assert config.tni_url() == "http://127.0.0.1:9"


def test_a_redirect_from_tni_keeps_its_target_under_the_prefix(monkeypatch, tmp_path):
    """TNI's demo server sends its bare page to a scene with a 302. Through the tab the browser must follow it to the
    scene under /tni/, never to CB's root and never off TNI (the rule itself: test_tni_location.py)."""
    async def tni(request):
        to = {"/rel": "./?agents=demo-work", "/rooted": "/?agents=demo-work", "/own": None, "/off": "http://evil.example/",
              "/a/esc": "../../api/status", "/a/b": "c"}
        loc = to[request.path] if to[request.path] is not None else str(request.url.with_path("/art").with_query(""))
        return web.Response(status=302, headers={"Location": loc})

    async def body(client, seen):
        # (a/b answering c: resolved against the path asked for, /tni/a/b, so /tni/a/c; never against the prefix alone)
        for path, want in (("rel", "/tni/?agents=demo-work"), ("rooted", "/tni/?agents=demo-work"), ("own", "/tni/art"),
                           ("a/b", "/tni/a/c")):
            r = await client.get(f"/tni/{path}?token={TOKEN}", allow_redirects=False)
            assert r.status == 302 and r.headers.get("Location") == want, path
        # (off TNI, or out of the prefix onto CB's own /api/status: no Location at all)
        for path in ("off", "a/esc"):
            r = await client.get(f"/tni/{path}?token={TOKEN}", allow_redirects=False)
            assert r.status == 302 and "Location" not in r.headers, path
    _run(body, monkeypatch, tmp_path, up_routes=tni)


@pytest.mark.parametrize("gone", ["/office/colony.js", "/page/frames", "/vendor/three/three.module.min.js"])
def test_what_the_colony_served_is_gone(gone, monkeypatch, tmp_path):
    async def body(client, seen):
        assert (await client.get(f"{gone}?token={TOKEN}")).status == 404
    _run(body, monkeypatch, tmp_path)
