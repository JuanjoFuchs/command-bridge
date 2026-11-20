"""Command Bridge reads what every agent is doing from an optional agent-state file and derives none of it.

JJ, 2026-11-03 10:51: "I would like Command Bridge to also leverage that agent state file." The file
is a fixture (`tests/fixtures/agent-state.json`, in the documented format); each test copies it
to a temporary path, so no server or process is involved. Expected values are written out
by hand from the fixture, not recomputed the module's way.
"""
import json
import pathlib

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
    """Windows refuses an open while the writer's rename replaces the file."""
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


def test_the_file_is_a_setting_with_a_default(monkeypatch, tmp_path):
    assert "COMMAND_BRIDGE_AGENT_STATE_FILE" in {s["key"] for s in config.SETTINGS}
    monkeypatch.delenv("COMMAND_BRIDGE_AGENT_STATE_FILE", raising=False)
    assert agent_state.path() == pathlib.Path.home() / ".agent-state" / "agents.json"
    p = write_fixture(tmp_path)
    monkeypatch.setenv("COMMAND_BRIDGE_AGENT_STATE_FILE", str(p))
    assert agent_state.path() == p
    assert agent_state.snapshot(["kepler"], now=T + 1)["lanes"]["kepler"]["state"] == "working"


def test_no_file_says_how_to_provide_one(tmp_path):
    got = agent_state.read(tmp_path / "none.json", now=T)
    assert "COMMAND_BRIDGE_AGENT_STATE_FILE" in got["remedy"]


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
