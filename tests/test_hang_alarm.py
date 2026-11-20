"""The hang alarm: a lane that reads working and makes no progress is reported, once per silence.

JJ, 2026-11-13 17:09-17:10 (via magnus): "Is that something that's systematic or that's on your guide and you have
to remember to do it?" then, to a 15-minute no-progress alarm: "Uh yes. That's for the backlog. For Command Bridge."
Progress is the newest write to the lane's session log or its sub-agents' logs (fleet.last_progress). The evaluator
is pure, so every rule runs on a fake clock; the log reader runs on files in tmp_path.
"""
import json
import os

from command_bridge import alerts, config, fleet, server

T0 = 1_800_000_000.0
HANG, JOB = 900.0, 3600.0
LIAISONS = {"magnus": []}
TEAMS = {"vela": ["procyon", "regulus"]}
LANES = ["magnus", "vela", "procyon", "regulus", "dexter"]
TH = {"idle_s": 99999.0, "blocked_s": 99999.0, "stall_s": 99999.0, "hang_s": HANG, "hang_job_s": JOB}


def _inp(state="working", progress=T0, jobs=0):
    return {"state": state, "pane": "wA:p1", "progress": progress, "jobs": jobs, "activity": None, "error": None}


def _run(tr, inputs, t, liaisons=LIAISONS, teams=TEAMS):
    return [a for a in alerts.evaluate(tr, liaisons, LANES, inputs, t, teams=teams, **TH) if a["kind"] == "lane_hung"]


def test_working_with_no_progress_for_15_min_is_reported_once():
    tr = alerts.Tracker()
    assert _run(tr, {"regulus": _inp()}, T0 + HANG - 1) == []
    [a] = _run(tr, {"regulus": _inp()}, T0 + HANG)
    assert a["lane"] == "regulus" and a["lead"] == "vela" and a["for_s"] == int(HANG)
    assert "hung" in a["text"] and "herdr pane read wA:p1" in a["next"]
    assert _run(tr, {"regulus": _inp()}, T0 + HANG + 600) == [], "once per silence"


def test_progress_ends_the_silence_and_a_new_one_reports_again():
    tr = alerts.Tracker()
    _run(tr, {"regulus": _inp()}, T0 + HANG)
    assert _run(tr, {"regulus": _inp(progress=T0 + HANG + 5)}, T0 + HANG + 10) == []
    [a] = _run(tr, {"regulus": _inp(progress=T0 + HANG + 5)}, T0 + 2 * HANG + 5)
    assert a["for_s"] == int(HANG)


def test_idle_blocked_or_unknown_is_never_hung():
    for word in ("idle", "blocked", "off", "unknown", None):
        tr = alerts.Tracker()
        assert _run(tr, {"regulus": _inp(state=word)}, T0 + 10 * HANG) == [], word


def test_no_log_found_is_never_hung():
    assert _run(alerts.Tracker(), {"regulus": _inp(progress=None)}, T0 + 10 * HANG) == []


def test_a_background_job_of_its_own_holds_it_to_the_hour():
    """A 20-minute test run in the background is quiet by design; a hung job is still a hang (vela)."""
    tr = alerts.Tracker()
    assert _run(tr, {"regulus": _inp(jobs=1)}, T0 + 20 * 60) == []
    [a] = _run(tr, {"regulus": _inp(jobs=1)}, T0 + JOB)
    assert a["jobs"] == 1 and "job" in a["text"]


def test_a_lead_is_watched_and_its_alarm_goes_up_the_tree():
    """Today's alerts are workers only; a hung lead is news too (vela's team lead -> the liaison)."""
    [a] = _run(alerts.Tracker(), {"vela": _inp()}, T0 + HANG)
    assert a["lane"] == "vela" and a["lead"] == "magnus"


def test_a_worker_in_no_team_goes_to_the_liaison():
    [a] = _run(alerts.Tracker(), {"dexter": _inp()}, T0 + HANG)
    assert a["lead"] == "magnus"


def test_the_liaison_itself_has_nobody_above_it():
    assert _run(alerts.Tracker(), {"magnus": _inp()}, T0 + 10 * HANG) == []


def test_liaison_mode_off_reports_nothing_and_forgets_the_silences():
    tr = alerts.Tracker()
    _run(tr, {"regulus": _inp()}, T0 + 1)
    assert tr.hangs == {"regulus": T0}
    assert _run(tr, {"regulus": _inp()}, T0 + 10 * HANG, liaisons={}) == [] and tr.hangs == {}


