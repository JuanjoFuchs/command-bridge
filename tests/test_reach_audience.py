"""Who can reach the server through its front, said truthfully: `tailnet` only when Tailscale's own answer says so for that
address, `public` for a funnel or a public tunnel, else `unknown`, to be treated as public. Never the milder word on a guess.
Stand-ins only: no Tailscale, no ngrok, no network."""
import asyncio
import time

import pytest

from command_bridge import cli, paths, server

TS = "https://box.tail1234.ts.net"
HERE = "box.tail1234.ts.net:443"
OTHER = "box.tail1234.ts.net:8443"
NGROK = {"via": "ngrok", "public_url": "https://x.ngrok-free.app", "detected": True, "how": "test"}


def web(port=8765, proxy=None):
    return {"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}" if proxy is None else proxy}}}


def beside(proxy):
    """A second address, open to the internet, that leads to `proxy`."""
    return {"Web": {HERE: web(), OTHER: web(proxy=proxy)}, "AllowFunnel": {OTHER: True}}


SERVE = {"TCP": {"443": {"HTTPS": True}}, "Web": {HERE: web()}}


@pytest.mark.parametrize("url, serve, want", [
    (TS, SERVE, "tailnet"),
    (TS + "/", {**SERVE, "AllowFunnel": {HERE: False}}, "tailnet"),
    (TS + ":8443", {"Web": {OTHER: web()}}, "tailnet"),
    (TS, {"Foreground": {"s": SERVE}}, "tailnet"),
    # a funnel on the address, or on another address that leads to the same port
    (TS, {**SERVE, "AllowFunnel": {HERE: True}}, "public"),
    (TS, {**SERVE, "Foreground": {"s": {"AllowFunnel": {HERE: True}}}}, "public"),
    (TS, {**SERVE, "Web": {HERE: web(), OTHER: web()}, "AllowFunnel": {OTHER: True}}, "public"),
    (TS, {**SERVE, "TCP": {"8443": {"TCPForward": "127.0.0.1:8765"}}, "AllowFunnel": {OTHER: True}}, "public"),
    *((TS, beside(p), "public") for p in ("http://localhost:8765/voice", "https+insecure://localhost:8765", "8765",
                                          "http://[::1]:8765/", "localhost:8765")),
    (TS, {**SERVE, "Foreground": {"s": {"Foreground": {"t": {"AllowFunnel": {HERE: True}}}}}}, "public"),
    # a funnel to anything else: what answers there may pass requests on
    *((TS, beside(p), "unknown") for p in ("http://127.0.0.1:9000", "unix:/run/x.sock", "http://127.0.0.1", "", "x:y")),
    ("https://x.ngrok-free.app", None, "public"), ("https://a-b.trycloudflare.com", SERVE, "public"),
    # Tailscale can't be asked, doesn't serve that address, or says something this can't read
    (TS, None, "unknown"), (TS, {}, "unknown"), (TS, [], "unknown"), (TS + ":8443", SERVE, "unknown"),
    (TS, {**SERVE, "AllowFunnel": [HERE]}, "unknown"), (TS, {**SERVE, "AllowFunnel": {OTHER: True}}, "unknown"),
    (TS, {**SERVE, "Foreground": [1]}, "unknown"), ("https://voice.example.com", SERVE, "unknown"),
    ("http://box.tail1234.ts.net", SERVE, "unknown"), ("https://evil.example/box.tail1234.ts.net", SERVE, "unknown"),
])
def test_who_reaches_an_address_is_read_from_tailscale_and_never_guessed(url, serve, want):
    assert paths.audience(url, 8765, serve) == want


def test_with_no_port_any_funnel_elsewhere_leaves_it_unknown():
    assert paths.audience(TS, None, beside("8765")) == "unknown" and paths.audience(TS, None, SERVE) == "tailnet"


@pytest.mark.parametrize("port", [None, 9999])
def test_a_funnel_on_the_address_itself_is_public_whatever_port_it_leads_to(port):
    assert paths.audience(TS, port, {**SERVE, "AllowFunnel": {HERE: True}}) == "public"


