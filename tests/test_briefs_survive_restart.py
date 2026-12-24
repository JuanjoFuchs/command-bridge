"""A brief or worker alert not yet taken survives a graceful restart, and is delivered once.

vela, 2026-11-09 14:20: "a graceful restart keeps untaken briefs, the same way and same place it keeps
held clips, restored once when the server comes back, so a brief is never delivered twice." The sender
has already been told `queued: true`, so a restart that loses it leaves the sender believing it landed.

The end-to-end tests run a real `serve` subprocess under the test's own COMMAND_BRIDGE_DIR, with no page
and no GPU. The last moments of a shutdown are driven in process, so the race has no timing in it.
"""
import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

from command_bridge import alerts as alerts_mod
from command_bridge import cli, config, server, store
from tests.test_voicecheck import _Req
from tests.test_watch_rides_restart import REPO, SESSION, RealServer, _cb, _free_port, _lane

BRIEF = "[from worker] still waiting for your call"


@pytest.fixture
def real():
    srv = RealServer(_free_port())
    srv.up()
    yield srv
    srv.down()


def _take(lane):
    return cli._request(SESSION, "/briefs/take", {"lane": lane})["context"]


def _queue_brief(lane):
    out = _cb("brief", "--lane", lane, BRIEF)
    assert json.loads(out.stdout).get("queued") is True, out.stdout + out.stderr


def test_a_brief_queued_before_a_restart_reaches_the_watch_exactly_once(real):
    lane = _lane()
    _queue_brief(lane)
    real.restart_stop()
    real.up()
    watch = subprocess.run(
        [sys.executable, "-m", "command_bridge", "watch", "--json", "--lane", lane, "--context", "--background",
         "--since", str(store.last_turn_id(SESSION))],
        cwd=REPO, capture_output=True, text=True, timeout=60)
    result = json.loads(watch.stdout)
    assert [c["text"] for c in result["context"]] == [BRIEF], watch.stdout + watch.stderr
    assert _take(lane) == [], "the brief must not be delivered a second time"


def test_a_plain_stop_loses_an_untaken_brief_as_describe_says(real):
    lane = _lane()
    _queue_brief(lane)
    _cb("stop")
    assert real.proc is not None
    real.proc.wait(timeout=60)
    real.up()
    assert _take(lane) == []


def test_a_crash_loses_an_untaken_brief_as_describe_says(real):
    lane = _lane()
    _queue_brief(lane)
    assert real.proc is not None
    real.proc.kill()
    real.proc.wait(timeout=30)
    real.up()
    assert _take(lane) == []


def _fresh(state_session="dev"):
    fresh = server.TunnelState(state_session, "tok", True)
    asyncio.run(server._restore_held_on_startup({"state": fresh}))
    return fresh


def test_a_restored_brief_is_only_restored_once():
    state = server.TunnelState("dev", "tok", True)
    state.lane_briefs = {"vela": [{"text": BRIEF, "at": "now"}]}
    server._persist_held(state)
    assert _fresh().lane_briefs == {"vela": [{"text": BRIEF, "at": "now"}]}
    assert _fresh().lane_briefs == {}, "the boot after this one must not hand it over again"


def test_a_pending_alert_survives_and_is_still_current_at_take():
    state = server.TunnelState("dev", "tok", True)
    state.alert_tracker.observe("worker", "idle", None, 1000.0)
    alert = {"kind": "worker_idle", "lane": "worker", "lead": "vela", "text": "idle: worker", "_since": 1000.0}
    state.lane_alerts = {"vela": [alert]}
    server._persist_held(state)
    fresh = _fresh()
    assert fresh.lane_alerts == {"vela": [alert]}
    assert isinstance(fresh.alert_tracker, alerts_mod.Tracker)
    assert fresh.alert_tracker.current(alert), "with a fresh tracker the take would drop it as stale"
    assert _fresh().lane_alerts == {}


class _RestartRequest(_Req):
    can_read_body = True


def test_the_last_moments_of_a_shutdown_neither_duplicate_nor_lose_a_brief(monkeypatch):
    """Between the persist and the kill the loop still ran handlers: a take there came back after the
    restart as a second delivery, and a brief queued there vanished after `queued: true`."""
    monkeypatch.setattr(config, "SHUTDOWN_QUIET_S", 0.01)
    killed = []
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    state = server.TunnelState("dev", token=None)
    state.lane_briefs = {"vela": [{"text": "taken in the last moments", "at": "t1"}]}

    def in_the_window(st):
        st.lane_briefs.pop("vela")                              # a watch took it
        st.lane_briefs["vela"] = [{"text": "queued in the last moments", "at": "t2"}]

    monkeypatch.setattr(server, "_end_status_streams", in_the_window)

    async def go():
        await server.handle_shutdown(_RestartRequest(state, {"restart": True}))
        end = time.monotonic() + 15
        while not killed and time.monotonic() < end:
            await asyncio.sleep(0.02)

    asyncio.run(go())
    assert killed, "the shutdown must have gone all the way down"
    assert _fresh().lane_briefs == {"vela": [{"text": "queued in the last moments", "at": "t2"}]}
