"""A request is answered only under a name this server goes by, before any handler and the voice socket's included.

The names: a loopback name, the address the connection came in on, the name `serve --host` was given, and the fronts
that lead here (the asserted COMMAND_BRIDGE_PUBLIC_URL, every Tailscale serve name, every ngrok tunnel). A front that
appears later is found on its first request, with no restart. The voice socket also asks a browser for its own origin.

The real app on a loopback port of its own, its startup hooks off; the fronts are stubbed. No browser, no real tunnel.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import hostnames, paths, server

TOKEN = "made-up-token"
OTHER = "other.example"
TAILNET = "laptop.tail1234.ts.net"
NGROK = "made-up.ngrok-free.app"
REAL_DETECT_NAMES = getattr(paths, "detect_names", None)     # before any stub
SERVE = {"Web": {f"{TAILNET}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}}}}


# --- the rule, pure ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("host,name", [
    ("127.0.0.1:8765", "127.0.0.1"), ("LocalHost:8765", "localhost"), ("[::1]:8765", "::1"), ("[::1]", "::1"),
    ("Laptop.Tail1234.ts.net", TAILNET), (f"{TAILNET}.", TAILNET), (f"{TAILNET}:443", TAILNET),
    ("", ""), (None, ""), ("[::1", ""), ("a b", ""), ("127.0.0.1:8765, x", ""), ("127.0.0.1:x", ""),
    ("127.0.0.1@other.example", ""), ("other.example/127.0.0.1", ""),
])
def test_the_name_in_a_host_header(host, name):
    assert hostnames.name_of(host) == name


@pytest.mark.parametrize("host,local,ok", [
    ("127.0.0.1:8765", "127.0.0.1", True), ("localhost:8765", "127.0.0.1", True), ("[::1]:8765", "::1", True),
    ("127.0.0.1:9000", "127.0.0.1", True),                       # a port forwarded from elsewhere is the same machine
    ("192.168.1.42:8765", "192.168.1.42", True),                 # the home Wi-Fi listener, by its own address
    ("192.168.1.42:8765", "::ffff:192.168.1.42", True),
    ("192.168.1.43:8765", "192.168.1.42", False),
    ("10.0.2.2:8765", "127.0.0.1", True),                        # the Android emulator's name for this machine
    (TAILNET, "127.0.0.1", True), (f"{TAILNET}:443", "127.0.0.1", True),
    (OTHER, "127.0.0.1", False), (f"{TAILNET}.{OTHER}", "127.0.0.1", False), (f"x.{TAILNET}", "127.0.0.1", False),
    (f"localhost.{OTHER}", "127.0.0.1", False), ("127.0.0.1." + OTHER, "127.0.0.1", False),
    ("", "127.0.0.1", False), (None, "127.0.0.1", False), (OTHER, None, False), ("", "", False), ("", None, False),
])
def test_which_names_are_ours(host, local, ok):
    assert hostnames.accepted(host, local, {TAILNET}) is ok


def test_every_front_that_leads_here_is_a_name_and_no_other():
    serve = {"Web": {**SERVE["Web"],
                     "second.tail1234.ts.net:8443": {"Handlers": {"/x": {"Proxy": "http://127.0.0.1:8765/x"}}},
                     "elsewhere.tail1234.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8811"}}}},
             "Foreground": {"s": {"Web": {"fg.tail1234.ts.net:443": {"Handlers": {"/": {"Proxy": "localhost:8765"}}}}}}}
    ngrok = {"tunnels": [{"public_url": f"https://{NGROK}", "config": {"addr": "http://localhost:8765"}},
                         {"public_url": "https://two.ngrok.app", "config": {"addr": "8765"}},
                         {"public_url": "https://not-here.ngrok.app", "config": {"addr": "http://localhost:3000"}}]}
    assert paths.front_names(8765, ngrok, serve, ["https://bridge.example", "", "not a url"]) == {
        TAILNET, "second.tail1234.ts.net", "fg.tail1234.ts.net", NGROK, "two.ngrok.app", "bridge.example"}


@pytest.mark.parametrize("bad", [None, [], "x", {"Web": []}, {"Web": {"a:1": None}}, {"tunnels": [None, 3]}, {"tunnels": {}}])
def test_a_front_that_answers_oddly_is_no_name_and_no_error(bad):
    assert paths.front_names(8765, bad, bad, []) == set()


# --- the real app ------------------------------------------------------------------------------------------------------

class Fronts:
    """What the machine's tunnels would answer, and how often they were asked."""
    def __init__(self):
        self.names: set[str] = set()
        self.asked = 0
        self.error: Exception | None = None

    def __call__(self, port):
        self.asked += 1
        if self.error:
            raise self.error
        return set(self.names)