def test_only_a_tailnet_address_asks_tailscale(monkeypatch):
    asked = []
    monkeypatch.setattr(paths, "serve_config", lambda: asked.append(1) or SERVE)
    assert paths.front_audience(TS, 8765) == "tailnet" and asked == [1]
    assert paths.front_audience("https://voice.example.com", 8765) == "unknown" and asked == [1]


# ---- status: from the server's own check


@pytest.fixture
def asserted(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", TS)


def _verdict(audience=None, ok=True, url=TS):
    seen = {"url": url, "ok": ok, "at": time.time() - 5, **({"audience": audience} if audience else {})}
    return cli._phone_reachability("127.0.0.1", 8765, front_check=seen)


@pytest.mark.parametrize("audience, reach, word, public", [
    ("tailnet", "tailnet", "your tailnet only", False), ("public", "public", "the public internet", True),
    ("unknown", "unknown", "unknown, treat as the public internet", True),
    (None, "unknown", "unknown, treat as the public internet", True),       # an older server
    ("friends", "unknown", "unknown, treat as the public internet", True)])
def test_status_says_who_the_front_lets_in(asserted, audience, reach, word, public):
    v = _verdict(audience)
    e = v["exposure"]
    assert v["ready"] is True and v["reach"] == reach and e["reachable_from"] == word and e["public"] is public
    assert e["allowlist_effective"] is False and "the token in the URL" in e["gates"]


def test_a_front_not_checked_yet_is_never_called_tailnet_only(asserted):
    v = _verdict("tailnet", url="https://old.ts.net")
    assert v["ready"] is None and v["exposure"]["public"] is True and "treat as" in v["exposure"]["reachable_from"]


def test_an_ngrok_tunnel_to_the_same_port_makes_a_tailnet_address_public(asserted, monkeypatch):
    monkeypatch.setattr(cli, "_ngrok_fronts", lambda port: NGROK)
    v = _verdict("tailnet")
    assert v["reach"] == "public" and v["exposure"]["public_url"] == NGROK["public_url"] and v["url"] == TS
    down = _verdict("tailnet", ok=False)
    assert down["ready"] is True and down["exposure"]["public"] is True and down["url"] == NGROK["public_url"]


def test_the_server_records_who_the_front_lets_in(asserted, monkeypatch):
    got = []
    monkeypatch.setattr(cli, "_front_check", lambda url: True)
    monkeypatch.setattr(paths, "front_audience", lambda url, port: got.append((url, port)) or "tailnet")
    server.FRONT_CHECK.clear()

    async def go():
        task = asyncio.create_task(server._front_loop(60, 8765))
        while not server.FRONT_CHECK:
            await asyncio.sleep(0.01)
        task.cancel()
    asyncio.run(asyncio.wait_for(go(), 10))
    assert server.FRONT_CHECK["audience"] == "tailnet" and got == [(TS, 8765)]
    server.FRONT_CHECK.clear()


# ---- doctor: asked once, live


@pytest.mark.parametrize("audience, start, next_word", [
    ("tailnet", "TAILNET ONLY:", None), ("public", "PUBLICLY REACHABLE:", "PUBLIC:"),
    ("unknown", "TREAT AS PUBLIC:", "TREAT AS PUBLIC:")])
def test_doctor_says_the_same(asserted, monkeypatch, tmp_sessions, audience, start, next_word):
    monkeypatch.setenv("COMMAND_BRIDGE_TOKEN", "chosen")
    cli.write_runtime("main", "127.0.0.1", 8765, "chosen")
    monkeypatch.setattr(cli, "_live_server_on", lambda c: c[0])
    monkeypatch.setattr(cli, "_front_live", lambda url: {"ok": True, "why": None})
    monkeypatch.setattr(paths, "front_audience", lambda url, port: audience)
    check = cli._exposure_checks()[0]
    assert check["detail"].startswith(start) and "COMMAND_BRIDGE_ALLOW_CIDRS" in check["detail"]
    line = cli._exposure_line(check["detail"])
    assert line is None if next_word is None else str(line).startswith(next_word)
    monkeypatch.setattr(cli, "_ngrok_fronts", lambda port: NGROK)
    both = cli._exposure_checks()[0]["detail"]
    assert both.startswith("PUBLICLY REACHABLE:") and TS in both
    assert audience == "public" or NGROK["public_url"] in both, "the milder address must not hide the public one"
