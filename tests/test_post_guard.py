"""No other page can make his browser change anything here (mizar's A2, carried to every route; vela 11-18 13:56).

A frame's own form was closed by /app's JSON-only rule; a page in ANOTHER tab on his phone could still post a
`<form enctype=text/plain>` to any route that reads `request.json()` (aiohttp parses JSON whatever the content type),
with his device cookie riding along. One middleware now guards every state-changing request: an Origin that is not
this server's own is 403, and a body that is not JSON is 415. Unchanged: the CLI (no Origin, JSON), the Android app
(no Origin, OkHttp's `application/json; charset=utf-8`, on /lane and /pair/exchange), the pages (same Origin, JSON),
and the TNI proxy, which streams JPEG frames (Origin checked, type not).

An in-process aiohttp app per test with the real middleware and a stand-in route per group. No server, no browser.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import server

ROUTES = ["/say", "/brief", "/shutdown", "/lane", "/mute", "/page/view", "/pair/exchange", "/canvas/frame",
          "/switch", "/draw", "/reload", "/live/act", "/live/tap", "/tni/frames",
          "/still", "/vision",                     # the camera's and the screen's routes (phone-camera, merged 11-18)
          "/vision/watch"]                         # keep an eye (vision-watch; mizar's note, vela 17:47)
FORM = b'{"action": "switch", "name": "x"}'          # what a text/plain form can send: JSON-shaped text


def _run(fn):
    async def go():
        app = web.Application(middlewares=[server._post_guard])

        async def ok(_request):
            return web.json_response({"ok": True})
        for path in ROUTES:
            app.router.add_post(path, ok)
        async with TestClient(TestServer(app)) as c:
            return await fn(c)
    return asyncio.run(go())


@pytest.mark.parametrize("path", ROUTES)
def test_a_form_from_another_page_is_refused(path):
    async def fn(c):
        cross = await c.post(path, data=FORM, headers={"Content-Type": "text/plain", "Origin": "https://evil.example"})
        same_form = await c.post(path, data=FORM, headers={"Content-Type": "text/plain",
                                                           "Origin": f"http://{c.host}:{c.port}"})
        urlenc = await c.post(path, data=b"a=1", headers={"Content-Type": "application/x-www-form-urlencoded"})
        return cross.status, same_form.status, urlenc.status
    cross, same_form, urlenc = _run(fn)
    assert cross == 403, (path, cross)
    if path.startswith("/tni/"):
        assert same_form == 200 and urlenc == 200, "the TNI proxy carries JPEGs: its type is TNI's business"
    else:
        assert same_form == 415 and urlenc == 415, (path, same_form, urlenc)


@pytest.mark.parametrize("path", ROUTES)
def test_the_cli_the_app_and_the_pages_still_get_through(path):
    async def fn(c):
        out = {}
        out["cli"] = (await c.post(path, json={"a": 1})).status                       # urllib: JSON, no Origin
        out["app"] = (await c.post(path, data=b'{"a": 1}',
                                   headers={"Content-Type": "application/json; charset=utf-8"})).status
        out["page"] = (await c.post(path, data=json.dumps({"a": 1}), headers={
            "Content-Type": "application/json", "Origin": f"http://{c.host}:{c.port}"})).status
        out["empty"] = (await c.post(path)).status                                    # no body, no type
        out["get"] = (await c.get(path)).status                                       # never guarded (405 here)
        return out
    out = _run(fn)
    assert out["cli"] == out["app"] == out["page"] == out["empty"] == 200, (path, out)
    assert out["get"] == 405


@pytest.mark.parametrize("origin,known", [
    ("https://laptop.tail1234.ts.net", "public"),               # COMMAND_BRIDGE_PUBLIC_URL
    ("https://laptop.tail1234.ts.net:443", "public"),
    ("https://cb-phone.tail1234.ts.net", "path"),               # a front the server detected for the app
    ("https://evil.example", None),
    ("https://laptop.tail1234.ts.net.evil.example", None),
])
def test_his_phone_browser_through_the_front_gets_through_even_when_the_host_is_rewritten(origin, known,
                                                                                            monkeypatch):
    """mizar on 3a5d445 (vela 14:07): if Tailscale rewrote Host to 127.0.0.1:8765 with no X-Forwarded-Host, every
    POST from his phone browser through the ts.net URL would 403. The configured public front and the fronts the
    server detected for the app are this server's own origins too."""
    from types import SimpleNamespace
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", "https://laptop.tail1234.ts.net")
    state = SimpleNamespace(paths=[{"kind": "tailscale", "url": "https://cb-phone.tail1234.ts.net"},
                                   {"kind": "lan", "url": "http://192.0.2.20:8766"}], hub=None)

    async def go():
        app = web.Application(middlewares=[server._post_guard])
        app["state"] = state

        async def ok(_request):
            return web.json_response({"ok": True})
        app.router.add_post("/lane", ok)
        async with TestClient(TestServer(app)) as c:
            # the front forwarded it as loopback: Host is this server's own, no X-Forwarded-Host
            r = await c.post("/lane", json={"a": 1}, headers={"Origin": origin, "Host": "127.0.0.1:8765"})
            return r.status
    assert asyncio.run(go()) == (200 if known else 403), (origin, known)


def test_the_real_app_installs_the_guard():
    src = inspect.getsource(server.build_app)
    assert "_post_guard" in src and "_lan_gate" in src


@pytest.mark.parametrize("origin", ["https://other.example", "null"])
def test_every_route_of_the_real_app_refuses_a_change_from_another_origin(origin, monkeypatch, tmp_path):
    """The real app's own routes, each of them, so a route added later is held to it too. JSON and an empty body."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    app = server.build_app("main", None)
    app.on_startup.clear()                       # only the routes are asked: nothing of a serve starts
    app.on_shutdown.clear()
    app.on_cleanup.clear()
    routes = sorted({(r.method, r.resource.canonical) for r in app.router.routes()
                     if r.resource is not None and (r.method in server.GUARDED_METHODS or r.method == "*")})
    assert len(routes) > 20 and ("POST", "/canvas/{op}") in routes, routes

    async def go():
        got = {}
        async with TestClient(TestServer(app)) as c:
            for method, path in routes:
                url = re.sub(r"\{[^}]*\}", "x", path) + "?session=made-up"
                for body in ({"json": {"a": 1}}, {}):
                    r = await c.request("POST" if method == "*" else method, url, headers={"Origin": origin}, **body)
                    got[method, path, bool(body)] = (r.status, (await r.json()).get("code"))
        return got
    got = asyncio.run(go())
    assert {k: v for k, v in got.items() if v != (403, "bad_origin")} == {}
    assert not list(tmp_path.rglob("made-up*")), "a refused change makes no session"
