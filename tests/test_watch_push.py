"""Spec 057: `watch` waits on a server push (`/status/stream`) instead of polling `/status`.

JJ, 2026-10-15 15:32: "the agents would still open a watch command, and either have it wait foreground
or backgrounded. What we're changing is the mechanisms within that watch command, which right now is a
loop, and your change proposes a push from the server." · "Yes, we should definitely do that."

The rest of the suite drives the watch loop with a scripted `/status` and no server, so it runs the
POLLING path (the stream cannot open with no server registered). This module runs a REAL aiohttp
server in-process on an ephemeral port, against a TunnelState of its own and a turn log under
tmp_path, and drives the real `cmd_watch` over the push, asserting each return reason still fires and
that the wait itself makes no `/status` request. No live server is touched.
"""
import asyncio
import json
import threading
import time
import types
import urllib.error
import urllib.request
from typing import Any

import pytest
from aiohttp import web

from command_bridge import cli, server, store

SESSION = "pushtest"
TOKEN = "tok"


class Server:
    """The routes `watch` uses, a real TunnelState, and the status pump, on a background loop."""

    def __init__(self, lanes=("magnus", "vega")):
        self.state = server.TunnelState(SESSION, token=TOKEN, gate_enabled=False)
        self.state.lanes = server.lanes_mod.LaneRegistry(lanes[0])
        for ln in lanes[1:]:
            self.state.lanes.add(ln)
        page: Any = object()
        self.state.clients.add(page)                # a page is connected
        self.port = 0
        self.state.channel_open = True
        self.state.capturing = True
        self.status_requests = 0
        app = web.Application()
        app["state"] = self.state

        async def counted_status(request):
            self.status_requests += 1
            return await server.handle_status(request)
        app.add_routes([
            web.get("/status", counted_status),
            web.get("/status/stream", server.handle_status_stream),
            web.post("/watching", server.handle_watching),
            web.post("/consumed", server.handle_consumed),
            web.post("/brief", server.handle_brief),
            web.post("/briefs/take", server.handle_briefs_take),
            web.post("/idle/fired", server.handle_idle_fired),
        ])
        app.on_startup.append(server._start_status_pump)
        app.on_cleanup.append(server._stop_status_pump)
        self.loop = asyncio.new_event_loop()
        self.runner = web.AppRunner(app, shutdown_timeout=1.0)
        ready = threading.Event()

        def run():
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self.runner.setup())
            site = web.TCPSite(self.runner, "127.0.0.1", 0)
            self.loop.run_until_complete(site.start())
            self.port = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
            ready.set()
            self.loop.run_forever()
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        assert ready.wait(10)
        cli.write_runtime(SESSION, "127.0.0.1", self.port, TOKEN)

    def call(self, fn):
        """Run a state change on the server's own loop, then mark the status changed."""
        def go():
            fn(self.state)
            server.notify_status(self.state)
        self.loop.call_soon_threadsafe(go)

    def stop(self):
        """As `handle_shutdown` does: end the streams, then go down."""
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        self.loop.call_soon_threadsafe(server._end_status_streams, self.state)
        time.sleep(0.1)
        fut = asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop)
        fut.result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
    s = Server()
    yield s
    try:
        s.stop()
    except Exception:
        pass


def _args(lane="magnus", since=None, timeout=4.0, **kw):
    base = {"session": SESSION, "since": since if since is not None else store.last_turn_id(SESSION),
            "force": False, "timeout": timeout, "all_turns": False, "lane": lane}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _bg(args):
    out = {}
    t = threading.Thread(target=lambda: out.update(result=cli.cmd_watch(args)), daemon=True)
    t.start()
    return t, out


