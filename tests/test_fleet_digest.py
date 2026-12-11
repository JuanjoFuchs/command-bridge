"""Spec 068: the fleet digest, on made-up lanes, asks and 058 tracker state (no server, no herdr, no notes)."""
from __future__ import annotations

import json
import sys

import pytest

from command_bridge import alerts, config, server
from command_bridge import fleet_digest as fd

NOW = 1_800_000_000.0
TH = {"idle_s": 600.0, "blocked_s": 300.0, "stall_s": 90.0, "unasked_s": 1800.0, "renag_n": 2}
LIAISONS = {"magnus": []}
TEAMS = {"vela": ["procyon", "mizar"]}
LANES = ["magnus", "vela", "procyon", "mizar", "deneb"]


def ask(owner: str, state: str = "todo", task: str = "a thing", asked: str = "2026-12-01 09:00", key: str = "k") -> dict:
    return {"owner": owner, "state": state, "task": task, "asked": asked, "key": key}


def tracker(**eps) -> alerts.Tracker:
    """{lane: (state, minutes in it)} as 058's tracker holds them."""
    t = alerts.Tracker()
    for lane, (state, mins) in eps.items():
        t.episodes[lane] = (state, NOW - mins * 60)
    return t


def inputs(**states) -> dict:
    return {lane: {"state": st, "jobs": 0} for lane, st in states.items()}


def run(t, inp, asks, prev=None, why=None, lanes=LANES, live: set[str] | frozenset[str] | None = frozenset(LANES)):
    return fd.digest(lanes, inp, t, asks, why, LIAISONS, TEAMS, NOW, TH, prev or {}, live=live)


def row(digests, lead, lane):
    d = next(d for d in digests if d["lead"] == lead)
    return next(r for r in d["rows"] if r["lane"] == lane)


# ---- FR3: the flags --------------------------------------------------------------------------------------------------

def test_idle_past_the_limit_with_work_is_flagged_and_short_of_it_or_with_only_show_is_not():
    t, inp = tracker(deneb=("idle", 12)), inputs(deneb="idle")
    d, _ = run(t, inp, [ask("deneb"), ask("deneb", key="k2")])
    assert row(d, "magnus", "deneb")["flags"] == ["idle_with_work"]
    d, _ = run(tracker(deneb=("idle", 8)), inp, [ask("deneb")])
    assert row(d, "magnus", "deneb")["flags"] == []
    d, _ = run(t, inp, [ask("deneb", "show")])
    assert row(d, "magnus", "deneb")["flags"] == []


def test_working_past_the_limit_with_no_ask_is_flagged_but_never_a_liaison_or_a_standing_role():
    t = tracker(deneb=("working", 35), magnus=("working", 35))
    inp = inputs(deneb="working", magnus="working")
    d, _ = run(t, inp, [])
    assert row(d, "magnus", "deneb")["flags"] == ["busy_without_ask"]
    assert all(r["lane"] != "magnus" for r in d[0]["rows"]), "the liaison is not a row of its own digest"
    d, _ = run(t, inp, [ask("deneb", "standing")])
    assert row(d, "magnus", "deneb")["flags"] == []
    d, _ = run(t, inp, [ask("deneb", "doing")])
    assert row(d, "magnus", "deneb")["flags"] == []
    d, _ = run(tracker(deneb=("working", 25)), inp, [])
    assert row(d, "magnus", "deneb")["flags"] == []


def test_a_current_hang_and_a_long_block_and_a_stall_are_their_flags():
    t = tracker(deneb=("working", 40), mizar=("blocked", 6))
    t.hangs["deneb"] = NOW - 31 * 60
    t.fired.add(("deneb", "lane_hung", NOW - 31 * 60))
    t.stalls["procyon"] = (NOW - 120, "API Error (Connection error.)")
    d, _ = run(t, inputs(deneb="working", mizar="blocked", procyon="working"), [ask("deneb", "doing")])
    assert row(d, "magnus", "deneb")["flags"] == ["hung"] and row(d, "magnus", "deneb")["hung_s"] == 31 * 60
    assert row(d, "magnus", "mizar")["flags"] == ["blocked"]
    assert "stalled" in row(d, "magnus", "procyon")["flags"]


