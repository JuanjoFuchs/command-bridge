"""A rig never reads his real data: on an isolated run the fleet's roots are the scratch settings, never his live ones.

vela, after the probe: an isolated serve (scratch COMMAND_BRIDGE_DIR and home, port 8794) drew
hadar and the rest of his live fleet. Two leaks: the settings file still applied his COMMAND_BRIDGE_FLEET_REGISTRY, and
the gatherer's default URL is his live gatherer. "A test rig never reads his real data, so the fleet activity must take
its roots from the scratch settings (COMMAND_BRIDGE_DIR, home) and an isolated serve must read none of the live repos."

Isolated = COMMAND_BRIDGE_DIR set by the process (never by .env) and away from the real session dir. conftest sets it for
every test, so a test is an isolated run unless it says otherwise. Light: config and fleet only, no server.
"""
import json
import os

import pytest

from command_bridge import agent_state, config, fleet, server


@pytest.fixture
def live_registry(tmp_path, monkeypatch):
    """His live registry, as the settings file would apply it: one pane file of a real-looking lane."""
    reg = tmp_path / "his-live-registry"
    reg.mkdir()
    (reg / "pane.json").write_text(json.dumps({"lane": "hadar", "pane": "w1:p1", "log_path": str(tmp_path / "x.jsonl")}),
                                   encoding="utf-8")
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_REGISTRY", str(reg))
    monkeypatch.setitem(config._LOAD_REPORT, "applied", ["COMMAND_BRIDGE_FLEET_REGISTRY"])   # it came from .env
    return str(reg)


def test_a_test_is_an_isolated_run():
    assert config.isolated()


def test_his_registry_from_the_settings_file_never_reaches_a_scratch_run(live_registry):
    """Mutation: read COMMAND_BRIDGE_FLEET_REGISTRY with `_env` again in `fleet_registry_dir` and this goes red."""
    assert os.path.normcase(config.fleet_registry_dir()) == os.path.normcase(
        os.path.join(config.session_dir(), ".agent-fleet", "panes"))
    assert fleet._load_registry() == []


