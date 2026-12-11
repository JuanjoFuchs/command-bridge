"""TNI spec 002 FR11/FR12 (stage 5): Command Bridge reads what every agent is doing from the gatherer's
agent-state file and derives none of it.

JJ: "I would like Command Bridge to also leverage that agent state file." The file
is a recorded fixture (`tests/fixtures/agent-state.json`, in the gatherer's shape); each test copies it
to a temporary path, so no gatherer, server or process is involved. Expected values are written out
by hand from the fixture, not recomputed the module's way.
"""
import json
import pathlib
import re
import subprocess

import pytest

from command_bridge import agent_state, config

FIXTURE = pathlib.Path(__file__).with_name("fixtures") / "agent-state.json"
T = 1_800_000_000.0
LANES = ["magnus", "kepler", "vela", "deneb", "phoenix", "mira", "ghost"]


def write_fixture(tmp_path, t=T):
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    doc["t"] = t
    p = tmp_path / "agents.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def _no_autostart(monkeypatch):
    monkeypatch.setitem(agent_state.AUTOSTART, "on", False)
    monkeypatch.setitem(agent_state.AUTOSTART, "last", 0.0)


# ------------------------------------------------------------------ the field mapping


def test_each_agent_maps_to_the_views_words():
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rows = agent_state.lane_rows(doc, LANES)
    assert list(rows) == LANES
    assert {n: r["state"] for n, r in rows.items()} == {
        "magnus": "idle", "kepler": "working", "vela": "working", "deneb": "blocked",
        "phoenix": "idle", "mira": "off", "ghost": "unknown"}


def test_idle_carries_whole_seconds_at_the_documents_own_time():
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rows = agent_state.lane_rows(doc, ["magnus", "phoenix", "kepler"])
    assert rows["magnus"]["idle_s"] == 300
    assert rows["phoenix"]["idle_s"] == 312
    assert "idle_s" not in rows["kepler"]


def test_the_files_own_words_ride_along():
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rows = agent_state.lane_rows(doc, ["vela", "phoenix", "magnus", "deneb"])
    assert rows["vela"] == {"state": "working", "activity": "delegating", "since": 1799999950.0, "voice": None}
    assert rows["phoenix"]["voice"] == "held"           # the raised hand: a clip of it held for him
    assert rows["magnus"]["voice"] == "listening"
    assert rows["deneb"]["activity"] == "waiting"


def test_a_lane_the_file_does_not_name_is_unknown_not_guessed():
    assert agent_state.lane_rows({"t": T, "agents": []}, ["kepler"]) == {"kepler": {"state": "unknown"}}


# ------------------------------------------------------------------ reading the file (FR12)


def test_a_fresh_file_reads(tmp_path):
    got = agent_state.read(write_fixture(tmp_path), now=T + 3)
    assert got["doc"]["t"] == T


def test_a_file_older_than_ten_seconds_is_unavailable(tmp_path):
    p = write_fixture(tmp_path)
    assert "doc" in agent_state.read(p, now=T + 9)
    got = agent_state.read(p, now=T + 11)
    assert got["code"] == "agent_state_unavailable" and "11 s old" in got["error"] and got["remedy"]


def test_a_missing_or_broken_file_is_unavailable(tmp_path):
    assert "missing" in agent_state.read(tmp_path / "none.json", now=T)["error"]
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert agent_state.read(bad, now=T)["code"] == "agent_state_unavailable"
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps({"agents": []}), encoding="utf-8")
    assert "unstamped" in agent_state.read(bare, now=T)["error"]