def test_blocked_short_of_the_limit_is_not_flagged():
    d, _ = run(tracker(mizar=("blocked", 3)), inputs(mizar="blocked"), [ask("mizar", "doing")])
    assert row(d, "magnus", "mizar")["flags"] == []


def test_renag_n_sets_the_rhythm():
    t, inp, asks, prev, woke = tracker(deneb=("idle", 12)), inputs(deneb="idle"), [ask("deneb")], {}, []
    th3 = dict(TH, renag_n=3)
    for _ in range(7):
        d, prev = fd.digest(LANES, inp, t, asks, None, LIAISONS, TEAMS, NOW, th3, prev, live=frozenset(LANES))
        woke.append(next(x for x in d if x["lead"] == "magnus")["wake"])
    assert woke == [True, False, False, True, False, False, True]


def test_a_hang_not_yet_fired_is_not_flagged():
    t = tracker(deneb=("working", 40))
    t.hangs["deneb"] = NOW - 5 * 60          # tracked, but 058 hasn't fired it: not hung yet
    d, _ = run(t, inputs(deneb="working"), [ask("deneb", "doing")])
    assert "hung" not in row(d, "magnus", "deneb")["flags"]


def test_asks_owned_by_no_running_lane_go_once_to_the_liaison_only():
    d, _ = run(tracker(), inputs(), [ask("lyra"), ask("lyra", "doing", key="k2"), ask("lyra", "show", key="k3")])
    top = next(x for x in d if x["lead"] == "magnus")
    assert top["asks_without_agent"] == {"lyra": 2}, "todo and doing only, counted once per owner"
    assert "asks with no agent: lyra (2)" in top["text"]
    assert next(x for x in d if x["lead"] == "vela")["asks_without_agent"] == {}


# ---- FR2: running means a live pane, not a lane named once ------------------------------------------------------------

def test_a_named_lane_with_no_live_pane_is_not_running_and_its_asks_have_no_agent():
    """Only the liaison up, every other lane named by an earlier session: the case where 11 were counted running."""
    d, _ = run(tracker(), inputs(), [ask("vela"), ask("deneb", "doing")], live={"magnus"})
    assert [x["lead"] for x in d] == ["magnus"], "the liaison still gets its digest; vela leads nobody running"
    top = d[0]
    assert top["rows"] == [] and top["text"].startswith("fleet ") and ": 0 running" in top["text"]
    assert top["asks_without_agent"] == {"deneb": 1, "vela": 1}


def test_a_lane_is_running_only_while_its_pane_is_live():
    d, _ = run(tracker(), inputs(), [ask("mizar")], live={"magnus", "vela", "procyon", "lyra"})
    by = {x["lead"]: sorted(r["lane"] for r in x["rows"]) for x in d}
    assert by == {"magnus": ["procyon", "vela"], "vela": ["procyon"]}, "a live pane with no lane adds no row"
    assert d[0]["asks_without_agent"] == {"mizar": 1}


def test_an_unread_pane_list_counts_every_named_lane_and_says_so():
    d, _ = run(tracker(), inputs(), [], live=None)
    top = next(x for x in d if x["lead"] == "magnus")
    assert len(top["rows"]) == 4 and top["running_unknown"] is True
    assert "4 named (pane list unread)" in top["text"] and top["text"].endswith("nothing to act on")


def test_the_live_lanes_must_be_given():
    with pytest.raises(TypeError):
        fd.digest(LANES, inputs(), tracker(), [], None, LIAISONS, TEAMS, NOW, TH, {})  # type: ignore[call-arg]


# ---- FR1, FR2: who gets what ------------------------------------------------------------------------------------------