def test_a_registry_the_process_names_is_still_read(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_REGISTRY", str(tmp_path / "rig-registry"))
    assert config.fleet_registry_dir() == str(tmp_path / "rig-registry")


def test_no_gatherer_unless_the_run_names_one(monkeypatch):
    """Mutation: let `gatherer_url` fall to DEFAULT_GATHERER_URL on an isolated run and this goes red."""
    monkeypatch.delenv("COMMAND_BRIDGE_GATHERER_URL", raising=False)
    monkeypatch.delenv("COMMAND_BRIDGE_FLEET_SOURCE", raising=False)
    assert config.gatherer_url() == "" and config.fleet_source() == "fleet"
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_SOURCE", "gatherer")
    assert config.fleet_source() == "fleet", "asked for a gatherer it has not named: still none"
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", "http://127.0.0.1:9999/")
    assert config.gatherer_url() == "http://127.0.0.1:9999" and config.fleet_source() == "gatherer"


def test_the_agent_state_file_is_the_scratch_dirs_own():
    """Mutation: drop the isolated branch in `agent_state.path` and it reads his home's file."""
    assert os.path.normcase(str(agent_state.path())) == os.path.normcase(
        os.path.join(config.session_dir(), ".agent-state", "agents.json"))


def test_a_scratch_run_never_starts_his_gatherer(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_AGENTS_CMD", raising=False)
    monkeypatch.setattr(config.os.path, "isfile", lambda p: p == config.DEFAULT_TNI_AGENTS_JS)
    assert config.agents_cmd() == "" and config.agents_argv() == []


@pytest.mark.parametrize("name, getter", [("COMMAND_BRIDGE_ROSTER", "roster_path"),
                                          ("COMMAND_BRIDGE_COMPANION_CMD", "companion_cmd")])
def test_his_roster_and_companion_from_the_settings_file_never_reach_a_scratch_run(name, getter, monkeypatch):
    """mizar on ready-first: a scratch serve still took his roster (his agents' names) and
    his companion command (it can start his real TNI). Mutation: read either with `_env` again and this goes red."""
    monkeypatch.setenv(name, "D:/his/live/value")
    monkeypatch.setitem(config._LOAD_REPORT, "applied", [name])           # it came from .env
    assert getattr(config, getter)() == ""
    monkeypatch.setitem(config._LOAD_REPORT, "applied", [])               # the run's own process named it
    assert getattr(config, getter)() == "D:/his/live/value"


def test_a_real_run_still_reads_his_settings(live_registry, monkeypatch):
    """COMMAND_BRIDGE_DIR applied by the settings file is not a scratch run: his registry and gatherer stay."""
    monkeypatch.setitem(config._LOAD_REPORT, "applied", ["COMMAND_BRIDGE_FLEET_REGISTRY", "COMMAND_BRIDGE_DIR"])
    monkeypatch.delenv("COMMAND_BRIDGE_GATHERER_URL", raising=False)
    assert not config.isolated()
    assert config.fleet_registry_dir() == live_registry
    assert config.gatherer_url() == config.DEFAULT_GATHERER_URL


def test_the_real_session_dir_named_by_the_process_is_not_scratch(monkeypatch):
    home = config.home_dir()
    real = os.path.join(home, "sessions") if home else config._default_path("sessions")
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", real)
    assert not config.isolated()


def test_the_activity_an_isolated_serve_sends_has_none_of_his_lanes(live_registry, monkeypatch):
    """End to end through the server's own `_fleet_activity`: the board reads the scratch registry, which is empty."""
    monkeypatch.delenv("COMMAND_BRIDGE_GATHERER_URL", raising=False)
    fleet._CACHE.update(ts=0.0, data=None)
    act = server._fleet_activity("layout")
    assert act["lanes"] == {} and act["source"] == "fleet"


# ---- herdr: his live panes ---------------------------------------------------------------------------------------------
# vela, after procyon's fleet-digest probe on a scratch serve could still call `herdr pane list`
# (herdr installed in two PATH folders; removing one left the other): "an isolated serve (a scratch COMMAND_BRIDGE_DIR)
# never calls herdr unless an explicit setting names one, with a test that the isolated rig cannot reach a real herdr".

def test_an_isolated_run_reaches_no_herdr_even_with_one_on_path(monkeypatch):
    """Mutation: fall through to `shutil.which("herdr")` on an isolated run and this goes red."""
    monkeypatch.delenv("COMMAND_BRIDGE_HERDR", raising=False)
    monkeypatch.setattr(config.shutil, "which", lambda name, *a, **k: "C:/his/bin/herdr.exe" if name == "herdr" else None)
    assert config.herdr_exe() is None


def test_an_isolated_run_never_starts_herdr_and_sees_no_panes(monkeypatch):
    """End to end through fleet's one herdr entry: nothing is spawned, the pane list is empty and a read is None."""
    monkeypatch.delenv("COMMAND_BRIDGE_HERDR", raising=False)
    monkeypatch.setattr(config.shutil, "which", lambda name, *a, **k: "C:/his/bin/herdr.exe" if name == "herdr" else None)
    spawned = []
    monkeypatch.setattr(fleet.subprocess, "run", lambda *a, **k: spawned.append(a) or pytest.fail("herdr spawned"))
    assert fleet._herdr_run(["pane", "list"]) is None
    assert fleet.herdr_panes() == {}
    assert fleet.herdr_pane_tail("w1:p1") is None
    assert spawned == []


def test_this_machines_real_herdr_is_out_of_an_isolated_runs_reach(monkeypatch):
    """No fake PATH: whatever herdr this machine has installed (two of them on his laptop), the rig gets none."""
    monkeypatch.delenv("COMMAND_BRIDGE_HERDR", raising=False)
    assert config.isolated() and config.herdr_exe() is None


def test_a_herdr_the_run_names_is_used(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_HERDR", "D:/rig/fake-herdr.exe")
    assert config.herdr_exe() == "D:/rig/fake-herdr.exe"


def test_a_herdr_from_the_settings_file_never_reaches_an_isolated_run(monkeypatch):
    """Mutation: read COMMAND_BRIDGE_HERDR with `_env` instead of `_live_setting` and this goes red."""
    monkeypatch.setenv("COMMAND_BRIDGE_HERDR", "C:/his/bin/herdr.exe")
    monkeypatch.setitem(config._LOAD_REPORT, "applied", ["COMMAND_BRIDGE_HERDR"])          # it came from .env
    assert config.herdr_exe() is None


def test_a_real_run_still_finds_herdr_on_path(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_HERDR", raising=False)
    monkeypatch.setattr(config, "isolated", lambda: False)
    monkeypatch.setattr(config.shutil, "which", lambda name, *a, **k: "C:/his/bin/herdr.exe" if name == "herdr" else None)
    assert config.herdr_exe() == "C:/his/bin/herdr.exe"
