"""Spec 034 — home-network mode: bind only the Wi-Fi, and nothing anonymous on it.

In-process: the LAN listener is told apart by the LOCAL address a request was accepted on, so these
fakes carry a transport whose `sockname` is the LAN address or loopback. No server is started.
"""
import asyncio
import json
from typing import Any

import pytest
from aiohttp import web

from command_bridge import lan, pairing, server

PIN = "ab" * 32
LAN = {"ip": "192.168.1.42", "subnet": "192.168.1.0/24", "port": 8765, "url": "https://192.168.1.42:8765",
       "pin": PIN}

# A laptop's adapters as Get-NetAdapter reports them (the addresses made up), the case the rule exists for.
THIS_PC = [
    {"ip": "169.254.10.1", "prefix": 16, "alias": "Local Area Connection* 4", "medium": 0, "status": ""},
    {"ip": "172.18.0.1", "prefix": 20, "alias": "vEthernet (Default Switch)", "medium": 0, "status": "Up"},
    {"ip": "169.254.10.2", "prefix": 16, "alias": "Bluetooth Network Connection", "medium": 10,
     "status": "Disconnected"},
    {"ip": "169.254.10.3", "prefix": 16, "alias": "Tailscale", "medium": 0, "status": "Up"},
    {"ip": "169.254.10.4", "prefix": 16, "alias": "Ethernet", "medium": 14, "status": "Disconnected"},
    {"ip": "192.168.1.42", "prefix": 24, "alias": "Wi-Fi", "medium": 9, "status": "Up"},
    {"ip": "172.30.0.5", "prefix": 24, "alias": "Example VPN", "medium": 0,
     "status": "Up"},
]


def test_only_the_wifi_adapter_is_chosen():                                     # AC1
    got = lan.choose(THIS_PC)
    assert got == {"ip": "192.168.1.42", "prefix": 24, "subnet": "192.168.1.0/24", "alias": "Wi-Fi"}


def test_no_wifi_means_nothing_never_another_adapter():                        # AC1
    without = [a for a in THIS_PC if a["alias"] != "Wi-Fi"]
    assert lan.choose(without) is None
    # Docked on the corporate network: Ethernet up with a private address is still not the Wi-Fi.
    docked = without + [{"ip": "10.20.30.40", "prefix": 24, "alias": "Ethernet", "medium": 14, "status": "Up"}]
    assert lan.choose(docked) is None
    # A Wi-Fi that is down, or on a link-local / public / CGNAT address, is not chosen either.
    for ip, status in (("192.168.1.5", "Disconnected"), ("169.254.1.1", "Up"), ("8.8.8.8", "Up"),
                       ("100.101.1.2", "Up")):
        assert lan.choose([{"ip": ip, "prefix": 24, "alias": "Wi-Fi", "medium": 9, "status": status}]) is None


class _Transport:
    def __init__(self, local):
        self.local = local

    def get_extra_info(self, name):
        return (self.local, 8765) if name == "sockname" else None


class _Req:
    def __init__(self, state, *, local, remote, path="/", headers=None, query=None, cookies=None, lan_cfg=LAN):
        self.app = {"state": state, "lan": lan_cfg, "page_key": "page-key"}
        self.transport = _Transport(local)
        self.remote = remote
        self.path = path
        self.host = f"{local}:8765"
        self.secure = local == LAN["ip"]
        self.headers = headers or {}
        self.query = query or {}
        self.cookies = cookies or {}
        self.method = "GET"            # the gate reads it (a live frame's key opens only a GET)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return tmp_path


async def _ok(request):
    return web.Response(text="served")


def _gate(req) -> Any:
    return asyncio.run(server._lan_gate(req, _ok))


def _json(resp: Any) -> Any:
    return json.loads(resp.body)


def test_nothing_anonymous_on_the_lan(env):                                     # AC2
    state = server.TunnelState("t", token="tok")
    phone = "192.168.1.50"
    assert _gate(_Req(state, local=LAN["ip"], remote=phone)).status == 403
    assert _gate(_Req(state, local=LAN["ip"], remote=phone, path="/ui")).status == 403
    assert _gate(_Req(state, local=LAN["ip"], remote=phone, path="/canvas/status")).status == 403
    assert _gate(_Req(state, local=LAN["ip"], remote=phone, query={"token": "wrong"})).status == 403


