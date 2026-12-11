"""The hang alarm: a lane that reads working and makes no progress is reported, once per silence.

JJ: "Is that something that's systematic or that's on your guide and you have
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
    monkeypatch.setattr(fleet, "lane_progress_judged", lambda lanes, registry=None: {
        "vela": {"at": 5.0, "log": "v.jsonl", "pane": "wA:p1", "session": "v", "registered_at": "r", "registrations": 1},
        "regulus": {"at": 7.0, "log": "r.jsonl", "pane": "wA:p2", "session": "r", "registered_at": "r",
                    "registrations": 2}})
    monkeypatch.setattr(fleet, "herdr_panes", lambda: {"vela": "wA:p1", "regulus": "wA:p2"})
    read = []
    monkeypatch.setattr(fleet, "herdr_pane_tail", lambda pane: read.append(pane) or "fine\n")
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: {"lanes": {}})
    got = server._liaison_alert_inputs(["regulus"], ["vela", "regulus"])
    assert got["vela"]["progress"] == 5.0 and got["vela"]["jobs"] == 1 and got["vela"]["state"] == "working"
    assert got["regulus"]["progress"] == 7.0 and got["regulus"]["jobs"] == 0
    assert got["regulus"]["judged"] == {"log": "r.jsonl", "pane": "wA:p2", "session": "r", "registered_at": "r",
                                        "registrations": 2, "turn_ended": None, "pane_mid_turn": None,
                                        "progress_from": "mtime", "mtime_at": 7.0, "record_at": None}, \
        "the log it judged by rides with the progress, and what its end said (no such log here: None)"
    assert read == ["wA:p2"], "a lead's screen isn't read: the hang alarm needs none"


# ------------------------------------------------------------------ what it judged by (procyon)
# antares: reported silent for 2.5 h, progress pinned, while its registered log took 1,673 records;
# the stamp named no log, so the cause could not be traced. Every lane_hung now names the log, pane and session.


def test_the_judged_progress_names_the_newest_registrations_log_and_counts_the_others(tmp_path):
    old, new = _log(tmp_path, "old"), _log(tmp_path, "new")
    os.utime(new, (T0 + 50, T0 + 50))
    reg = [{"lane": "vela", "log_path": str(old), "pane": "wA:p1", "session_id": "o",
            "registered_at": "2026-11-12T10:00:00-05:00"},
           {"lane": "vela", "log_path": str(new), "pane": "wA:p9", "session_id": "n",
            "registered_at": "2026-11-13T10:00:00-05:00"},
           {"lane": "other", "log_path": str(old), "registered_at": "2026-11-14T11:00:00-05:00"}]
    assert fleet.lane_progress_judged(["vela"], reg) == {"vela": {
        "at": T0 + 50, "log": str(new), "pane": "wA:p9", "session": "n",
        "registered_at": "2026-11-13T10:00:00-05:00", "registrations": 2}}
    assert fleet.lane_progress(["vela"], reg) == {"vela": T0 + 50}, "the plain progress is unchanged"


def test_a_lane_hung_alert_carries_what_it_judged_by():
    judged = {"log": "a.jsonl", "pane": "wE:pA2", "session": "9a74", "registered_at": "x", "registrations": 2}
    [a] = _run(alerts.Tracker(), {"regulus": {**_inp(), "judged": judged}}, T0 + HANG)
    assert a["judged"] == judged
    assert alerts.public(a)["judged"] == judged, "the lead receives it"


def test_the_liaison_alert_stamp_carries_it_and_other_kinds_stamp_as_before(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: stamps.append((stage, kw)))
    st = server.TunnelState("t", token=None, gate_enabled=False)
    judged = {"log": "a.jsonl", "pane": "wE:pA2", "session": "9a74", "registered_at": "x", "registrations": 1}
    hung = _run(st.alert_tracker, {"regulus": {**_inp(), "judged": judged}}, T0 + HANG)
    server.queue_alerts(st, hung + [{"kind": "worker_idle", "lane": "dexter", "lead": "magnus", "for_s": 600}])
    got = [kw for stage, kw in stamps if stage == "liaison_alert"]
    assert got[0]["kind"] == "lane_hung" and got[0]["judged"] == judged
    assert got[1]["kind"] == "worker_idle" and "judged" not in got[1]


# ------------------------------------------------------------------ idle at its prompt is not hung (magnus)
# rigel, lyra and pollux alarmed at 34-39 min while each sat idle at its prompt with only its background watch running:
# herdr calls a pane with a live background shell working. Each log ended on end_turn then turn_duration, and each
# screen on the done footer. A real hang ends its log mid-turn and still fires.

END = [{"type": "user", "message": {"role": "user", "content": [{"type": "tool_result"}]}},
       {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text"}]}},
       {"type": "system", "subtype": "turn_duration"}]
CALL = {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [{"type": "tool_use"}]}}
RESULT = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result"}]}}
NOISE = [{"type": "attachment"}, {"type": "system", "subtype": "informational"}, {"type": "file-history-snapshot"}]
DONE_SCREEN = ("  My lane watch and inbox watch are still running.\n\n"
               "✻ Churned for 17s · done 4:55 PM · 3 shells still running\n\n"
               "─────────────────────────────────────────\n"
               "  Showing detailed transcript · ctrl+o to toggle · ? for shortcuts   verbose\n")
BUSY_SCREEN = "● Bash(pytest -q)\n  ⎿  Running…\n\n✻ Churning… (2m 3s · ↓ 1.2k tokens · esc to interrupt)\n"


def _records(tmp_path, recs, pad=0):
    log = tmp_path / "s.jsonl"
    log.write_text("x" * pad + "\n" + "".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    return str(log)


def test_a_log_whose_turn_ended_reads_ended_and_one_mid_turn_does_not(tmp_path):
    assert fleet.turn_ended(_records(tmp_path, END)) is True
    assert fleet.turn_ended(_records(tmp_path, END[:2])) is True, "end_turn before its turn_duration is written"
    assert fleet.turn_ended(_records(tmp_path, END + [CALL])) is False, "a call out: mid-turn"
    assert fleet.turn_ended(_records(tmp_path, END + [CALL, RESULT])) is False, "a result the model hasn't answered"
    assert fleet.turn_ended(_records(tmp_path, END + [RESULT])) is False, "a new prompt (a task notice) starts a turn"
    assert fleet.turn_ended(_records(tmp_path, END + NOISE)) is True, "records that aren't the conversation are skipped"
    assert fleet.turn_ended(_records(tmp_path, [CALL] + NOISE)) is False


def test_codex_lifecycle_controls_the_hang_alarm(monkeypatch, tmp_path):
    records = []
    for event, ended in [("task_started", False), ("task_complete", True),
                         ("task_started", False), ("turn_aborted", True)]:
        records.extend([{"type": "event_msg", "payload": {"type": event}},
                        {"type": "event_msg", "payload": {"type": "token_count"}}])
        _inputs_for(monkeypatch, tmp_path, T0, records)
        row = server._liaison_alert_inputs([], ["regulus"], now=T0 + HANG)["regulus"]
        assert row["turn_ended"] is ended
        assert bool(_run(alerts.Tracker(), {"regulus": row}, T0 + HANG)) == (not ended)


def test_a_log_with_no_conversation_record_or_none_at_all_says_nothing(tmp_path):
    assert fleet.turn_ended(_records(tmp_path, NOISE)) is None
    assert fleet.turn_ended(str(tmp_path / "gone.jsonl")) is None and fleet.turn_ended(None) is None


def test_only_the_logs_tail_is_read(tmp_path):
    big = _records(tmp_path, [CALL] + END, pad=200_000)
    assert fleet.turn_ended(big) is True
    # the first window holds only a cut piece of a record: never a guess from the piece; the window widens until the
    # record is whole
    log = tmp_path / "cut.jsonl"
    log.write_text(json.dumps(CALL) + "\n", encoding="utf-8")
    assert fleet.turn_ended(str(log), tail_bytes=20) is False
    assert fleet.turn_ended(str(log)) is False
    # a reply longer than the tail (in 325 real turns, end_turn always came right before turn_duration): the tail holds
    # only turn_duration, which says the turn ended on its own
    ended = _records(tmp_path, END)
    assert fleet.turn_ended(ended, tail_bytes=len(json.dumps(END[-1])) + 2) is True


# found on 75732bb (vela): "a stray user record must not read as mid-turn". The shapes as this machine's logs
# hold them: a slash command at the prompt (/effort), a `!` shell line, and a compaction (manual at the prompt, or the
# automatic one mid-turn, after which the model carries on).
CAVEAT = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "<local-command-caveat>The command "
          "below was run directly in Claude Code, not sent to you as a request</local-command-caveat>"}}
SLASH = [CAVEAT,
         {"type": "user", "message": {"role": "user", "content": "<command-name>/effort</command-name>\n"
                                      "            <command-message>effort</command-message>"}},
         {"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Set effort level to low"
                                      "</local-command-stdout>"}},
         {"type": "system", "subtype": "local_command"}]
SHELL = [{"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "<bash-input>git status"
                                                                   "</bash-input>"}]}},
         {"type": "user", "message": {"role": "user", "content": "<bash-stdout>clean</bash-stdout><bash-stderr>"
                                      "</bash-stderr>"}}]
COMPACT = [{"type": "system", "subtype": "compact_boundary"},
           {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "This session is being "
                                                                  "continued from a previous conversation"}}]
PROMPT = {"type": "user", "message": {"role": "user", "content": "carry on with the card"}}


def test_a_local_command_or_shell_line_at_the_prompt_leaves_the_turn_ended(tmp_path):
    assert fleet.turn_ended(_records(tmp_path, END + SLASH)) is True
    assert fleet.turn_ended(_records(tmp_path, END + SHELL)) is True
    assert fleet.turn_ended(_records(tmp_path, END + [CAVEAT])) is True
    reminder = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "<system-reminder> The user "
                                                            "named the session </system-reminder>"}}
    assert fleet.turn_ended(_records(tmp_path, END + [reminder])) is True, "a meta record with no command tag"


def test_a_compaction_reads_as_what_came_before_it(tmp_path):
    assert fleet.turn_ended(_records(tmp_path, END + SLASH[:3] + COMPACT)) is True, "a /compact at the prompt"
    assert fleet.turn_ended(_records(tmp_path, [CALL, RESULT] + COMPACT)) is False, "compacted mid-turn"


def test_a_real_prompt_after_them_still_starts_a_turn(tmp_path):
    assert fleet.turn_ended(_records(tmp_path, END + SLASH + [PROMPT])) is False
    assert fleet.turn_ended(_records(tmp_path, END + [{"type": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": "what about <command-name> in a sentence?"}]}}])) is False, "a tag inside the words"


def test_the_screen_says_done_running_or_nothing():
    assert fleet.pane_mid_turn(DONE_SCREEN) is False, "rigel's own footer at its idle prompt"
    assert fleet.pane_mid_turn(BUSY_SCREEN) is True
    assert fleet.pane_mid_turn("some output\n> ") is None and fleet.pane_mid_turn(None) is None


def test_idle_at_its_prompt_with_only_a_watch_running_is_not_hung():
    for pane in (False, None):
        tr = alerts.Tracker()
        assert _run(tr, {"regulus": {**_inp(), "turn_ended": True, "pane_mid_turn": pane}}, T0 + 10 * HANG) == [], pane
        assert "regulus" not in tr.hangs


def test_a_real_hang_still_fires():
    """Mid-turn in the log, or ended in the log while the screen shows a turn running, or no log read: the alarm stands."""
    for ended, pane in ((False, None), (True, True), (None, None), (None, False)):
        [a] = _run(alerts.Tracker(), {"regulus": {**_inp(), "turn_ended": ended, "pane_mid_turn": pane}}, T0 + HANG)
        assert a["lane"] == "regulus", (ended, pane)


def _inputs_for(monkeypatch, tmp_path, at, recs):
    from command_bridge import agent_state
    doc = {"t": 1e12, "agents": [{"lane": "regulus", "up": True, "activity": "working", "since": 1, "jobs": []}]}
    monkeypatch.setattr(agent_state, "read", lambda file=None, now=None: {"doc": doc})
    monkeypatch.setattr(agent_state, "snapshot", lambda lanes: {"lanes": {"regulus": {"state": "working"}}})
    log = _records(tmp_path, recs)
    monkeypatch.setattr(fleet, "lane_progress_judged", lambda lanes, registry=None: {
        "regulus": {"at": at, "log": log, "pane": "wA:p2", "session": "r", "registered_at": "r", "registrations": 1}})
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"regulus": "wA:p2"}, 1.0))
    reads = []
    monkeypatch.setattr(fleet, "herdr_pane_tail", lambda pane, lines=40: reads.append((pane, lines)) or DONE_SCREEN)
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: {"lanes": {}})
    return reads


def test_the_inputs_read_the_end_of_the_log_and_then_the_screen_for_a_lane_past_the_limit(monkeypatch, tmp_path):
    reads = _inputs_for(monkeypatch, tmp_path, T0, END)
    row = server._liaison_alert_inputs([], ["regulus"], now=T0 + HANG)["regulus"]
    assert row["turn_ended"] is True and row["pane_mid_turn"] is False
    assert row["judged"]["turn_ended"] is True and row["judged"]["pane_mid_turn"] is False
    assert reads == [("wA:p2", 15)]
    assert _run(alerts.Tracker(), {"regulus": row}, T0 + HANG) == [], "rigel's case, end to end: no alarm"


def test_a_lane_mid_turn_is_not_screen_read_and_one_under_the_limit_reads_nothing(monkeypatch, tmp_path):
    reads = _inputs_for(monkeypatch, tmp_path, T0, END + [CALL])
    row = server._liaison_alert_inputs([], ["regulus"], now=T0 + HANG)["regulus"]
    assert row["turn_ended"] is False and "pane_mid_turn" not in row and reads == []
    reads = _inputs_for(monkeypatch, tmp_path, T0, END)
    row = server._liaison_alert_inputs([], ["regulus"], now=T0 + HANG - 1)["regulus"]
    assert "turn_ended" not in row and reads == []


# ------------------------------------------------------------------ the newest record, not a stale stamp (antares)
# Reported silent 150-167 min with progress pinned at 13:19:43 (4 s after its registration, across a server restart)
# while its one registered log took records seconds before each alert. magnus OK (vela).

PIN = 1_795_000_000.0                       # the pinned stamp (13:19:43 in the case)


def _iso(epoch):
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _working_log(tmp_path, last_at, mtime=PIN):
    """A log mid-turn whose records run to `last_at`, its file stamped `mtime`."""
    log = tmp_path / "antares.jsonl"
    recs = [{**CALL, "timestamp": _iso(last_at - 60)}, {**RESULT, "timestamp": _iso(last_at - 2)},
            {**CALL, "timestamp": _iso(last_at)}, {"type": "custom-title"}]     # (a record with no time is skipped)
    log.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    os.utime(log, (mtime, mtime))
    return str(log)


def test_the_newest_record_time_is_read_and_capped_at_now(tmp_path):
    log = _working_log(tmp_path, PIN + 9000)
    assert fleet.newest_record_at(log, now=PIN + 9011) == PIN + 9000
    assert fleet.newest_record_at(log, now=PIN + 5000) == PIN + 5000, "a clock ahead of now can't hold a silence open"
    assert fleet.newest_record_at(str(tmp_path / "gone.jsonl"), now=PIN) is None
    (tmp_path / "untimed.jsonl").write_text(json.dumps({"type": "mode"}) + "\n", encoding="utf-8")
    assert fleet.newest_record_at(str(tmp_path / "untimed.jsonl"), now=PIN) is None
    # a file-history-snapshot carries its time only nested (this machine's logs): it is skipped, the rest still read
    nested = {"type": "file-history-snapshot", "snapshot": {"timestamp": _iso(PIN + 99)}}
    (tmp_path / "nested.jsonl").write_text(json.dumps({**CALL, "timestamp": _iso(PIN)}) + "\n" + json.dumps(nested)
                                           + "\n", encoding="utf-8")
    assert fleet.newest_record_at(str(tmp_path / "nested.jsonl"), now=PIN + 500) == PIN


def _antares_inputs(monkeypatch, log, at=PIN):
    from command_bridge import agent_state
    doc = {"t": 1e12, "agents": [{"lane": "regulus", "up": True, "activity": "working", "since": 1, "jobs": []}]}
    monkeypatch.setattr(agent_state, "read", lambda file=None, now=None: {"doc": doc})
    monkeypatch.setattr(agent_state, "snapshot", lambda lanes: {"lanes": {"regulus": {"state": "working"}}})
    monkeypatch.setattr(fleet, "lane_progress_judged", lambda lanes, registry=None: {
        "regulus": {"at": at, "log": log, "pane": "wA:p2", "session": "9a74", "registered_at": "r", "registrations": 1}})
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"regulus": "wA:p2"}, 1.0))
    monkeypatch.setattr(fleet, "herdr_pane_tail", lambda pane, lines=40: BUSY_SCREEN)
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: {"lanes": {}})


def test_a_stamp_pinned_while_the_log_takes_records_is_not_a_silence(monkeypatch, tmp_path):
    """antares: the stamp read 8,987 s old, the last record 11 s."""
    now = PIN + 8987
    _antares_inputs(monkeypatch, _working_log(tmp_path, now - 11))
    row = server._liaison_alert_inputs([], ["regulus"], now=now)["regulus"]
    assert row["progress"] == now - 11
    assert row["judged"]["progress_from"] == "record"
    assert row["judged"]["mtime_at"] == PIN and row["judged"]["record_at"] == now - 11
    assert _run(alerts.Tracker(), {"regulus": row}, now) == [], "no alarm: it wrote 11 s ago"


def test_a_log_silent_by_both_clocks_still_fires(monkeypatch, tmp_path):
    now = PIN + 8987
    _antares_inputs(monkeypatch, _working_log(tmp_path, PIN - 5))      # its last record a moment before its stamp
    row = server._liaison_alert_inputs([], ["regulus"], now=now)["regulus"]
    assert row["progress"] == PIN and row["judged"]["progress_from"] == "mtime"
    [a] = _run(alerts.Tracker(), {"regulus": row}, now)
    assert a["for_s"] == 8987 and a["judged"]["record_at"] == PIN - 5


def test_the_records_are_read_only_for_a_lane_past_the_limit(monkeypatch, tmp_path):
    _antares_inputs(monkeypatch, _working_log(tmp_path, PIN + 300))
    read = []
    real = fleet.newest_record_at
    monkeypatch.setattr(fleet, "newest_record_at", lambda log, now, tail_bytes=fleet.TURN_TAIL_BYTES:
                        read.append(log) or real(log, now, tail_bytes))
    row = server._liaison_alert_inputs([], ["regulus"], now=PIN + HANG - 1)["regulus"]
    assert read == [] and "progress_from" not in row["judged"] and row["progress"] == PIN


# ------------------------------------------------------------------ one record bigger than the tail
# A lane whose last record is one big tool result has no whole record in the last 64 KB. Across 60 of this machine's
# logs: 377 records over 64 KB, 31 over 1 MiB, the largest 2.25 MB. The reader widens the window, up to 8 MiB.

def _big(kind, size, at):
    """A record of `kind` padded to about `size` bytes, timed `at`."""
    pad = "x" * size
    if kind == "reply":
        return {"type": "assistant", "timestamp": _iso(at),
                "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": pad}]}}
    return {"type": "user", "timestamp": _iso(at),
            "message": {"role": "user", "content": [{"type": "tool_result", "content": pad}]}}


def _log_of(tmp_path, recs):
    log = tmp_path / "big.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    return str(log)


_REAL_TAIL = fleet._log_tail


def _counting(monkeypatch):
    """Count each window read; a reader that reads the same widened window twice running is stuck, and fails here
    instead of hanging the suite (each new scan starts again at TURN_TAIL_BYTES, so two scans never look stuck)."""
    sizes = []

    def read(log, n=fleet.TURN_TAIL_BYTES):
        stuck = bool(sizes) and sizes[-1] == n > fleet.TURN_TAIL_BYTES
        sizes.append(n)
        assert not stuck, "the capped window read twice running: the reader never stops"
        return _REAL_TAIL(log, n)
    monkeypatch.setattr(fleet, "_log_tail", read)
    return sizes


def test_the_last_window_is_the_cap_itself_never_past_it(tmp_path, monkeypatch):
    """A cap that isn't a doubling of the start: the last read is the cap, not the next doubling."""
    sizes = _counting(monkeypatch)
    log = _log_of(tmp_path, [_big("result", 300_000, PIN)])
    assert fleet._scan_back(log, lambda tail: None, start=65_536, cap=100_000) is None
    assert sizes == [65_536, 100_000]