def test_a_refused_open_mid_rename_is_retried(tmp_path, monkeypatch):
    """Windows refuses an open while the gatherer's rename replaces the file (spec 002 stage 1)."""
    p = write_fixture(tmp_path)
    real = pathlib.Path.read_text
    refusals = [PermissionError(13, "in use"), PermissionError(13, "in use")]

    def flaky(self, *a, **k):
        if refusals:
            raise refusals.pop(0)
        return real(self, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", flaky)
    assert "doc" in agent_state.read(p, now=T)


def test_a_file_that_stays_refused_is_unavailable(tmp_path, monkeypatch):
    p = write_fixture(tmp_path)

    def refused(self, *a, **k):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(pathlib.Path, "read_text", refused)
    monkeypatch.setattr(config, "AGENT_STATE_RETRY_S", 0.0)
    assert agent_state.read(p, now=T)["code"] == "agent_state_unavailable"


def test_snapshot_shapes_lanes_or_says_unavailable(tmp_path):
    p = write_fixture(tmp_path, t=T)
    snap = agent_state.snapshot(["kepler"], now=T + 1, file=p)
    assert snap["t"] == T and snap["lanes"]["kepler"]["state"] == "working"
    assert "error" in agent_state.snapshot(["kepler"], now=T + 60, file=p)


# ------------------------------------------------------------------ starting the gatherer (FR12)


class _Popen:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return type("P", (), {"pid": 4242})()


def test_an_unavailable_read_on_a_serve_starts_the_gatherer_once_per_window(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(agent_state, "start_gatherer", lambda now=None: started.append(now))
    agent_state.snapshot(["kepler"], now=T, file=tmp_path / "none.json")
    assert started == []                                  # not a serve: never spawns
    monkeypatch.setitem(agent_state.AUTOSTART, "on", True)
    agent_state.snapshot(["kepler"], now=T, file=tmp_path / "none.json")
    assert started == [T]
    agent_state.snapshot(["kepler"], now=T, file=write_fixture(tmp_path))
    assert started == [T]                                 # fresh: nothing to start


def test_a_serve_restarts_a_gatherer_that_dies_with_nothing_reading(tmp_path, monkeypatch):
    """Found in the AC18 run: CB started 2 s after the gatherer died, saw a still-fresh
    file, and with no page and no alerts nothing looked again. The serve's own check must."""
    import asyncio
    import types

    from command_bridge import server
    p = write_fixture(tmp_path, t=T)
    monkeypatch.setattr(agent_state, "path", lambda: p)
    monkeypatch.setitem(agent_state.AUTOSTART, "on", True)
    ticks = iter(T + 1 + 6 * i for i in range(1000))     # 6 s of the file's life per look: fresh, fresh, stale
    monkeypatch.setattr(agent_state, "time", types.SimpleNamespace(time=lambda: next(ticks), sleep=lambda s: None))
    started = []
    monkeypatch.setattr(agent_state, "start_gatherer", lambda now=None: started.append(now))

    async def run():
        try:
            await asyncio.wait_for(server._agent_state_loop(0.01), timeout=0.5)
        except asyncio.TimeoutError:
            pass
    asyncio.run(run())
    assert started and started[0] is None                 # the first stale look started it


def test_no_test_can_start_the_real_gatherer():
    """A server under test that finds no agent state starts the gatherer. Under the suite that must not be the real
    one: it took 8792 in a gatherer restart gap and TNI was down for 5 minutes."""
    pop = _Popen()
    agent_state.start_gatherer(now=1e12, popen=pop)
    argv, _kw = pop.calls[0]
    assert argv == ["tni-agents-never-started-by-a-test"], argv


def test_start_gatherer_runs_the_configured_command_detached_and_rate_limited(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_AGENTS_CMD", "node D:/tni/dist/agents.js")
    pop = _Popen()
    got = agent_state.start_gatherer(now=1000.0, popen=pop)
    assert got["started"] == 4242
    argv, kw = pop.calls[0]
    assert argv[1:] == ["D:/tni/dist/agents.js"] and re.search(r"node", argv[0], re.I)
    assert kw["stdout"] is subprocess.DEVNULL
    assert agent_state.start_gatherer(now=1000.0 + config.AGENT_STATE_RESTART_S - 1, popen=pop) == {
        "skipped": "started recently"}
    agent_state.start_gatherer(now=1000.0 + config.AGENT_STATE_RESTART_S, popen=pop)
    assert len(pop.calls) == 2


def test_no_gatherer_to_start_is_an_error_with_a_remedy(monkeypatch):
    monkeypatch.setattr(config, "agents_cmd", lambda: "")
    got = agent_state.start_gatherer(now=5000.0, popen=_Popen())
    assert got["code"] == "no_gatherer" and "COMMAND_BRIDGE_AGENTS_CMD" in got["remedy"]


def test_the_setting_defaults_to_the_tni_checkout_then_path(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_AGENTS_CMD", raising=False)
    monkeypatch.setattr(config, "_resolve_env", lambda n: "")
    monkeypatch.setattr(config, "isolated", lambda: False)   # the default on a real serve (a test is isolated)
    monkeypatch.setattr(config.os.path, "isfile", lambda p: p == config.DEFAULT_TNI_AGENTS_JS)
    assert config.agents_cmd() == f"node {config.DEFAULT_TNI_AGENTS_JS}"
    monkeypatch.setattr(config.os.path, "isfile", lambda p: False)
    monkeypatch.setattr(config.shutil, "which", lambda n: "C:/npm/tni-agents.cmd" if n == "tni-agents" else None)
    assert config.agents_cmd() == "tni-agents"
    assert config.agents_argv() == ["C:/npm/tni-agents.cmd"]


def test_the_setting_is_registered():
    assert "COMMAND_BRIDGE_AGENTS_CMD" in {s["key"] for s in config.SETTINGS}


# ------------------------------------------------------------------ AC19: no derivation left


REMOVED = ["herdr_state", "lane_states(", "derive_state", "cached_herdr_status", "herdr_status(",
           "parse_herdr_panes", "_track_work", "work_pending", "bg_work", "in_watch", "last_work_epoch",
           "_is_listener", "_LISTENER", "FLEET_WORK_RECENT_S", "FLEET_PENDING_MAX_S",
           "FLEET_BG_WORK_MAX_S", "HERDR_HOLD_S", "agent_status"]


def test_no_lane_state_derivation_is_left_in_the_package():
    """AC19. The page's old rule ("not in a watch reads thinking") is checked by name too."""
    pkg = pathlib.Path(agent_state.__file__).parent
    hits = []
    for f in list(pkg.rglob("*.py")) + [pkg / "web" / "index.html"]:
        text = f.read_text(encoding="utf-8")
        hits += [f"{f.name}: {n}" for n in REMOVED if n in text]
        if f.name == "index.html" and ': "thinking";\n        }' in text:
            hits.append("index.html: the watch-or-thinking fallback")
    assert hits == []
