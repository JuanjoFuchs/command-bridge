"""Spec 025: a returning watch shows which lanes are working and which are idle.

The liaison (JJ talks only to magnus) missed an agent that had gone idle — JJ spotted it first. `watch
--fleet` puts each other lane's state on every return. Since TNI spec 002 stage 5 that state is the
agent-state file's (`agent_state.py`; its mapping is pinned in tests/test_agent_state.py): the endpoint
is driven in-process against a fixture file (no server, no gatherer), and the CLI wrapper with a
stubbed wait and a stubbed snapshot.
"""
import asyncio
import json
import time
import types
from typing import Any, cast

import pytest

import command_bridge.cli as cli
from command_bridge import agent_state, server
from tests.test_agent_state import write_fixture

NOW = 1_800_000_000.0


# ------------------------------------------------------------------ the watch wrapper


def _args(**kw):
    base = {"session": "s", "since": 5, "lane": "magnus", "fleet": True}
    base.update(kw)
    return types.SimpleNamespace(**base)


SNAP = {"server_epoch": NOW, "lanes": {"magnus": {"state": "working"},
                                         "kepler": {"state": "idle", "idle_s": 312},
                                         "atlas": {"state": "working"}}}


def test_the_snapshot_rides_on_the_return_without_my_own_lane(monkeypatch):
    """AC4."""
    monkeypatch.setattr(cli, "_watch_once", lambda a: {"reason": "turns", "turns": [{"id": 6}]})
    monkeypatch.setattr(cli, "_fleet_snapshot", lambda s: SNAP)
    out = cli.cmd_watch(_args())
    assert out["reason"] == "turns" and out["turns"] == [{"id": 6}]
    assert out["fleet"] == {"kepler": {"state": "idle", "idle_s": 312},
                            "atlas": {"state": "working"}}


def test_without_the_flag_no_field_is_added(monkeypatch):
    """AC1."""
    monkeypatch.setattr(cli, "_watch_once", lambda a: {"reason": "quiet"})
    called = []
    monkeypatch.setattr(cli, "_fleet_snapshot", lambda s: called.append(s) or SNAP)
    monkeypatch.setattr(cli, "_canvas_view", lambda s: None)
    out = cli.cmd_watch(_args(fleet=False))
    assert out == {"reason": "quiet", "canvas_view": None} and not called


def test_an_unreadable_snapshot_reports_why_and_leaves_the_return_alone(monkeypatch):
    """AC5."""
    monkeypatch.setattr(cli, "_watch_once", lambda a: {"reason": "idle", "idle_s": 15.2})
    monkeypatch.setattr(cli, "_fleet_snapshot", lambda s: {"error": "server unreachable (URLError)"})
    monkeypatch.setattr(cli, "_canvas_view", lambda s: None)
    out = cli.cmd_watch(_args())
    assert out == {"reason": "idle", "idle_s": 15.2, "canvas_view": None,
                   "fleet_unavailable": "server unreachable (URLError)"}


def test_the_fetch_never_raises(monkeypatch):
    """AC5: no server registered, or the call blows up, is an error dict — never an exception."""
    monkeypatch.setattr(cli, "read_runtime", lambda s: None)
    assert "error" in cli._fleet_snapshot("s")
    monkeypatch.setattr(cli, "read_runtime", lambda s: {"port": 1, "token": "x"})

    def boom(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)
    assert cli._fleet_snapshot("s")["error"].startswith("server unreachable")


def test_an_idle_rearm_carries_the_flag(monkeypatch, tmp_path):
    """AC7: the self-built re-arm command in an `idle` return keeps `--fleet`."""
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location(
        "_tw_idle", pathlib.Path(__file__).with_name("test_watch_idle.py"))
    assert spec and spec.loader
    tw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tw)
    tw.Fake([tw._status()]).install(monkeypatch)
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
    monkeypatch.setattr(cli, "_fleet_snapshot", lambda s: SNAP)
    out = cli.cmd_watch(tw._args(fleet=True))
    assert out["reason"] == "idle"
    assert "--idle 15 --fleet" in out["next"]
    assert "magnus" not in out["fleet"] and out["fleet"]["kepler"]["state"] == "idle"


def test_describe_documents_the_flag_and_fields(capsys):
    """AC8."""
    assert cli.main(["describe"]) == 0
    text = capsys.readouterr().out
    assert "--fleet" in text and "fleet_unavailable" in text and "idle_s" in text


# ------------------------------------------------------------------ the endpoint


class _Req:
    def __init__(self, state, query=None):
        self.app = {"state": state}
        self.remote = "127.0.0.1"
        self.query = query or {}
        self.headers = {}