def test_a_last_record_bigger_than_the_tail_is_read_whole(tmp_path, monkeypatch):
    early = [{**CALL, "timestamp": _iso(PIN)}]
    for size in (100_000, 3_000_000):
        sizes = _counting(monkeypatch)
        log = _log_of(tmp_path, early + [_big("result", size, PIN + 500)])
        assert fleet.newest_record_at(log, now=PIN + 900) == PIN + 500, size
        assert fleet.turn_ended(log) is False, "a result the model hasn't answered: mid-turn"
        assert sizes[0] == fleet.TURN_TAIL_BYTES and len(sizes) > 2, sizes
        log = _log_of(tmp_path, early + [_big("reply", size, PIN + 600)])
        assert fleet.turn_ended(log) is True, "a big end_turn reply: the turn ended"


def test_the_window_stops_at_the_first_read_that_answers(tmp_path, monkeypatch):
    sizes = _counting(monkeypatch)
    log = _log_of(tmp_path, [_big("result", 100_000, PIN + 500)] + END)
    assert fleet.turn_ended(log) is True and sizes == [fleet.TURN_TAIL_BYTES], "small records at the end: one read"
    sizes.clear()
    log = _log_of(tmp_path, [{**CALL, "timestamp": _iso(PIN)}, _big("result", 100_000, PIN + 500)])
    assert fleet.newest_record_at(log, now=PIN + 900) == PIN + 500
    assert sizes == [fleet.TURN_TAIL_BYTES, 2 * fleet.TURN_TAIL_BYTES], "64 KB, then 128 KB holds it whole"


