"""A worker's screen is read only when it can matter (mizar's post-restart check, vela 2026-11-15 18:02/18:03).

The live server spawned about 51 `herdr pane read --lines 40` in 70 s: spec 058's check read every worker's screen on
every 15 s tick to look for an API error, ~0.7 new processes a second all day, each one something Defender scans
(kepler is chasing Defender spikes). A worker's screen is now read again only when (a) it was never read or its pane
changed, (b) its session log moved since the last read and has been quiet 20 s (once per settled burst: an API error is
itself a log entry, `isApiErrorMessage`, so a fresh error moves the log), (c) the last read is over 5 min old (a net),
or (d) it has no session log (today's every-tick read). A cached error counts only while the log hasn't moved; a stall
found by a quiet read is dated from the log's last write, so worker_stalled still fires 90 s after the agent stopped.

No herdr, no server: every input is stubbed.
"""
from command_bridge import alerts, config, fleet, server

T0 = 1_800_000_000.0


# --- the rule, pure ----------------------------------------------------------------------------------------------

def _due(cached, pane="wA:p1", progress: float | None = T0, now=T0 + 100):
    return server.stall_read_due(cached, pane, progress, now)


def _read(pane="wA:p1", progress=T0, at=T0 + 40, error=None):
    return {"pane": pane, "progress": progress, "read_at": at, "error": error}


def test_the_settings_are_the_approved_ones():
    assert config.STALL_READ_QUIET_S == 20.0 and config.STALL_READ_NET_S == 300.0


def test_never_read_or_a_new_pane_is_read():
    assert _due(None) is True
    assert _due(_read(pane="wA:p9")) is True


def test_an_idle_worker_is_not_read_again_until_the_net():
    assert _due(_read(at=T0 + 40), now=T0 + 100) is False
    assert _due(_read(at=T0 + 40), now=T0 + 40 + 299) is False
    assert _due(_read(at=T0 + 40), now=T0 + 40 + 301) is True


def test_an_active_worker_is_read_once_its_burst_settles():
    cached = _read(progress=T0, at=T0 + 30)
    assert _due(cached, progress=T0 + 90, now=T0 + 100) is False, "its log wrote 10 s ago: still going"
    assert _due(cached, progress=T0 + 90, now=T0 + 111) is True, "quiet 21 s since it moved: settled"


def test_no_session_log_keeps_the_every_tick_read():
    assert _due(_read(), progress=None, now=T0 + 41) is True


def test_a_working_worker_whose_log_is_still_past_the_stall_threshold_is_read_every_tick():
    """mizar on 33587b9 (vela 18:10): Claude Code logs an API error ONCE, when it gives up (this machine's logs: single
    isApiErrorMessage entries minutes apart); the 'Retrying in N s, attempt k/10' banner is screen-only. So a worker
    stuck retrying reads 'working' with a still log, and was only read at the 5 min net. That shape gets a read each
    tick; a working one inside the threshold, or an idle one, does not."""
    stall = config.liaison_stall_s()
    cached = _read(progress=T0, at=T0 + 30)
    assert server.stall_read_due(cached, "wA:p1", T0, T0 + stall + 1, state="working") is True
    assert server.stall_read_due(cached, "wA:p1", T0, T0 + stall - 1, state="working") is False
    assert server.stall_read_due(cached, "wA:p1", T0, T0 + stall + 1, state="idle") is False


# --- through the inputs: a 10-minute fleet, counted ----------------------------------------------------------------

def _progress(monkeypatch, progress_of):
    """Each lane's progress as the server reads it: through `lane_progress_judged` since hang-evidence (983b15a), which
    left these tests patching `lane_progress`, a function the server no longer calls (4 failed; found)."""
    monkeypatch.setattr(fleet, "lane_progress_judged", lambda lanes, registry=None: {
        ln: {"at": t, "log": None, "pane": None, "session": None, "registered_at": None, "registrations": 1}
        for ln, t in progress_of(lanes).items()})