def test_the_token_or_a_device_key_is_served_on_the_lan(env):                  # AC2
    state = server.TunnelState("t", token="tok")
    phone = "192.168.1.50"
    with_token = _gate(_Req(state, local=LAN["ip"], remote=phone, query={"token": "tok"}))
    assert with_token.status == 200
    # ...and the page's later requests carry its cookie: a value of this process, never the token.
    asyncio.run(server._page_cookie(_Req(state, local=LAN["ip"], remote=phone, query={"token": "tok"}),   # type: ignore[arg-type]
                                    with_token))
    line = with_token.headers["Set-Cookie"]
    assert line.startswith(f"{server.PAGE_COOKIE}=page-key;") and "HttpOnly" in line and "Secure" in line
    for path in ("/", "/ui", "/canvas", "/events", "/vendor/x.js", "/canvas/file/atlas/a.png"):
        assert _gate(_Req(state, local=LAN["ip"], remote=phone, cookies={server.PAGE_COOKIE: "page-key"},
                          path=path)).status == 200, path
    code, _ = state.pairing.mint()
    key = state.pairing.exchange(code, "pixel")[1]["device_key"]
    assert _gate(_Req(state, local=LAN["ip"], remote=phone, headers={"X-CB-Device": key})).status == 200
    assert _gate(_Req(state, local=LAN["ip"], remote=phone, cookies={"cb_device": key})).status == 200


def test_a_library_opens_on_the_wifi_with_no_key(env):
    """An animated frame's sandboxed page sends no cookie, and the libraries hold nothing of his. A GET under /vendor/
    only, and only from the Wi-Fi's own subnet, whatever a header claims."""
    state = server.TunnelState("t", token="tok")

    def ask(path, remote="192.168.1.50", method="GET", headers=None):
        req = _Req(state, local=LAN["ip"], remote=remote, path=path, headers=headers)
        req.method = method
        return _gate(req).status
    assert ask("/vendor/d3.min.js") == 200
    assert [ask(p) for p in ("/vendor/../events", "/vendor", "/vendorx/a.js", "/ui", "/events")] == [403] * 5
    assert ask("/vendor/d3.min.js", method="POST") == 403
    assert ask("/vendor/d3.min.js", remote="10.0.0.7") == 403
    assert ask("/vendor/d3.min.js", remote="10.0.0.7", headers={"X-Forwarded-For": "192.168.1.50"}) == 403


def test_a_peer_outside_the_wifi_subnet_is_refused_even_with_the_token(env):   # AC2
    state = server.TunnelState("t", token="tok")
    for outsider in ("10.0.0.7", "172.30.0.6", "127.0.0.1"):
        assert _gate(_Req(state, local=LAN["ip"], remote=outsider, query={"token": "tok"})).status == 403


def test_the_page_cookie_opens_a_pages_own_calls_on_the_lan_and_no_more(env):
    state = server.TunnelState("t", token="tok")

    def ask(path, cookie="page-key", remote="192.168.1.50"):
        return _gate(_Req(state, local=LAN["ip"], remote=remote, cookies={server.PAGE_COOKIE: cookie}, path=path)).status
    assert [ask(p) for p in ("/status", "/ws", "/history", "/canvas/status", "/pair/new")] == [403] * 5
    assert ask("/ui", cookie="wrong") == 403 and ask("/ui", remote="10.0.0.7") == 403


def test_no_cookie_is_ever_read_as_the_token(env):
    """A cookie is a page's key at most: one that holds the token opens nothing."""
    state = server.TunnelState("t", token="tok")
    for local, remote in ((LAN["ip"], "192.168.1.50"), ("127.0.0.1", "127.0.0.1")):
        req = _Req(state, local=local, remote=remote, cookies={"cb_token": "tok", server.PAGE_COOKIE: "tok"}, path="/ui")
        assert server._request_token(req) is None   # type: ignore[arg-type]
    assert _gate(_Req(state, local=LAN["ip"], remote="192.168.1.50", cookies={"cb_token": "tok"}, path="/ui")).status == 403


def test_pair_exchange_needs_no_token_but_a_subnet_peer(env):                  # AC2
    state = server.TunnelState("t", token="tok")
    assert _gate(_Req(state, local=LAN["ip"], remote="192.168.1.50", path="/pair/exchange")).status == 200

    class _Ex(_Req):
        async def json(self):
            return {"code": "nope"}

    outsider: Any = _Ex(state, local=LAN["ip"], remote="10.0.0.7", path="/pair/exchange")
    assert asyncio.run(server.handle_pair_exchange(outsider)).status == 403
    insider: Any = _Ex(state, local=LAN["ip"], remote="192.168.1.50", path="/pair/exchange")
    assert asyncio.run(server.handle_pair_exchange(insider)).status == 403   # a bad CODE, not the peer
    assert _json(asyncio.run(server.handle_pair_exchange(insider)))["code"] == "pair_code_invalid"


