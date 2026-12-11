"""`status --debug` counts the status snapshots built per minute, split by who asked.

py-spy on the idle server put a third of the main thread in TunnelState.snapshot, asked several times a second by the
colony's voice reader over GET /status. This counter is how a poller moving to the status stream shows its drop on the
server itself: `snapshot_calls` {since, per_minute: {caller: n}, total: {caller: n}}. Light: no server started.
"""
import asyncio
import json
import types
from typing import Any

import pytest

from command_bridge import server


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(server, "_SNAPSHOTS", {"since": 1000.0, "recent": {}, "total": {}})


def test_calls_are_counted_per_caller_in_the_last_minute_and_since_start(fresh):
    for t in (1000.0, 1010.0, 1050.0):
        server._note_snapshot("status", now=t)
    server._note_snapshot("pump", now=1055.0)
    got = server._snapshot_calls(now=1065.0)
    assert got["per_minute"] == {"status": 2, "pump": 1}, "1000.0 fell out of the minute"
    assert got["total"] == {"status": 3, "pump": 1} and got["since"] == 1000.0


def test_a_caller_with_nothing_in_the_minute_reads_zero(fresh):
    server._note_snapshot("stream", now=1000.0)
    assert server._snapshot_calls(now=1100.0)["per_minute"] == {"stream": 0}


def test_get_status_counts_as_status(fresh, monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    monkeypatch.setattr(server, "_session_of", lambda request: st)
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    request: Any = types.SimpleNamespace()
    resp: Any = asyncio.run(server.handle_status(request))
    body = json.loads(resp.text)
    assert server._SNAPSHOTS["total"].get("status") == 1
    assert body["snapshot_calls"]["total"]["status"] == 1, "the reply carries the counter, this call included"


def test_the_counter_is_volatile_so_it_never_wakes_a_watch():
    assert "snapshot_calls" in server._STATUS_VOLATILE


def test_every_snapshot_caller_names_itself():
    import inspect
    src = inspect.getsource(server)
    assert "state.snapshot(\"status\")" in src and "st.snapshot(\"pump\")" in src and "state.snapshot(\"stream\")" in src