def _fleet(monkeypatch, progress_of, screen_of, panes=None):
    from command_bridge import agent_state
    reads = []
    monkeypatch.setattr(server, "_STALL_READS", {})
    monkeypatch.setattr(agent_state, "snapshot", lambda lanes: {"lanes": {ln: {"state": "idle"} for ln in lanes}})
    monkeypatch.setattr(agent_state, "read", lambda: {"doc": {"agents": []}})
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: {"lanes": {}})
    names = list(panes or {})
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: (dict(panes or {}), None))
    monkeypatch.setattr(fleet, "herdr_panes", lambda: dict(panes or {}))

    def tail(pane, lines=40):
        reads.append(pane)
        return screen_of(pane)
    monkeypatch.setattr(fleet, "herdr_pane_tail", tail)
    return names, reads, progress_of


def test_a_ten_minute_fleet_reads_a_fraction_of_what_it_did(monkeypatch):
    """10 workers: 7 idle the whole time, 3 working in 2-minute bursts with a minute's pause. Every tick used to read
    all 10 (400 reads in 10 min); now an idle one is read about twice, a busy one about once per pause."""
    panes = {f"w{i}": f"wA:p{i}" for i in range(10)}
    now = {"t": T0}

    def progress_of(lanes):
        t = now["t"]
        out = {}
        for i, ln in enumerate(lanes):
            if i < 7:
                out[ln] = T0 - 1000                      # idle: its log last moved long ago
            else:
                phase = (t - T0) % 180
                out[ln] = t if phase < 120 else t - (phase - 120)   # writes for 2 min, then a minute quiet
        return out
    names, reads, _ = _fleet(monkeypatch, progress_of, lambda pane: "all good\n", panes)
    _progress(monkeypatch, progress_of)
    ticks = int(600 / config.LIAISON_ALERT_TICK_S)
    for k in range(ticks):
        now["t"] = T0 + k * config.LIAISON_ALERT_TICK_S
        server._liaison_alert_inputs(names, names, now=now["t"])
    assert ticks * len(names) == 400
    assert len(reads) <= 60, f"{len(reads)} reads in 10 min"


def _one_worker(monkeypatch, log_at, screen):
    panes = {"dexter": "wA:pD"}
    names, reads, _ = _fleet(monkeypatch, None, lambda pane: screen["text"], panes)
    _progress(monkeypatch, lambda lanes: {"dexter": log_at["t"]})
    return names, reads


ERR = "API Error: 500 Internal server error. This is a server-side issue, usually temporary\n"


def test_a_stall_found_by_a_quiet_read_fires_ninety_seconds_after_the_log_stopped(monkeypatch):
    """The error is logged (the log moves at T0), the screen keeps it, the agent never writes again. Whichever read
    finds it, the stall is dated from the log's last write (T0), so worker_stalled comes at T0 + 90 and the screen is
    read once for the whole stall."""
    log_at, screen = {"t": T0}, {"text": "working...\n" + ERR}
    names, reads = _one_worker(monkeypatch, log_at, screen)
    tr = alerts.Tracker()
    fired_at = None
    for k in range(0, 12):
        t = T0 + k * 15.0
        inputs = server._liaison_alert_inputs(names, names, now=t)
        got = alerts.evaluate(tr, {"magnus": []}, ["magnus", "dexter"], inputs, t,
                              idle_s=1e9, blocked_s=1e9, stall_s=90.0)
        if any(a["kind"] == "worker_stalled" for a in got) and fired_at is None:
            fired_at = t
    assert fired_at == T0 + 90, f"fired at T0+{(fired_at or 0) - T0:g}"
    assert len(reads) == 1, "one read for the whole stall: the log never moved again"