@pytest.fixture
def fronts(monkeypatch):
    f = Fronts()
    monkeypatch.setattr(paths, "detect_names", f)
    monkeypatch.delenv("COMMAND_BRIDGE_PUBLIC_URL", raising=False)
    server._refusal_last.clear()
    return f


def _app(port: int | None = 8765, **kw) -> web.Application:
    app = server.build_app("main", TOKEN, **kw)
    for hooks in (app.on_startup, app.on_shutdown, app.on_cleanup):
        hooks.clear()                             # only requests are asked: nothing of a serve starts
    if port is not None:
        app["port"] = port
    return app


def _go(fn, app=None):
    async def go():
        async with TestClient(TestServer(app or _app())) as c:
            return await fn(c)
    return asyncio.run(go())


async def _get(c, path="/health", host=None, **headers):
    r = await c.get(path, headers={**({"Host": host} if host is not None else {}), **headers})
    text = await r.text()
    return r.status, (json.loads(text) if text.startswith("{") else text)


def test_another_name_is_refused_on_every_route_and_reaches_no_handler(fronts):
    app = _app()
    routes = sorted({(r.method, r.resource.canonical) for r in app.router.routes() if r.resource is not None})
    assert len(routes) > 60

    async def fn(c):
        import re
        got = {}
        for method, path in routes:
            if method in ("*", "HEAD"):
                continue
            url = re.sub(r"\{[^}]*\}", "x", path) + f"?token={TOKEN}"
            for origin in ({}, {"Origin": f"http://{OTHER}:8765"}):
                r = await c.request(method, url, headers={"Host": f"{OTHER}:8765", **origin},
                                    **({"json": {}} if method == "POST" else {}))
                body = await r.json()
                got[method, path, bool(origin)] = (r.status, body.get("code"), "remedy" in body)
        r = await c.get("/no-such-route", headers={"Host": OTHER})
        got["unknown path"] = (r.status, (await r.json()).get("code"), True)
        return got
    got = _go(fn, app)
    assert {k: v for k, v in got.items() if v != (403, "unknown_host", True)} == {}


def test_the_refusal_says_how_to_let_a_front_of_his_in(fronts):
    status, body = _go(lambda c: _get(c, host=OTHER))
    assert status == 403 and "COMMAND_BRIDGE_PUBLIC_URL" in body["remedy"]
    assert TOKEN not in json.dumps(body)


def test_a_forwarded_host_never_widens_it(fronts):
    fronts.names = {TAILNET}
    status, body = _go(lambda c: _get(c, host=OTHER, **{"X-Forwarded-Host": TAILNET, "X-Forwarded-For": "127.0.0.1",
                                                        "Forwarded": f"host={TAILNET}"}))
    assert (status, body["code"]) == (403, "unknown_host")


def test_the_refusal_is_in_the_log_with_the_name_it_was_asked_by(fronts, monkeypatch):
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda *a, **k: stamps.append((a, k)))
    _go(lambda c: _get(c, host=OTHER))
    (_, stage), kw = next(s for s in stamps if s[0][1] == "host_refused")
    assert stage == "host_refused" and kw["host"] == OTHER


# --- his ways in --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "LOCALHOST", "[::1]:8765"])
def test_the_page_and_the_cli_on_this_laptop(fronts, host):
    async def fn(c):
        page = await _get(c, "/", host=host)
        status = await _get(c, f"/status?token={TOKEN}", host=host)
        r = await c.post(f"/page/view?token={TOKEN}", json={}, headers={"Host": host, "Origin": f"http://{host}"})
        return page[0], status[0], (await r.json()).get("code")
    page, status, code = _go(fn)
    assert page == status == 200 and code not in ("unknown_host", "bad_origin")
    assert fronts.asked == 0, "a local name never waits on a tunnel"


def test_the_cli_with_no_host_of_its_own_making(fronts):
    assert _go(lambda c: _get(c, f"/status?token={TOKEN}"))[0] == 200          # what urllib sends: 127.0.0.1:<port>