def test_the_loopback_listener_is_unchanged(env):                              # AC2
    state = server.TunnelState("t", token="tok")
    # The same server with --lan: a loopback request reaches the handler with no token, as before.
    assert _gate(_Req(state, local="127.0.0.1", remote="127.0.0.1")).status == 200
    # And a server without --lan never gates at all.
    assert _gate(_Req(state, local="127.0.0.1", remote="127.0.0.1", lan_cfg=None)).status == 200


def test_the_gate_is_installed_on_the_app(env):
    app = server.build_app("t", token="tok", lan=LAN)
    assert server._lan_gate in app.middlewares
    assert app["lan"] == LAN


class _Mint(_Req):
    def __init__(self, state, body, **kw):
        super().__init__(state, **kw)
        self._body = body
        self.scheme = "http"
        self.host = "192.168.1.42:8765"

    async def json(self):
        return self._body


def test_pairing_carries_the_lan_address(env):                                 # AC3
    state = server.TunnelState("t", token="tok")
    # Minted from the tunnel page: both addresses.
    via_tunnel: Any = _Mint(state, {"base": "https://abc.ngrok-free.app"}, local="127.0.0.1",
                            remote="127.0.0.1", query={"token": "tok"})
    body = _json(asyncio.run(server.handle_pair_new(via_tunnel)))
    assert body["lan"] == LAN["url"] and body["base"] == "https://abc.ngrok-free.app" and body["pin"] == PIN
    assert ("base=https%3A%2F%2Fabc.ngrok-free.app&lan=https%3A%2F%2F192.168.1.42%3A8765"
            f"&pin={PIN}&code=") in body["link"]
    # Minted from the laptop's own page (loopback): no https origin, so the home address and its pin alone.
    on_laptop: Any = _Mint(state, {"base": "http://127.0.0.1:8765"}, local="127.0.0.1",
                           remote="127.0.0.1", query={"token": "tok"})
    body = _json(asyncio.run(server.handle_pair_new(on_laptop)))
    assert body["base"] is None
    assert body["link"].startswith(f"commandbridge://pair?lan=https%3A%2F%2F192.168.1.42%3A8765&pin={PIN}&code=")
    assert "token" not in body["link"]
    # Minted over the home listener itself: the pin it would vouch for is never handed out there.
    over_wifi: Any = _Mint(state, {"base": "https://192.168.1.42:8765"}, local=LAN["ip"],
                           remote="192.168.1.50", query={"token": "tok"})
    body = _json(asyncio.run(server.handle_pair_new(over_wifi)))
    assert body["pin"] is None and body["lan"] is None and "pin=" not in body["link"]


ANDROID = __import__("pathlib").Path(__file__).resolve().parents[1] / "android" / "app"


def test_cleartext_only_to_loopback_and_no_address_is_built_in():              # AC6
    # JJ: "never hard code an address". The config is a fixed file naming loopback only, and nothing in the
    # build reads an address: the home Wi-Fi is https, trusted by the pin of the PC's own certificate.
    import re
    xml = (ANDROID / "src" / "main" / "res" / "xml" / "network_security_config.xml").read_text(encoding="utf-8")
    assert '<base-config cleartextTrafficPermitted="false" />' in xml
    assert re.findall(r"<domain[^>]*>([^<]+)</domain>", xml) == ["localhost", "127.0.0.1", "10.0.2.2"]
    script = (ANDROID / "build.gradle.kts").read_text(encoding="utf-8")
    code = "\n".join(ln for ln in script.splitlines() if not ln.strip().startswith("//"))
    for gone in ("cb.lanHosts", "lanHosts", "local.properties", "network_security_config", "res.srcDir"):
        assert gone not in code, gone
    assert not re.search(r"\b(?:10|172|192)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", script)


def test_links_without_a_lan_are_as_before():
    links = pairing.pair_links("https://a.app", "c")
    assert links["link"] == "commandbridge://pair?base=https%3A%2F%2Fa.app&code=c"
