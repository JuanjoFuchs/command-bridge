"""The idle and teardown alerts carry the teardown gate's verdict on the worker's resume point.

JJ, 2026-11-17 15:18:23, after herdr-grid refused atlas's teardown (a 176-line `_status.md`) and nobody knew it:
"how are you going to make sure that the feedback is immediate for both agents?" · 15:19:20, on this alert
saying whether the resume point passes (missing / over 40 / stale): "Yes, that's okay."

The gate is herdr-grid `-Remove`'s: missing, over 40 lines, or last written before the lane's newest fleet
registration. These assert the literal 40 the lead decided, not the constant.
"""
import json
import os
from typing import Any

from command_bridge import alerts, config, fleet, server

T0 = 1_800_000_000.0
LIAISONS = {"magnus": []}
LANES = ["magnus", "atlas"]
TH: dict[str, Any] = {"idle_s": 600.0, "blocked_s": 300.0, "stall_s": 90.0}
CLEAN = {"D:/r/a.md": {"edit": 1, "in_repo": True, "dirty": False}}
DIRTY = {"D:/r/a.md": {"edit": 1, "in_repo": True, "dirty": True}}


# ------------------------------------------------------------------ the verdict (pure)

def test_a_missing_resume_point_fails_the_gate():
    v = alerts.resume_verdict(None, None, T0)
    assert v["ok"] is False and v["problem"] == "missing"


def test_forty_lines_pass_and_forty_one_fail():
    assert alerts.resume_verdict(40, T0 + 5, T0)["ok"] is True
    v = alerts.resume_verdict(41, T0 + 5, T0)
    assert v["ok"] is False and v["problem"] == "too_long" and "41 lines, over 40" in v["why"]


def test_a_resume_point_written_before_this_session_is_stale():
    v = alerts.resume_verdict(12, T0 - 60, T0)
    assert v["ok"] is False and v["problem"] == "stale"
    assert alerts.resume_verdict(12, T0 + 60, T0)["ok"] is True


def test_no_known_session_start_judges_lines_only():
    assert alerts.resume_verdict(12, T0 - 60, None)["ok"] is True


# ------------------------------------------------------------------ the alerts carry it

def _idle_alert(files, resume):
    tr = alerts.Tracker()
    inp = {"atlas": {"state": "idle", "activity": {"files": files}, "pane": "wA:p2", "error": None,
                     **({"resume": resume} if resume is not None else {})}}
    alerts.evaluate(tr, LIAISONS, LANES, inp, T0, **TH)
    out = alerts.evaluate(tr, LIAISONS, LANES, inp, T0 + 601, **TH)
    assert len(out) == 1
    return out[0]


def test_teardown_ready_says_the_resume_point_fails_and_what_to_ask():
    a = _idle_alert(CLEAN, alerts.resume_verdict(176, T0, T0 - 1))
    assert a["kind"] == "teardown_ready"
    assert a["resume"]["problem"] == "too_long"
    assert "176 lines, over 40" in a["text"]
    assert "-Remove refuses" in a["next"] and "brief --lane atlas" in a["next"]
    assert "at most 40 lines" in a["next"]


def test_teardown_ready_with_a_good_resume_point_says_so_and_asks_nothing():
    a = _idle_alert(CLEAN, alerts.resume_verdict(30, T0, T0 - 1))
    assert "resume point ok" in a["text"]
    assert "-Remove refuses" not in a["next"]


def test_worker_idle_carries_the_verdict_too():
    a = _idle_alert(DIRTY, alerts.resume_verdict(None, None, T0))
    assert a["kind"] == "worker_idle"
    assert "no resume point" in a["text"] and "-Remove refuses" in a["next"]


def test_no_verdict_leaves_the_alert_as_it_was():
    a = _idle_alert(CLEAN, None)
    assert "resume" not in a and "resume point" not in a["text"]


def test_a_handed_up_alert_keeps_its_verdict():
    a = _idle_alert(CLEAN, alerts.resume_verdict(None, None, T0))
    moved = alerts.hand_up({"magnus": [a]}, "magnus", {"phoenix": []}, None, ["phoenix", "atlas"], T0 + 700)
    assert moved["phoenix"][0]["resume"]["problem"] == "missing"


# ------------------------------------------------------------------ the server reads it from disk

def _setup(monkeypatch, tmp_path, registered_at, roster=None):
    from command_bridge.canvas import server as canvas_server
    monkeypatch.setattr(canvas_server, "canvas_root", lambda session: tmp_path / f"{session}.canvas")
    monkeypatch.setattr(fleet, "_load_registry", lambda: [{"lane": "atlas", "registered_at": registered_at}])
    path = tmp_path / "roster.json"
    path.write_text(json.dumps(roster or {"agents": {}, "roles": {}}), encoding="utf-8")
    monkeypatch.setattr(config, "roster_path", lambda: str(path))
    lane = tmp_path / "main.canvas" / "atlas"
    lane.mkdir(parents=True)
    return lane / "_status.md"


def test_the_server_reads_the_lanes_status_file_against_its_session_start(monkeypatch, tmp_path):
    st = _setup(monkeypatch, tmp_path, "2026-11-17T15:19:27-05:00")
    st.write_text("x\n" * 41, encoding="utf-8")
    assert server._resume_points(["atlas"], "main")["atlas"]["problem"] == "too_long"
    st.write_text("x\n" * 40, encoding="utf-8")
    start = fleet.lane_session_start(["atlas"])["atlas"]
    os.utime(st, (start - 60, start - 60))
    assert server._resume_points(["atlas"], "main")["atlas"]["problem"] == "stale"
    os.utime(st, (start + 60, start + 60))
    assert server._resume_points(["atlas"], "main")["atlas"]["ok"] is True
    st.unlink()
    assert server._resume_points(["atlas"], "main")["atlas"]["problem"] == "missing"


def test_a_boot_file_role_is_never_asked_for_a_resume_point(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, "2026-11-17T15:19:27-05:00",
           roster={"agents": {"atlas": {"role": "worker"}}, "roles": {"worker": {"boot_file": "x.md"}}})
    assert "atlas" not in server._resume_points(["atlas"], "main")


def test_session_start_is_the_newest_registration():
    reg = [{"lane": "atlas", "registered_at": "2026-11-17T10:00:00-05:00"},
           {"lane": "atlas", "registered_at": "2026-11-17T15:19:27-05:00"},
           {"lane": "other", "registered_at": "2026-11-17T16:00:00-05:00"}]
    got = fleet.lane_session_start(["atlas"], reg)
    assert set(got) == {"atlas"}
    assert got["atlas"] == fleet.dt.datetime.fromisoformat("2026-11-17T15:19:27-05:00").timestamp()