def test_a_worker_stuck_retrying_is_reported_at_ninety_seconds_not_at_the_net(monkeypatch):
    """Working, its log last written at T0, its screen clean at the first read; at T0+40 the retry banner appears and
    nothing is logged. It is reported once its log has been still 90 s, dated from T0: not five minutes late."""
    from command_bridge import agent_state
    log_at, screen = {"t": T0}, {"text": "thinking...\n"}
    names, reads = _one_worker(monkeypatch, log_at, screen)
    monkeypatch.setattr(agent_state, "snapshot", lambda lanes: {"lanes": {ln: {"state": "working"} for ln in lanes}})
    tr = alerts.Tracker()
    fired_at = None
    for k in range(0, 25):
        t = T0 + 30 + k * 15.0
        if t >= T0 + 40:
            screen["text"] = "API Error (Connection error.) · Retrying in 8 seconds… (attempt 4/10)\n"
        inputs = server._liaison_alert_inputs(names, names, now=t)
        got = alerts.evaluate(tr, {"magnus": []}, ["magnus", "dexter"], inputs, t,
                              idle_s=1e9, blocked_s=1e9, stall_s=config.liaison_stall_s())
        if fired_at is None and any(a["kind"] == "worker_stalled" for a in got):
            fired_at = t
    assert fired_at is not None and fired_at <= T0 + config.liaison_stall_s() + 15, f"fired at {fired_at}"


def test_a_log_that_moves_clears_the_cached_error_at_once(monkeypatch):
    log_at, screen = {"t": T0}, {"text": ERR}
    names, reads = _one_worker(monkeypatch, log_at, screen)
    first = server._liaison_alert_inputs(names, names, now=T0 + 30)
    assert first["dexter"]["error"] and first["dexter"]["error_since"] == T0
    log_at["t"] = T0 + 40                               # the agent carried on
    screen["text"] = "carrying on\n"
    later = server._liaison_alert_inputs(names, names, now=T0 + 45)
    assert later["dexter"]["error"] is None, "progress since the read: not stalled, before any re-read"
    assert len(reads) == 1


def test_the_tick_reuses_a_fresh_pane_list(monkeypatch):
    from command_bridge import agent_state
    calls = []
    monkeypatch.setattr(server, "_STALL_READS", {})
    monkeypatch.setattr(agent_state, "snapshot", lambda lanes: {"lanes": {}})
    monkeypatch.setattr(agent_state, "read", lambda: {"doc": {"agents": []}})
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: {"lanes": {}})
    _progress(monkeypatch, lambda lanes: {})
    monkeypatch.setattr(fleet, "herdr_pane_tail", lambda pane, lines=40: "")
    monkeypatch.setattr(fleet, "herdr_panes", lambda: calls.append(1) or {"dexter": "wA:pD"})
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"dexter": "wA:pD"}, 5.0))
    assert server._liaison_alert_inputs(["dexter"], ["dexter"], now=T0)["dexter"]["pane"] == "wA:pD"
    assert calls == [], "a list 5 s old is reused"
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"dexter": "wA:pD"}, 40.0))
    server._liaison_alert_inputs(["dexter"], ["dexter"], now=T0)
    assert calls == [], "older than a tick but under PANES_STALE_S: the server's own list still stands"
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"dexter": "wA:pD"}, config.PANES_STALE_S + 1))
    server._liaison_alert_inputs(["dexter"], ["dexter"], now=T0)
    assert calls == [1], "a stale one is refreshed"


# --- the count, live ------------------------------------------------------------------------------------------------

def test_every_herdr_spawn_is_counted_by_subcommand_and_status_shows_it(monkeypatch):
    import subprocess
    import types
    # (a test is an isolated run, which runs no herdr unless the run names one: config.herdr_exe)
    monkeypatch.setenv("COMMAND_BRIDGE_HERDR", "C:/rig/herdr.exe")
    monkeypatch.setattr(fleet.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="{}"))
    monkeypatch.setattr(fleet, "HERDR_CALLS", {"since": T0, "counts": {}})
    fleet._herdr_run(["pane", "read", "wA:p1", "--lines", "40"])
    fleet._herdr_run(["pane", "read", "wA:p2"])
    fleet._herdr_run(["pane", "list"])
    assert fleet.HERDR_CALLS["counts"] == {"pane read": 2, "pane list": 1}
    st = server.TunnelState("t", token=None)
    assert st.snapshot()["herdr_calls"]["counts"] == {"pane read": 2, "pane list": 1}
    assert subprocess is not None