def test_it_wakes_the_leads_watch_and_survives_the_take_while_still_silent():
    tr = alerts.Tracker()
    [a] = _run(tr, {"regulus": _inp()}, T0 + HANG)
    assert "lane_hung" in alerts.WAKE_KINDS
    assert tr.current(a)
    _run(tr, {"regulus": _inp(progress=T0 + HANG + 1)}, T0 + HANG + 2)
    assert not tr.current(a), "progress since: the alert is stale at take"


def test_without_a_hang_threshold_evaluate_is_as_before():
    out = alerts.evaluate(alerts.Tracker(), LIAISONS, LANES, {"regulus": _inp()}, T0 + 10 * HANG,
                          idle_s=1.0, blocked_s=1.0, stall_s=1.0, teams=TEAMS)
    assert all(a["kind"] != "lane_hung" for a in out)


# ------------------------------------------------------------------ progress: the session log and its sub-agents'


def _log(tmp_path, name="s1"):
    log = tmp_path / f"{name}.jsonl"
    log.write_text("{}\n", encoding="utf-8")
    os.utime(log, (T0, T0))
    return log


def test_progress_is_the_logs_last_write(tmp_path):
    assert fleet.last_progress(str(_log(tmp_path))) == T0


def test_a_sub_agents_write_is_the_lanes_progress(tmp_path):
    log = _log(tmp_path)
    sub = tmp_path / "s1" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-a1.jsonl").write_text("{}\n", encoding="utf-8")
    os.utime(sub / "agent-a1.jsonl", (T0 + 300, T0 + 300))
    (sub / "notes.txt").write_text("x", encoding="utf-8")
    os.utime(sub / "notes.txt", (T0 + 900, T0 + 900))          # not a log
    assert fleet.last_progress(str(log)) == T0 + 300


def test_a_missing_log_has_no_progress(tmp_path):
    assert fleet.last_progress(str(tmp_path / "gone.jsonl")) is None
    assert fleet.last_progress(None) is None


def test_a_lane_reads_its_newest_registration(tmp_path):
    old, new = _log(tmp_path, "old"), _log(tmp_path, "new")
    os.utime(new, (T0 + 50, T0 + 50))
    reg = [{"lane": "vela", "log_path": str(new), "registered_at": "2026-11-13T10:00:00-05:00"},
           {"lane": "vela", "log_path": str(old), "registered_at": "2026-11-12T10:00:00-05:00"},
           {"lane": "other", "log_path": str(old), "registered_at": "2026-11-13T11:00:00-05:00"}]
    assert fleet.lane_progress(["vela"], reg) == {"vela": T0 + 50}


# ------------------------------------------------------------------ the server's inputs


def test_the_inputs_carry_every_lanes_progress_and_jobs_and_read_only_workers_screens(monkeypatch, tmp_path):
    from command_bridge import agent_state
    doc = {"t": 1e12, "agents": [{"lane": "vela", "up": True, "activity": "working", "since": 1, "jobs": [{"t": 1}]},
                                 {"lane": "regulus", "up": True, "activity": "working", "since": 1, "jobs": []}]}
    p = tmp_path / "agents.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(agent_state, "path", lambda: p)
    monkeypatch.setattr(agent_state, "read", lambda file=None, now=None: {"doc": doc})
    monkeypatch.setattr(fleet, "lane_progress", lambda lanes, registry=None: {"vela": 5.0, "regulus": 7.0})
    monkeypatch.setattr(fleet, "herdr_panes", lambda: {"vela": "wA:p1", "regulus": "wA:p2"})
    read = []
    monkeypatch.setattr(fleet, "herdr_pane_tail", lambda pane: read.append(pane) or "fine\n")
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None: {"lanes": {}})
    got = server._liaison_alert_inputs(["regulus"], ["vela", "regulus"])
    assert got["vela"]["progress"] == 5.0 and got["vela"]["jobs"] == 1 and got["vela"]["state"] == "working"
    assert got["regulus"]["progress"] == 7.0 and got["regulus"]["jobs"] == 0
    assert read == ["wA:p2"], "a lead's screen isn't read: the hang alarm needs none"


def test_the_settings_are_registered():
    keys = {s["key"] for s in config.SETTINGS}
    assert {"COMMAND_BRIDGE_LIAISON_HANG_S", "COMMAND_BRIDGE_LIAISON_HANG_JOB_S"} <= keys
    assert config.liaison_hang_s() == 900.0 and config.liaison_hang_job_s() == 3600.0