def test_the_liaison_gets_every_lane_and_a_team_lead_only_its_team():
    d, _ = run(tracker(), inputs(), [])
    by = {x["lead"]: sorted(r["lane"] for r in x["rows"]) for x in d}
    assert by == {"magnus": ["deneb", "mizar", "procyon", "vela"], "vela": ["mizar", "procyon"]}
    assert row(d, "magnus", "procyon")["lead"] == "vela", "a row names its nearest lead"


def test_a_row_carries_its_asks_by_state_and_the_two_oldest_open_ones():
    asks = [ask("deneb", "todo", "third", "2026-12-01 10:00", "c"), ask("deneb", "doing", "first", "2026-11-28 09:00", "a"),
            ask("deneb", "todo", "second", "2026-11-30 09:00", "b"), ask("deneb", "show", "shown", "2026-11-01 09:00", "s")]
    r = row(run(tracker(), inputs(), asks)[0], "magnus", "deneb")
    assert r["asks"]["by_state"] == {"todo": 2, "doing": 1, "show": 1}
    assert [o["key"] for o in r["asks"]["oldest"]] == ["a", "b"], "work asks only, oldest first"


def test_no_liaison_mode_is_no_digest():
    assert fd.digest(LANES, inputs(), tracker(), [], None, {}, TEAMS, NOW, TH, {}, live=frozenset(LANES)) == ([], {})


# ---- FR4: the asks source ---------------------------------------------------------------------------------------------

def test_without_asks_the_digest_still_goes_with_the_reason_and_no_asks_flags():
    t = tracker(deneb=("idle", 30), procyon=("working", 40))
    d, _ = run(t, inputs(deneb="idle", procyon="working"), None, why="asks source timed out after 20 s")
    top = next(x for x in d if x["lead"] == "magnus")
    assert top["asks_error"] == "asks source timed out after 20 s" and "asks unread" in top["text"]
    assert row(d, "magnus", "deneb")["asks"] is None and row(d, "magnus", "deneb")["flags"] == []
    assert row(d, "magnus", "procyon")["flags"] == []


# (a generous limit for the sources that answer, so a loaded machine's slow Python start never reads as a timeout; the
# short one only where the timeout is the case)
@pytest.mark.parametrize("argv, limit, why", [
    (None, 30.0, "no asks source"),
    ([sys.executable, "-c", "import sys; sys.exit(3)"], 30.0, "exited 3"),
    ([sys.executable, "-c", "print('not json')"], 30.0, "printed no JSON"),
    ([sys.executable, "-c", "print('{\"x\": 1}')"], 30.0, "has no tasks list"),
    ([sys.executable, "-c", "import time; time.sleep(30)"], 1.0, "timed out"),
    (["no-such-program-cb-068"], 30.0, "could not start"),
])
def test_a_bad_asks_source_is_a_reason_never_an_exception(argv, limit, why):
    asks, err = fd.read_asks(argv, limit)
    assert asks is None and why in str(err)


def test_a_grandchild_holding_stdout_cannot_stretch_the_timeout_and_is_ended(tmp_path):
    """found on 3ab5585: a 5 s limit took 33 s when the asks command left a grandchild holding stdout, because
    subprocess.run kills only the child and then reads the pipes with no limit. The child here starts a grandchild that
    sleeps 30 s on the inherited stdout and exits at once; the read must give up near the limit, and the grandchild
    must be gone."""
    import time
    pidfile = tmp_path / "grandchild.pid"
    grandchild = f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    child = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
             f"t = time.time()\nwhile not __import__('os').path.exists({str(pidfile)!r}) and time.time() - t < 20: time.sleep(0.05)")
    t0 = time.monotonic()
    asks, err = fd.read_asks([sys.executable, "-c", child], 3.0)
    took = time.monotonic() - t0
    assert asks is None and "timed out after 3 s" in str(err)
    # 6.5: the limit plus slack, under the limit plus the 5 s capped last read a tree left alive would cost
    assert took < 6.5, f"the 3 s limit took {took:.1f} s"
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid), "the grandchild outlived the timeout"


