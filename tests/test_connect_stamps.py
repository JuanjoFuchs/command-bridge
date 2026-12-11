"""A page that goes silent is visible in the log, and a page that comes back reconnects at once (vela 2026-11-18).

JJ (phone app): "you're not focusing that frame. Multiple times this bug has happened" · "only when Command
Bridge has been minimized". The app's page lost its socket when Android cut the minimized app, and the shell reopened
it only `if (running)`, which in the app (the native service owns capture) is false whenever the orb is off. Nothing in
the log could say so: no stamp for a refused socket, a refused change, or which socket said hello. The browser probe
(procyon's scratchpad native_page_probe.py) is the red/green proof of the reconnect; these pin the server stamps and
that the page code no longer gates the reconnect on `running`.

In-process aiohttp apps with the real middleware and handlers; stamps spied. No server process, no browser.
"""
from __future__ import annotations

import asyncio
import json
import pathlib

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import server

WEB = pathlib.Path(server.__file__).parent


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    server._refusal_last.clear()
    return got


def _app(state):
    app = web.Application(middlewares=[server._lan_gate, server._post_guard])
    app["state"] = state
    app["lan"] = None

    async def ok(_request):
        return web.json_response({"ok": True})
    app.router.add_post("/lane", ok)
    app.router.add_get("/ws", server.handle_ws)
    return app


def _run(state, fn):
    async def go():
        async with TestClient(TestServer(_app(state))) as c:
            return await fn(c)
    return asyncio.run(go())


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("main", token=None)


def test_a_refused_change_is_stamped_with_why_and_never_the_body(state, stamps):
    async def fn(c):
        await c.post("/lane", data=b'{"secret": "x"}', headers={"Content-Type": "text/plain"})
        await c.post("/lane", json={"a": 1}, headers={"Origin": "https://evil.example"})
    _run(state, fn)
    refused = [kw for stage, kw in stamps if stage == "post_refused"]
    assert [kw["code"] for kw in refused] == ["unsupported_media_type", "bad_origin"], refused
    assert refused[1]["origin_host"] == "evil.example" and refused[0]["path"] == "/lane"
    assert "secret" not in repr(refused)


def test_a_page_retrying_in_a_loop_is_stamped_once_per_window(state, stamps):
    async def fn(c):
        for _ in range(5):
            await c.post("/lane", data=b"x", headers={"Content-Type": "text/plain"})
    _run(state, fn)
    assert len([1 for stage, _kw in stamps if stage == "post_refused"]) == 1


def test_the_next_stamp_says_how_many_were_held_back(state, stamps):
    """mizar on 913ca71: the docstring promised a count since the last stamp that nothing kept."""
    async def fn(c):
        for _ in range(5):
            await c.post("/lane", data=b"x", headers={"Content-Type": "text/plain"})
        for entry in server._refusal_last.values():
            entry[0] -= server.REFUSAL_STAMP_EVERY_S + 1          # the window has passed
        await c.post("/lane", data=b"x", headers={"Content-Type": "text/plain"})
    _run(state, fn)
    refused = [kw for stage, kw in stamps if stage == "post_refused"]
    assert [kw["suppressed"] for kw in refused] == [0, 4], refused


def test_the_refusal_memory_is_pruned_and_capped(state, stamps):
    """mizar on 913ca71: the path is the client's choice, so the memory must not grow without bound."""
    async def fn(c):
        for i in range(server.REFUSAL_KEYS_MAX + 40):
            await c.post(f"/nope-{i}", data=b"x", headers={"Content-Type": "text/plain"})
    _run(state, fn)
    assert len(server._refusal_last) <= server.REFUSAL_KEYS_MAX
    for entry in server._refusal_last.values():
        entry[0] -= server.REFUSAL_STAMP_EVERY_S + 1
    _run(state, lambda c: c.post("/lane", data=b"x", headers={"Content-Type": "text/plain"}))
    assert len(server._refusal_last) == 1, "stale keys go on the next stamp"


def test_a_refused_socket_is_stamped(state, stamps, monkeypatch):
    monkeypatch.setattr(server, "_check", lambda r, s: (False, "bad token"))

    async def fn(c):
        r = await c.get("/ws")
        return r.status
    assert _run(state, fn) == 403
    [kw] = [kw for stage, kw in stamps if stage == "ws_refused"]
    assert kw["reason"] == "bad token" and kw["path"] == "/ws" and kw["token"] is False


def test_a_refused_lan_request_is_stamped(state, stamps, monkeypatch):
    monkeypatch.setattr(server, "_on_lan", lambda r: True)
    monkeypatch.setattr(server, "_check", lambda r, s: (False, "peer not in allowlist"))

    async def fn(c):
        return (await c.post("/lane", json={"a": 1})).status
    assert _run(state, fn) == 403
    assert [kw["reason"] for stage, kw in stamps if stage == "lan_refused"] == ["peer not in allowlist"]


class _Sock:
    async def send_json(self, _o):
        pass


def test_each_socket_says_hello_once_in_the_log_with_why_it_came_back(state, stamps):
    page, app = _Sock(), _Sock()
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000, "in_app": True,
                                                      "reconnect_why": "resume"}), page))
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 48000}), page))   # again
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000,
                                                      "native": {"protocol": 1, "ops": ["audio"]}}), app))
    hellos = [kw for stage, kw in stamps if stage == "ws_hello"]
    assert len(hellos) == 2, hellos
    assert hellos[0]["client"] == "page" and hellos[0]["in_app"] is True and hellos[0]["reconnect_why"] == "resume"
    assert hellos[1]["client"] == "native" and hellos[1]["reconnect_why"] is None


def test_a_made_up_reconnect_why_is_not_logged(state, stamps):
    """The page's word is checked against the three it can mean: closed, resume, and silent (its own ping found the
    socket dead). Anything else is logged as None, so a page cannot write what it likes into the log."""
    for why in ("silent", "closed", "made-up", "resume"):
        asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 48000,
                                                          "instance": f"i-{why}", "reconnect_why": why}), _Sock()))
    hellos = [kw["reconnect_why"] for stage, kw in stamps if stage == "ws_hello"]
    assert hellos == ["silent", "closed", None, "resume"], hellos


def test_the_shell_reconnects_whatever_running_says_and_at_once_on_return():
    shell = (WEB / "web" / "shell.html").read_text(encoding="utf-8")
    onclose = shell[shell.index("ws.onclose = () => {"):]
    onclose = onclose[:onclose.index("};")]
    assert "if (running) scheduleReconnect" not in onclose and "closedOnPurpose" in onclose
    for event in ('document.addEventListener("visibilitychange", () => reopenIfDead(',
                  'window.addEventListener("pageshow", () => reopenIfDead(',
                  'document.addEventListener("resume", () => reopenIfDead('):
        assert event in shell, event
    assert "reconnect_why: reconnectWhy" in shell
    # mizar on 913ca71: stop() stays stopped (the browser probe drops the socket, stops, and waits out the backoff)
    stop = shell[shell.index("async function stop("):]
    assert "clearTimeout(reconnectTimer)" in stop[:stop.index("try { if (wakeLock)")]
    assert "if (reconnecting || closedOnPurpose) return;" in shell
    opener = shell[shell.index("function openSocket("):shell.index("ws.onopen")]
    assert "closedOnPurpose = false" not in opener, "only his start() clears it"


def test_the_canvas_stream_is_kicked_on_return():
    page = (WEB / "canvas" / "page.py").read_text(encoding="utf-8")
    assert "kick() {" in page and "es.kick()" in page
    assert 'document.addEventListener("resume", () => resumed(true))' in page