@pytest.fixture
def state(monkeypatch, tmp_path):
    """Three lanes, and the recorded agent-state fixture written fresh where the reader looks."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setitem(agent_state.AUTOSTART, "on", False)
    # The reader's clock 1 s after the document: the fixture's times stay exactly as recorded.
    monkeypatch.setattr(agent_state, "time", types.SimpleNamespace(time=lambda: NOW + 1, sleep=time.sleep))
    p = write_fixture(tmp_path, t=NOW)
    monkeypatch.setattr(agent_state, "path", lambda: p)
    st = server.TunnelState("t", token="s3cret")
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("kepler")
    st.lanes.add("deneb")
    return st


def _get(state):
    resp = asyncio.run(server.handle_fleet_state(cast(Any, _Req(state, {"token": "s3cret"}))))
    return resp.status, json.loads(cast(bytes, resp.body).decode())


def test_the_route_is_registered(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    app = server.build_app("t", token=None)
    assert "/fleet/state" in {r.resource.canonical for r in app.router.routes() if r.resource}


def test_the_endpoint_needs_the_token(state):
    """AC6."""
    resp = asyncio.run(server.handle_fleet_state(_Req(state)))
    assert resp.status == 403


def test_the_endpoint_returns_the_files_state_for_each_lane(state):
    """AC6, now from the file: magnus idle 300 s and listening, kepler working, deneb waiting."""
    status, body = _get(state)
    assert status == 200
    assert body["lanes"] == {
        "magnus": {"state": "idle", "activity": "idle", "since": 1799999700.0, "voice": "listening",
                   "idle_s": 300},
        "kepler": {"state": "working", "activity": "working", "since": 1799999990.0, "voice": None},
        "deneb": {"state": "blocked", "activity": "waiting", "since": 1799999880.0, "voice": None}}


def test_the_tunnels_own_observations_do_not_change_the_answer(state):
    """No derivation left: a watch, a reported stage or a speaking clip on CB's side moves nothing."""
    before = _get(state)[1]["lanes"]
    state.watching_lanes.add("kepler")
    state.lane_states["kepler"] = "speaking"
    state.lane_states["deneb"] = "thinking"
    assert _get(state)[1]["lanes"] == before


def test_a_stale_file_is_unavailable_never_derived(state, monkeypatch, tmp_path):
    """FR12: older than 10 s, the endpoint says so (503 + reason), whatever else it could see."""
    p = write_fixture(tmp_path, t=NOW - 10)
    monkeypatch.setattr(agent_state, "path", lambda: p)
    state.watching_lanes.add("kepler")
    status, body = _get(state)
    assert status == 503 and body["code"] == "agent_state_unavailable"
    assert "lanes" not in body and "11 s old" in body["error"]


def test_a_missing_file_is_unavailable(state, monkeypatch, tmp_path):
    monkeypatch.setattr(agent_state, "path", lambda: tmp_path / "nowhere.json")
    status, body = _get(state)
    assert status == 503 and "missing" in body["error"] and body["remedy"]


def test_the_page_gets_the_endpoints_own_answer(state):
    """The cards read `fleet_state` off the activity payload: the same file, so the two cannot differ."""
    payload = {"server_epoch": NOW, "lanes": {}}
    assert server._with_fleet_state(state, payload)["fleet_state"] == _get(state)[1]["lanes"]


def test_the_page_is_told_unavailable_with_no_state_of_its_own(state, monkeypatch, tmp_path):
    monkeypatch.setattr(agent_state, "path", lambda: tmp_path / "nowhere.json")
    out = server._with_fleet_state(state, {"server_epoch": NOW, "lanes": {}})
    assert out["fleet_state"] is None and "unavailable" in out["agent_state_error"]


def test_a_503_reason_reaches_the_watch(monkeypatch):
    """`watch --fleet` reports the file's reason as `fleet_unavailable`, not a bare HTTP code."""
    import io
    import urllib.error
    monkeypatch.setattr(cli, "read_runtime", lambda s: {"port": 1, "token": "x"})
    monkeypatch.setattr(cli, "_url_for", lambda rt, p: "http://127.0.0.1:1" + p)

    def unavailable(*a, **k):
        raise urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(  # type: ignore[arg-type]
            b'{"error": "agent state unavailable: agents.json is 40 s old"}'))
    monkeypatch.setattr(cli.urllib.request, "urlopen", unavailable)
    assert cli._fleet_snapshot("s") == {"error": "agent state unavailable: agents.json is 40 s old"}