def _wait_watching(srv, lane, timeout=5.0):
    """Until the watch is registered AND waiting on its stream, i.e. past its baseline /status, so a
    change made next is a change it can see (made earlier, it would be in the baseline itself)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if lane in srv.state.watching_lanes and srv.state.status_subs:
            time.sleep(0.1)
            return True
        time.sleep(0.05)
    return False


def _speak(srv, text, lane="magnus"):
    srv.call(lambda st: store.append_turn(SESSION, text, 0.0, 1.0, addressed=True, lane=lane,
                                                   stamp_lane=True))


def test_the_stream_sends_the_snapshot_at_once_and_refuses_a_bad_token(srv):
    url = f"http://127.0.0.1:{srv.port}/status/stream?token={TOKEN}"
    with urllib.request.urlopen(url, timeout=5) as r:
        line = b""
        while not line.startswith(b"data:"):
            line = r.readline()
        snap = json.loads(line[5:])
    assert snap["lane"] == "magnus" and "last_turn_id" in snap
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/status/stream?token=nope", timeout=5)


def test_a_turn_ends_the_wait_over_the_push(srv):
    t, out = _bg(_args())
    assert _wait_watching(srv, "magnus")
    before = srv.status_requests
    t0 = time.monotonic()
    _speak(srv, "is the build green")
    t.join(5)
    assert time.monotonic() - t0 < 1.0, "the push must end the wait, not the 4 s ceiling"
    res = out["result"]
    assert res["reason"] == "turns" and [x["text"] for x in res["turns"]] == ["is the build green"]
    assert srv.status_requests - before == 0, "the wait itself must not poll /status"


def test_quiet_returns_at_the_ceiling_without_polling(srv):
    before = srv.status_requests
    res = cli.cmd_watch(_args(timeout=2.0))
    assert res["reason"] == "quiet"
    # The opening guard and baseline read /status (as before); the 2 s wait adds none.
    assert srv.status_requests - before <= 3, srv.status_requests - before


def test_a_mute_keeps_the_wait_and_is_reported(srv):
    t, out = _bg(_args(timeout=1.5))
    assert _wait_watching(srv, "magnus")
    srv.call(lambda st: setattr(st, "muted", True))
    t.join(0.7)
    assert t.is_alive(), "the mute ended the wait"
    t.join(5)
    assert out["result"]["reason"] == "quiet" and out["result"]["changed"].get("muted") is True


def test_a_switch_to_my_lane_is_a_lane_event(srv):
    """vega is off-lane (magnus is live); he switches to vega, which wakes vega's watch."""
    t, out = _bg(_args(lane="vega"))
    assert _wait_watching(srv, "vega")
    srv.call(lambda st: setattr(st.lanes, "current", "vega"))
    t.join(6)
    assert out["result"]["reason"] == "lane" and out["result"]["live_lane"] == "vega"


def test_a_newer_watch_supersedes_the_older_one(srv):
    t1, out1 = _bg(_args())
    assert _wait_watching(srv, "magnus")
    t2, out2 = _bg(_args())
    t1.join(5)
    assert out1["result"]["reason"] == "superseded"
    srv.call(lambda st: None)
    _speak(srv, "for the newer one")
    t2.join(5)
    assert out2["result"]["reason"] == "turns"


def test_context_ends_a_context_watch(srv):
    t, out = _bg(_args(lane="vega", context=True))
    assert _wait_watching(srv, "vega")
    body = json.dumps({"lane": "vega", "text": "atlas finished the eval"}).encode()
    urllib.request.urlopen(urllib.request.Request(
        f"http://127.0.0.1:{srv.port}/brief?token={TOKEN}", data=body,
        headers={"Content-Type": "application/json"}), timeout=5).read()
    t.join(8)
    assert out["result"]["reason"] == "context"


def test_a_restart_mid_wait_is_ridden_until_the_wait_runs_out(srv):
    """The stream ending on a marked restart no longer returns `server_restarting` (JJ, 2026-10-27):
    the watch waits for the server, and only when its own wait runs out with nothing back does it
    return — as `server_down`. The ride across a real restart is tests/test_watch_rides_restart.py."""
    t, out = _bg(_args(timeout=3.0))
    assert _wait_watching(srv, "magnus")
    cli.mark_restarting(SESSION)
    srv.stop()
    t.join(8)
    assert out["result"]["reason"] == "server_down" and out["result"]["finished"] is False