@pytest.mark.parametrize("name", [TAILNET, NGROK])
def test_tailscale_and_ngrok_by_the_name_they_forward(fronts, name):
    fronts.names = {TAILNET, NGROK}

    async def fn(c):
        a = await _get(c, f"/status?token={TOKEN}", host=name, **{"X-Forwarded-For": "100.64.0.9"})
        r = await c.post(f"/page/view?token={TOKEN}", json={}, headers={"Host": name, "Origin": f"https://{name}"})
        return a[0], (await r.json()).get("code")
    status, code = _go(fn)
    assert status == 200 and code not in ("unknown_host", "bad_origin")


def test_a_front_that_rewrites_the_host_to_loopback(fronts):
    got = _go(lambda c: _get(c, f"/status?token={TOKEN}", host="127.0.0.1:8765", **{"X-Forwarded-Host": TAILNET}))
    assert got[0] == 200


def test_the_asserted_public_url_needs_no_detection(fronts, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", "https://bridge.example/")
    assert _go(lambda c: _get(c, host="bridge.example"))[0] == 200
    assert fronts.asked == 0


def test_the_name_serve_was_told_to_listen_on(fronts):
    app = _app()
    app["hosts"].listen("laptop.local")
    assert _go(lambda c: _get(c, host="laptop.local:8765"), app)[0] == 200


def test_the_home_wifi_by_the_address_it_listens_on(fronts):
    """The listener's own address, as the phone app (OkHttp) and its WebView send it, whatever the pin and TLS did."""
    req = SimpleNamespace(
        host="192.168.1.42:8765", headers={"Host": "192.168.1.42:8765"}, app=_app(),
        transport=SimpleNamespace(get_extra_info=lambda k: ("192.168.1.42", 8765) if k == "sockname" else None))

    async def handler(_r):
        return web.Response(text="served")
    ok: web.Response = asyncio.run(server._host_gate(req, handler))
    assert ok.text == "served"


def test_the_tni_tab_through_a_front_reaches_its_own_check(fronts):
    fronts.names = {TAILNET}
    status, body = _go(lambda c: _get(c, "/tni/", host=TAILNET))
    assert (status, body["code"]) == (403, "tni_auth"), "the host is ours; the tab's own token rule answers"


# --- a front that comes later, and one that blinks ----------------------------------------------------------------------

def test_a_front_that_appears_later_is_let_in_on_its_first_request(fronts):
    async def fn(c):
        before = (await _get(c, host=NGROK))[0]
        fronts.names = {NGROK}
        c.server.app["hosts"].asked_at -= hostnames.ASK_EVERY_S       # the time between two looks has passed
        return before, (await _get(c, host=NGROK))[0]
    assert _go(fn) == (403, 200)


def test_a_public_url_set_while_serving_needs_no_restart(fronts, monkeypatch, tmp_path):
    env = tmp_path / "settings.env"
    monkeypatch.setenv("COMMAND_BRIDGE_ENV_FILE", str(env))
    env.write_text("COMMAND_BRIDGE_PUBLIC_URL=https://bridge.example\n", encoding="utf-8")
    monkeypatch.setattr(paths, "detect_names", REAL_DETECT_NAMES)
    monkeypatch.setattr(paths, "_ngrok_json", lambda: None)
    monkeypatch.setattr(paths, "serve_config", lambda: None)
    assert _go(lambda c: _get(c, host="bridge.example"))[0] == 200


def test_a_known_front_stays_when_a_later_look_finds_nothing(fronts):
    fronts.names = {TAILNET}

    async def fn(c):
        first = (await _get(c, host=TAILNET))[0]
        fronts.names = set()
        c.server.app["hosts"].asked_at -= hostnames.ASK_EVERY_S
        other = (await _get(c, host=OTHER))[0]                       # makes it look again, and find nothing
        fronts.error = OSError("no answer")
        c.server.app["hosts"].asked_at -= hostnames.ASK_EVERY_S
        broken = (await _get(c, host=OTHER))[0]
        return first, other, broken, (await _get(c, host=TAILNET))[0]
    assert _go(fn) == (200, 403, 403, 200)


def test_the_periodic_look_teaches_the_gate_its_names(fronts):
    app = _app()
    app["hosts"].learn_paths([{"kind": "tailscale", "url": f"https://{TAILNET}"}, {"kind": "lan", "url": "x"}, {}])
    assert _go(lambda c: _get(c, host=TAILNET), app)[0] == 200
    assert fronts.asked == 0


def test_many_requests_by_unknown_names_ask_the_tunnels_once(fronts):
    async def fn(c):
        return await asyncio.gather(*[_get(c, host=f"n{i}.example") for i in range(20)])
    assert {s for s, _ in _go(fn)} == {403}
    assert fronts.asked == 1


def test_until_a_front_is_found_it_looks_again_sooner(fronts):
    """At boot Tailscale answers after the server does: his first try must not cost him the full wait."""
    async def fn(c):
        async def after(seconds, name):
            c.server.app["hosts"].asked_at -= seconds
            return (await _get(c, host=name))[0]
        got = [(await _get(c, host=TAILNET))[0]]
        fronts.names = {TAILNET}
        got.append(await after(hostnames.ASK_FIRST_S, TAILNET))
        fronts.names = {TAILNET, NGROK}
        got.append(await after(hostnames.ASK_FIRST_S, NGROK))        # one is known now: the longer wait holds
        got.append(await after(hostnames.ASK_EVERY_S, NGROK))
        return got
    assert _go(fn) == [403, 200, 403, 200]
    assert hostnames.ASK_FIRST_S <= 1


def test_unknown_names_one_after_another_ask_the_tunnels_once_in_a_while(fronts):
    async def fn(c):
        return [(await _get(c, host=f"n{i}.example"))[0] for i in range(5)]
    assert _go(fn) == [403] * 5
    assert fronts.asked == 1


def test_a_request_that_gives_up_does_not_end_the_look_for_the_others(fronts, monkeypatch):
    fronts.names = {TAILNET}
    slow = paths.detect_names

    def look(port):
        import time
        time.sleep(0.3)
        return slow(port)
    monkeypatch.setattr(paths, "detect_names", look)

    async def fn():
        hosts = hostnames.Hosts()
        first = asyncio.create_task(hosts.ask(8765))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(hosts.ask(8765))
        await asyncio.sleep(0.05)
        first.cancel()
        await second
        return hosts.known()
    assert TAILNET in asyncio.run(fn())


def test_serve_teaches_the_gate_the_name_it_was_given_and_what_its_own_look_finds(fronts, monkeypatch):
    """The two places a real serve hands names over: `run` with its --host, and the path look it repeats."""
    class Stop(BaseException):
        pass
    made = []
    build = server.build_app
    monkeypatch.setattr(server, "build_app", lambda *a, **k: made.append(build(*a, **k)) or made[-1])
    monkeypatch.setattr(server, "_runtime_record", lambda *a: (_ for _ in ()).throw(Stop()))    # before a model loads
    with pytest.raises(Stop):
        server.run(host="laptop.local", port=8765, token=TOKEN)
    app = made[0]
    assert "laptop.local" in app["hosts"].known()

    monkeypatch.setattr(paths, "detect", lambda *a: [{"kind": "tailscale", "url": f"https://{TAILNET}"}])

    async def look_once():
        task = asyncio.create_task(server._refresh_paths(app))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if app["state"].paths:
                break
        task.cancel()
    asyncio.run(look_once())
    assert TAILNET in app["hosts"].known()


# --- the voice socket --------------------------------------------------------------------------------------------------

async def _ws(c, **headers):
    try:
        async with c.ws_connect(f"/ws?token={TOKEN}", headers=headers) as ws:
            first = await asyncio.wait_for(ws.receive_json(), 5)
            return first["type"]
    except aiohttp.WSServerHandshakeError as exc:
        return exc.status


@pytest.mark.parametrize("headers,opens", [
    ({}, True),                                                                      # the phone app: no Origin
    ({"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}, True),           # the page on this laptop
    ({"Host": "[::1]:8765", "Origin": "http://[::1]:8765"}, True),
    ({"Host": TAILNET, "Origin": f"https://{TAILNET}"}, True),                       # the page through a front
    ({"Host": "127.0.0.1:8765", "Origin": f"https://{TAILNET}"}, True),              # one that rewrites the Host
    ({"Host": "127.0.0.1:8765", "Origin": f"https://{OTHER}"}, False),
    ({"Host": "127.0.0.1:8765", "Origin": "null"}, False),
    ({"Host": f"{OTHER}:8765", "Origin": f"http://{OTHER}:8765"}, False),
    ({"Host": f"{OTHER}:8765"}, False),
])
def test_the_voice_socket_opens_for_our_pages_and_the_app_only(fronts, headers, opens):
    fronts.names = {TAILNET}
    app = _app()
    app["state"].paths = [{"kind": "tailscale", "url": f"https://{TAILNET}"}]
    assert _go(lambda c: _ws(c, **headers), app) == ("ready" if opens else 403)
