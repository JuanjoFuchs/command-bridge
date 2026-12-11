"""The `ready` frame never waits for the fleet activity; the activity follows as its own `lane_activity` push.

the measurement (vela, "Send ready at once, fleet activity as its own lane_activity push
when computed; test that a slow activity never holds the ready"): on a cold server the first `ready` reached the page
24.3 s after its socket opened, because `_ready_frame` awaited `_fleet_activity`. Until then the page had no lanes: no
agent card, a 0 px fleet graph (layout.py's twelve solo cases, red).

Light: the real `_ready_frame` and `_push_lane_activity` on a TunnelState, a fake socket, no server started.
"""
import asyncio
import threading
import time

import pytest

from command_bridge import server


class _Ws:
    closed = False

    def __init__(self):
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(server, "_with_fleet_state",
                        lambda st, payload: {**payload, "fleet_state": {"magnus": {"state": "working"}}})
    return server.TunnelState("t", token=None)


def _slow_activity(release: threading.Event):
    def slow(session=None):
        release.wait(10)
        return {"server_epoch": 1.0, "lanes": {"magnus": {"counts": {}}}, "retain_since": None, "source": "fleet"}
    return slow


def test_a_slow_activity_never_holds_the_ready(state, monkeypatch):
    """Mutation: put the `await ... run_in_executor(None, _fleet_activity, ...)` back in `_ready_frame` and this goes red."""
    release = threading.Event()
    monkeypatch.setattr(server, "_fleet_activity", _slow_activity(release))

    async def go():
        task = asyncio.ensure_future(server._ready_frame(state))
        done, _ = await asyncio.wait({task}, timeout=1.0)    # not wait_for: a timeout must not cancel and pass
        release.set()
        return task, done
    t0 = time.monotonic()
    task, done = asyncio.run(go())
    assert task in done, "the ready waited on the fleet activity"
    frame = task.result()
    assert frame["type"] == "ready" and "lane_activity" not in frame, "nothing computed yet: no activity on it"
    assert time.monotonic() - t0 < 5


def test_the_ready_carries_the_last_activity_computed(state):
    state.last_lane_activity = {"type": "lane_activity", "server_epoch": 2.0, "lanes": {"vela": {}},
                                "fleet_state": {"vela": {"state": "idle"}}}
    frame = asyncio.run(server._ready_frame(state))
    assert frame["lane_activity"] == {"server_epoch": 2.0, "lanes": {"vela": {}}, "fleet_state": {"vela": {"state": "idle"}}}


def test_the_push_sends_the_activity_to_that_page_and_remembers_it(state, monkeypatch):
    """Mutation: drop the send in `_push_lane_activity` and this goes red."""
    release = threading.Event()
    release.set()
    monkeypatch.setattr(server, "_fleet_activity", _slow_activity(release))
    ws = _Ws()
    asyncio.run(server._push_lane_activity(state, ws))
    [msg] = ws.sent
    assert msg["type"] == "lane_activity" and msg["lanes"] == {"magnus": {"counts": {}}}
    assert msg["fleet_state"] == {"magnus": {"state": "working"}}
    assert state.last_lane_activity is msg, "the next ready carries it"


def test_a_failed_push_is_said_and_sends_nothing(state, monkeypatch):
    def boom(session=None):
        raise RuntimeError("git went away")
    monkeypatch.setattr(server, "_fleet_activity", boom)
    ws = _Ws()
    asyncio.run(server._push_lane_activity(state, ws))
    assert ws.sent == [] and state.last_lane_activity is None


def test_the_socket_handlers_start_the_push_after_the_ready():
    """Both places that send a ready follow it with the push: the connect and the UI frame's `resync`. Read from the
    source, because driving `handle_ws` needs a socket server (the layout.py solo run covers it end to end)."""
    import inspect
    src = inspect.getsource(server)
    sends = src.count("await ws.send_json(await _ready_frame(state))\n")
    follows = src.count("await ws.send_json(await _ready_frame(state))\n    _start_activity_push(state, ws)") + \
        src.count("await ws.send_json(await _ready_frame(state))\n        _start_activity_push(state, ws)")
    assert sends == 2 and follows == 2