def _alive(pid: int) -> bool:
    import os
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k32.CloseHandle(ctypes.c_void_p(h))
        return code.value == 259                       # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_a_good_asks_source_keeps_open_and_standing_asks_only():
    doc = {"tasks": [ask("a", "todo"), ask("a", "done"), ask("b", "standing"), ask("", "todo"), "junk"]}
    asks, err = fd.read_asks([sys.executable, "-c", f"print({json.dumps(json.dumps(doc))})"], 30.0)
    assert err is None and asks is not None
    assert [(t["owner"], t["state"]) for t in asks] == [("a", "todo"), ("b", "standing")]


# ---- FR6: waking ------------------------------------------------------------------------------------------------------

def test_a_new_flag_wakes_a_repeat_does_not_and_the_renag_wakes_again():
    t, inp, asks = tracker(deneb=("idle", 12)), inputs(deneb="idle"), [ask("deneb")]
    d1, p = run(t, inp, asks)
    d2, p = run(t, inp, asks, p)
    d3, p = run(t, inp, asks, p)
    d4, _ = run(t, inp, asks, p)
    def top(d):
        return next(x for x in d if x["lead"] == "magnus")
    assert [top(d)["wake"] for d in (d1, d2, d3, d4)] == [True, False, True, False]
    assert all(alerts.wakes(top(d)) == top(d)["wake"] for d in (d1, d2, d3, d4))


def test_a_digest_with_no_flag_never_wakes_and_says_so():
    d, _ = run(tracker(deneb=("working", 5)), inputs(deneb="working"), [ask("deneb", "doing")])
    top = next(x for x in d if x["lead"] == "magnus")
    assert top["wake"] is False and top["text"].endswith("nothing to act on")


def test_a_flag_that_clears_and_comes_back_is_new_again():
    t, inp, asks = tracker(deneb=("idle", 12)), inputs(deneb="idle"), [ask("deneb")]
    _, p = run(t, inp, asks)
    _, p = run(tracker(deneb=("working", 1)), inputs(deneb="working"), asks, p)
    d, _ = run(t, inp, asks, p)
    assert next(x for x in d if x["lead"] == "magnus")["wake"] is True


def test_a_digest_is_never_stale_at_take():
    d, _ = run(tracker(), inputs(), [])
    assert alerts.Tracker().current(d[0]) is True


# ---- FR7: only the newest is kept -------------------------------------------------------------------------------------

def test_a_newer_digest_replaces_the_queued_one_and_keeps_its_unread_wake(monkeypatch):
    monkeypatch.setattr(server.timing, "stamp", lambda *a, **k: None)
    monkeypatch.setattr(server, "notify_status", lambda st: None)
    st = server.TunnelState("t", token=None)
    other = {"kind": "worker_idle", "lane": "deneb", "lead": "magnus"}
    server.queue_alerts(st, [other, {"kind": "fleet_digest", "lead": "magnus", "wake": True, "text": "first"}])
    server.queue_alerts(st, [{"kind": "fleet_digest", "lead": "magnus", "wake": False, "text": "second"}])
    q = st.lane_alerts["magnus"]
    assert [a.get("text") for a in q if a["kind"] == "fleet_digest"] == ["second"] and other in q
    assert q[-1]["wake"] is True, "the first one's news was never read"


def _pass_text(monkeypatch, panes, age):
    """The digest text the server's scheduled pass queues for magnus, with herdr's cached pane list stood in."""
    import asyncio

    from command_bridge import fleet
    monkeypatch.setattr(fd, "read_asks", lambda argv, timeout: ([], None))
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: (dict(panes), age))
    queued: list[dict] = []
    monkeypatch.setattr(server, "queue_alerts", lambda st, ds: queued.extend(ds))
    st = server.TunnelState("t", token=None)
    st.liaisons = {"magnus": []}
    asyncio.run(server._fleet_digest_pass(st, ["magnus", "vela", "procyon"], {}))
    return next(d["text"] for d in queued if d["lead"] == "magnus")