def test_a_record_past_the_cap_reads_nothing_and_the_stamp_stands(tmp_path, monkeypatch):
    sizes = _counting(monkeypatch)
    log = _log_of(tmp_path, [{**CALL, "timestamp": _iso(PIN)}, _big("result", 9 << 20, PIN + 500)])
    assert fleet.newest_record_at(log, now=PIN + 900) is None
    assert fleet.turn_ended(log) is None
    assert max(sizes) == fleet.TURN_TAIL_MAX_BYTES == 8 << 20, "never past the cap"


def test_a_small_log_is_read_once_whatever_it_holds(tmp_path, monkeypatch):
    sizes = _counting(monkeypatch)
    log = _log_of(tmp_path, [{"type": "mode"}])
    assert fleet.newest_record_at(log, now=PIN) is None and fleet.turn_ended(log) is None
    assert sizes == [fleet.TURN_TAIL_BYTES, fleet.TURN_TAIL_BYTES], "the whole file in one read: no widening"


def test_the_settings_are_registered():
    keys = {s["key"] for s in config.SETTINGS}
    assert {"COMMAND_BRIDGE_LIAISON_HANG_S", "COMMAND_BRIDGE_LIAISON_HANG_JOB_S"} <= keys
    assert config.liaison_hang_s() == 900.0 and config.liaison_hang_job_s() == 3600.0