def test_the_scheduled_digest_counts_running_from_the_live_pane_list(monkeypatch):
    """The server passes the panes herdr lists live: two lanes named by an earlier session, only magnus up."""
    assert ": 0 running" in _pass_text(monkeypatch, {"magnus": "p1"}, 1.0)
    assert ": 1 running" in _pass_text(monkeypatch, {"magnus": "p1", "vela": "p2"}, 1.0)


def test_a_pane_labelled_with_a_capital_still_counts_its_lane(monkeypatch):
    """The server reads every herdr label against its lane names lowercased; so does the digest."""
    assert ": 1 running" in _pass_text(monkeypatch, {"Magnus": "p1", "Vela": "p2"}, 1.0)


def test_describe_says_what_running_means_and_what_an_unread_pane_list_reads():
    from command_bridge import cli
    text = json.dumps(cli.DESCRIBE)
    assert "running_unknown" in text and "named (pane list unread)" in text and "live pane" in text


def test_a_stale_or_unread_pane_list_is_said_so_not_counted_as_running(monkeypatch):
    stale = config.PANES_STALE_S + 1
    assert "2 named (pane list unread)" in _pass_text(monkeypatch, {"magnus": "p1"}, stale)
    assert "2 named (pane list unread)" in _pass_text(monkeypatch, {}, None)


def test_the_digest_endpoint_counts_running_from_the_live_pane_list_too(monkeypatch):
    """GET /fleet/digest builds the same digest the scheduled pass queues: an agent asking on demand must not be told
    every lane an earlier session named is running."""
    import asyncio

    from aiohttp.test_utils import make_mocked_request

    from command_bridge import fleet
    st = server.TunnelState("t", token=None)
    st.liaisons = {"magnus": []}
    for lane in ("magnus", "vela", "procyon"):
        st.lanes.add(lane)
    monkeypatch.setattr(server, "_session_of", lambda request: st)
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    monkeypatch.setattr(server, "_liaison_alert_inputs", lambda *a, **k: {})
    monkeypatch.setattr(fd, "read_asks", lambda argv, timeout: ([], None))
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"magnus": "p1"}, 1.0))
    seen: list = []
    real = fd.digest
    monkeypatch.setattr(fd, "digest", lambda *a, **k: (seen.append(k.get("live")), real(*a, **k))[1])
    asyncio.run(server.handle_fleet_digest(make_mocked_request("GET", "/fleet/digest?lead=magnus")))
    assert seen == [frozenset({"magnus"})], "the endpoint counted lanes without the live pane list"


def test_the_first_digest_waits_one_period_after_the_start():
    st = server.TunnelState("t", token=None)
    assert st.digest_running is False and st.digest_prev == {}
    import time
    assert time.time() - st.digest_at < 5, "the clock starts at the server's start, not at 0"


# ---- the settings -----------------------------------------------------------------------------------------------------

def test_the_settings_default_and_parse(monkeypatch):
    for name in ("COMMAND_BRIDGE_FLEET_DIGEST_S", "COMMAND_BRIDGE_FLEET_UNASKED_S", "COMMAND_BRIDGE_FLEET_RENAG_N",
                 "COMMAND_BRIDGE_ASKS_TIMEOUT_S", "COMMAND_BRIDGE_ASKS_CMD"):
        monkeypatch.setenv(name, "")
    assert (config.fleet_digest_s(), config.fleet_unasked_s(), config.fleet_renag_n(), config.asks_timeout_s()) == \
        (900.0, 1800.0, 2, 20.0)
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_RENAG_N", "0")
    assert config.fleet_renag_n() == 1, "at least one"
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_DIGEST_S", "0")
    assert config.fleet_digest_s() == 0.0, "0 turns it off"
    names = {s["key"] for s in config.SETTINGS}
    assert {"COMMAND_BRIDGE_FLEET_DIGEST_S", "COMMAND_BRIDGE_FLEET_UNASKED_S", "COMMAND_BRIDGE_FLEET_RENAG_N",
            "COMMAND_BRIDGE_ASKS_CMD", "COMMAND_BRIDGE_ASKS_TIMEOUT_S"} <= names
