"""The heartbeat, on made-up lanes, waits, asks and 058 tracker state (no server, no herdr)."""
from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp.test_utils import make_mocked_request

from command_bridge import alerts, cli, config, fleet, server
from command_bridge import heartbeat as hb

NOW = 1_800_000_000.0
TH = {"quiet_s": 300.0, "wait_ttl_s": 3600.0}
LIAISONS = {"magnus": []}
TEAMS = {"atlas": ["castor", "mira"]}
LANES = ["magnus", "atlas", "castor", "mira", "nova"]


def ask(owner: str, state: str = "todo", asked: str = "2026-12-01 09:00", key: str = "k", task: str = "a thing") -> dict:
    return {"owner": owner, "state": state, "task": task, "asked": asked, "key": key}


def wait(kind: str, what: str = "", age_s: float = 60.0) -> dict:
    return {"kind": kind, "what": what, "at": NOW - age_s}


def child(cpu: float | None = 9.0, source: str = "job", over: float | None = 300) -> dict:
    return {"name": "pytest", "source": source, "age_s": 400, "cpu_s": cpu, "over_s": over}


NEW = child(cpu=None, over=0)            # found for the first time: nothing to measure it against yet
UNFOUND = child(cpu=None, over=None)     # no process of its was found


def idle(**more: Any) -> dict:
    return {"state": "idle", "pane": "w1:p1", "children": [], **more}


def tracker(**mins: float) -> alerts.Tracker:
    t = alerts.Tracker()
    for lane, m in mins.items():
        t.episodes[lane] = ("idle", NOW - m * 60)
    return t


def rows(inputs: dict, stated: dict | None = None, slot: list[str] | None = None, asks: list[dict] | None = None,
         t: alerts.Tracker | None = None) -> list[dict]:
    return hb.rows(list(inputs), inputs, t or tracker(), stated or {}, slot, asks if asks is not None else [], NOW, TH)


def listed(*a: Any, **k: Any) -> list[str]:
    return [r["lane"] for r in rows(*a, **k) if not r["accounted"]]


def quiet(inputs: dict, asks: list[dict] | None = None, lanes: list[str] = LANES,
          live: frozenset[str] | None = frozenset(LANES)) -> list[str]:
    return hb.quiet(lanes, inputs, LIAISONS, TEAMS, asks, NOW, TH, live=live)


# ---- who is quiet -----------------------------------------------------------------------------------------------

def test_idle_and_blocked_are_quiet_and_working_is_only_past_the_silence():
    assert quiet({"nova": idle()}) == ["nova"]
    assert quiet({"nova": {"state": "blocked"}}) == ["nova"]
    assert quiet({"nova": {"state": "working", "progress": NOW - 299}}) == []
    assert quiet({"nova": {"state": "working", "progress": NOW - 300}}) == ["nova"]
    assert quiet({"nova": {"state": "working", "progress": None}}) == [], "nobody can see its log"
    assert quiet({"nova": {"state": None}}) == [], "an unreadable state is no state"


def test_a_lead_with_a_lead_above_it_is_checked_and_one_with_none_is_not():
    assert quiet({"atlas": idle(), "magnus": idle()}) == ["atlas"]


def test_a_lane_whose_open_asks_are_all_standing_is_exempt():
    inp = {"nova": idle()}
    assert quiet(inp, [ask("nova", "standing")]) == []
    assert quiet(inp, [ask("nova", "standing"), ask("nova", "todo")]) == ["nova"]
    assert quiet(inp, []) == ["nova"], "no asks at all is not a standing role"
    assert quiet(inp, None) == ["nova"], "asks unread exempts nobody"


def test_only_a_running_lane_counts():
    assert quiet({"nova": idle()}, live=frozenset({"magnus"})) == []
    assert quiet({"nova": idle()}, live=None) == ["nova"], "pane list unread: every named lane"


# ---- the evidence and the order ---------------------------------------------------------------------------

def test_no_child_no_wait_and_an_ask_comes_before_a_child_using_cpu():
    r = rows({"nova": idle(children=[child()]), "mira": idle()}, asks=[ask("mira"), ask("nova")])
    assert [x["lane"] for x in r] == ["mira", "nova"]
    r = rows({"nova": idle(children=[child(cpu=0.0)]), "mira": idle(children=[child()])}, asks=[ask("mira"), ask("nova")],
             t=tracker(mira=30))
    assert [x["lane"] for x in r] == ["nova", "mira"], "a child using no CPU is no sign of work"


def test_a_child_whose_cpu_is_unknown_is_not_called_idle():
    r = rows({"nova": idle(children=[UNFOUND]), "mira": idle()}, asks=[ask("mira"), ask("nova")])
    assert [x["lane"] for x in r] == ["mira", "nova"]


def test_the_four_groups_in_order():
    inp = {"rest": idle(), "wrong": idle(), "stuck": idle(), "bare": idle()}
    r = rows(inp, {"wrong": wait("command", "pytest"), "stuck": wait("stuck")}, asks=[ask("bare")])
    assert [x["lane"] for x in r] == ["bare", "stuck", "wrong", "rest"]


def test_in_a_group_the_longest_quiet_is_first():
    r = rows({"a": idle(), "b": idle()}, t=tracker(a=6, b=16))
    assert [(x["lane"], x["quiet_for_s"]) for x in r] == [("b", 960), ("a", 360)]


def test_a_row_carries_its_evidence_and_no_verdict():
    r = rows({"nova": idle(children=[child()], tail=["x", "y"])}, {"nova": wait("remote", "codex abc")},
             slot=["mira", "nova"], asks=[ask("nova", asked="2026-12-02 09:00", key="new"),
                                             ask("nova", "doing", "2026-12-01 09:00", "old"), ask("nova", "show", "2026-01-01")],
             t=tracker(nova=7))[0]
    assert r["stated"] == {"kind": "remote", "what": "codex abc", "age_s": 60}
    assert r["slot"] == {"place": 2} and r["tail"] == ["x", "y"] and r["children"] == [child()]
    assert r["next_ask"]["key"] == "old" and r["quiet_for_s"] == 420 and r["pane"] == "w1:p1"
    assert r["look"] == "herdr pane read w1:p1 --source recent --lines 30"
    assert "stuck" not in json.dumps(r), "the tool labels no row"


def test_the_next_ask_carries_the_unmerged_work_already_built_for_it():
    """The tasks command gives each open card `prior_work` (unmerged branches in its owner's repo that
    match it): the next ask passes it on, so the lane reads that work before starting the card again."""
    built = [{"branch": "phone-look-focus", "repo": "command-bridge", "subjects": ["the look reaches a page that was away"]}]
    card = {**ask("nova", key="look"), "prior_work": built}
    r = rows({"nova": idle()}, asks=[card])[0]
    assert r["next_ask"]["prior_work"] == built
    assert rows({"nova": idle()}, asks=[ask("nova")])[0]["next_ask"]["prior_work"] == [], "none found: an empty list"


def test_a_silent_working_lane_is_quiet_since_its_last_progress():
    assert rows({"nova": {"state": "working", "progress": NOW - 900}})[0]["quiet_for_s"] == 900


# ---- a stated wait its evidence confirms --------------------------------------------------------------------

def test_a_stated_command_is_accounted_for_only_with_a_live_child():
    assert listed({"nova": idle(children=[child(source="call")])}, {"nova": wait("command")}) == []
    assert listed({"nova": idle()}, {"nova": wait("command")}) == ["nova"]


def test_a_stated_remote_needs_a_running_job():
    assert listed({"nova": idle(children=[child(cpu=0.1)])}, {"nova": wait("remote")}) == [], "its waiter does little here"
    assert listed({"nova": idle()}, {"nova": wait("remote")}) == ["nova"]


@pytest.mark.parametrize("kind, kid, quiet_lead", [
    ("command", child(cpu=0.0), False), ("remote", child(cpu=0.0), False),      # hung
    ("command", child(cpu=0.3), False),                                         # a leftover dev server, ticking over
    ("command", UNFOUND, False), ("remote", UNFOUND, False),                    # a job with no name
    ("command", NEW, True), ("remote", NEW, True),
    ("command", child(cpu=2.0), True),
])
def test_a_stated_wait_needs_a_child_that_is_working(kind, kid, quiet_lead):
    assert listed({"nova": idle(children=[kid])}, {"nova": wait(kind)}) == ([] if quiet_lead else ["nova"])


def test_one_working_child_among_idle_ones_confirms_it():
    assert listed({"nova": idle(children=[child(cpu=0.0), UNFOUND, child()])}, {"nova": wait("command")}) == []


def test_a_stuck_command_comes_before_one_nobody_could_measure():
    r = rows({"blind": idle(children=[UNFOUND]), "hung": idle(children=[child(cpu=0.0)])},
             {"blind": wait("command"), "hung": wait("command")}, t=tracker(blind=30, hung=6))
    assert [x["lane"] for x in r] == ["hung", "blind"], "unknown is not a disagreement"


def test_a_stated_slot_needs_the_lane_in_the_queue():
    assert listed({"nova": idle()}, {"nova": wait("slot")}, slot=["nova"]) == []
    assert listed({"nova": idle()}, {"nova": wait("slot")}, slot=["mira"]) == ["nova"]
    assert listed({"nova": idle()}, {"nova": wait("slot")}, slot=None) == ["nova"], "unread never confirms"


def test_an_unread_source_is_not_called_a_disagreement():
    r = rows({"plain": idle(), "slotty": idle()}, {"slotty": wait("slot")}, slot=None, t=tracker(plain=20, slotty=6))
    assert [x["lane"] for x in r] == ["plain", "slotty"], "it sorts with the rest, by time"


def test_a_stated_ruling_lasts_while_its_ask_still_waits():
    s = {"nova": wait("ruling", "abc", age_s=9000)}
    assert listed({"nova": idle()}, s, asks=[ask("nova", "waiting", key="abc")]) == [], "no time limit of its own"
    assert listed({"nova": idle()}, s, asks=[ask("nova", "todo", key="abc")]) == ["nova"]
    assert listed({"nova": idle()}, s, asks=[]) == ["nova"]


def test_a_stated_stuck_is_never_accounted_for():
    assert listed({"nova": idle(children=[child()])}, {"nova": wait("stuck")}) == ["nova"]


def test_a_wait_past_its_limit_reads_as_none():
    old = {"nova": wait("command", age_s=3601)}
    assert listed({"nova": idle(children=[child()])}, old) == ["nova"]
    assert rows({"nova": idle()}, old)[0]["stated"] is None
    assert listed({"nova": idle(children=[child()])}, {"nova": wait("command", age_s=3599)}) == []


# ---- the alert --------------------------------------------------------------------------------------------------

def beat(inputs: dict, stated: dict | None = None, asks: list[dict] | None = None, why: str | None = None,
         t: alerts.Tracker | None = None) -> list[dict]:
    return hb.alerts_for(rows(inputs, stated, asks=asks, t=t), LANES, LIAISONS, TEAMS, NOW, {"asks": why} if why else {})


def test_one_quiet_lane_wakes_its_nearest_lead_and_two_ticks_both_wake():
    for _ in range(2):
        got = beat({"castor": idle(), "nova": idle()}, t=tracker(castor=16))
        assert {a["lead"]: [r["lane"] for r in a["rows"]] for a in got} == {"atlas": ["castor"], "magnus": ["nova"]}
        assert all(a["kind"] == "heartbeat" and alerts.wakes(a) for a in got)


def test_a_quiet_team_lead_is_told_to_the_lead_above():
    assert [(a["lead"], a["rows"][0]["lane"]) for a in beat({"atlas": idle()})] == [("magnus", "atlas")]


def test_every_lane_accounted_for_sends_nothing():
    s = {"castor": wait("command"), "mira": wait("remote")}
    inp = {"castor": idle(children=[child()]), "mira": idle(children=[child()])}
    assert beat(inp, s) == [] and beat({}) == []


def test_the_accounted_are_named_beside_the_rows():
    a = beat({"castor": idle(children=[child()]), "mira": idle()}, {"castor": wait("command")})[0]
    assert a["accounted"] == ["castor"] and [r["lane"] for r in a["rows"]] == ["mira"]


def test_the_text_ends_with_where_to_look():
    a = beat({"nova": idle(), "mira": idle()}, asks=[ask("nova")], t=tracker(nova=16))
    text = next(x["text"] for x in a if x["lead"] == "magnus")
    assert text.endswith("go look: nova (w1:p1)") and "16m" in text


def test_the_reason_a_source_was_not_read_is_said():
    assert "timed out" in beat({"nova": idle()}, why="asks source timed out")[0]["unread"]["asks"]


def test_a_heartbeat_is_never_stale_and_only_the_newest_is_kept(monkeypatch):
    monkeypatch.setattr(server.timing, "stamp", lambda *a, **k: None)
    monkeypatch.setattr(server, "notify_status", lambda st: None)
    st = server.TunnelState("t", token=None)
    dig = {"kind": "fleet_digest", "lead": "magnus", "wake": False, "text": "digest"}
    for text in ("first", "second"):
        server.queue_alerts(st, [{"kind": "heartbeat", "lead": "magnus", "text": text}, dict(dig)])
    q = st.lane_alerts["magnus"]
    assert sorted(a["text"] for a in q) == ["digest", "second"]
    assert all(alerts.Tracker().current(a) for a in q)


# ---- the digest no longer wakes on idle alone ---------------------------------------------------------------------

@pytest.mark.parametrize("on, state, want", [(True, "idle", False), (False, "idle", True), (True, "blocked", True)])
def test_one_wake_per_reason(on, state, want):
    from command_bridge import fleet_digest as fd
    t = alerts.Tracker()
    t.episodes["nova"] = (state, NOW - 1200)
    th = {"idle_s": 600.0, "blocked_s": 300.0, "stall_s": 90.0, "unasked_s": 1800.0, "renag_n": 2, "heartbeat": on}
    d, _ = fd.digest(LANES, {"nova": {"state": state, "jobs": 0}}, t, [ask("nova")], None, LIAISONS, None, NOW, th, {},
                     live=frozenset({"nova", "magnus"}))
    assert d[0]["wake"] is want and d[0]["rows"][0]["flags"]


# ---- what is read -----------------------------------------------------------------------------------------------------

def test_the_tail_is_the_last_lines_above_the_input_box_without_the_suggestion():
    screen = ("one\n\ntwo\n  three  \n\nfour\n" + "─" * 20 + "\n\x1b[0m❯ \x1b[2mtry this next\x1b[0m\n" + "─" * 20
              + "\n  bypass permissions on\n")
    assert hb.tail_of(screen) == ["two", "three", "four"]
    assert hb.tail_of("a\nb\n") == ["a", "b"] and hb.tail_of(None) is None


def test_the_cpu_is_what_a_child_used_since_the_last_tick():
    seen: dict = {}
    jobs = {"nova": [{"t": NOW - 100, "command": "pytest", "target": None, "source": "job"}]}

    def cpu(total):
        key = f"{NOW - 100}|pytest|None"
        return {"nova": [{"key": key, "state": "matched", "cpu": total}]}
    first = hb.children(jobs, cpu({7: 50.0}), seen, NOW)["nova"][0]
    assert (first["cpu_s"], first["over_s"]) == (None, 0), "one sample is no measure"
    none = hb.children(jobs, {}, {}, NOW)["nova"][0]
    assert (none["cpu_s"], none["over_s"]) == (None, None), "no process found"
    got = hb.children(jobs, cpu({7: 52.5, 8: 1.0}), seen, NOW + 300)["nova"][0]
    assert (got["cpu_s"], got["over_s"]) == (3.5, 300) and got["name"] == "pytest" and got["age_s"] == 400
    hb.children({}, {}, seen, NOW + 600)
    assert seen == {}, "a child that ended is forgotten"


def test_work_open_now_is_its_jobs_and_its_open_call_but_not_its_own_watch():
    job = {"tool": "Bash", "command": "pytest", "t": 5.0}
    doc = {"agents": [
        {"lane": "a", "jobs": [job], "doing": {"tool": "Bash", "command": "npm", "t": 9.0, "open": True}},
        {"lane": "b", "jobs": [], "doing": {"tool": "Bash", "command": "command-bridge", "sub": "watch", "t": 9.0, "open": True}},
        {"lane": "c", "jobs": [], "doing": {"tool": "Bash", "command": "npm", "t": 9.0, "open": False}}]}
    got = hb.open_work(doc)
    assert [(j["command"], j["source"]) for j in got["a"]] == [("pytest", "job"), ("npm", "call")]
    assert not got.get("b") and not got.get("c")


# (the gatherer's own shape for a lane whose job is a watch it started: `waits`, beside its Command Bridge watch)
WATCHER = {"lane": "rigel", "activity": "idle", "jobs": [], "doing": None, "waits": [
    {"tool": "Bash", "command": "watcher.py", "sub": "watch", "t": 5.0, "target": "D:/v/scripts/watcher.py",
     "repo": "v", "rel": "scripts/watcher.py"},
    {"tool": "Bash", "command": "command-bridge", "sub": "watch", "t": 6.0}]}


def test_a_background_process_the_lane_started_is_work_and_its_own_command_bridge_watch_is_not():
    got = hb.open_work({"agents": [WATCHER]})
    assert [(j["command"], j["source"]) for j in got["rigel"]] == [("watcher.py", "background")]


def test_a_wait_with_no_program_is_still_named_on_the_line():
    doc = {"agents": [{"lane": "nova", "jobs": [], "waits": [
        {"tool": "Monitor", "command": None, "sub": None, "t": 5.0},
        {"tool": "Bash", "t": 6.0},
        {"tool": "Bash", "command": "watcher.py", "sub": "watch", "t": 7.0}]}]}
    kids = hb.children(hb.open_work(doc), {}, {}, NOW)["nova"]
    assert [k["name"] for k in kids] == ["monitor", "background call", "watcher.py"]
    line = hb._say(rows({"nova": idle(children=kids)}, t=tracker(nova=10))[0])
    assert "3 running: background call, monitor, watcher.py" in line, line


def test_a_job_run_through_a_wrapper_is_named_by_the_script_it_runs():
    # The gatherer files a suite started through wrappers under its first program, with the file the work runs in `ran`.
    # The line says the suite.
    doc = {"agents": [{"lane": "mira", "jobs": [
        {"tool": "Bash", "command": "git", "sub": "rev-parse", "ran": "C:/s/scratchpad/suite.py", "t": 5.0},
        {"tool": "Bash", "command": "env", "ran": "D:/x/scripts/run.sh", "t": 6.0},
        {"tool": "Bash", "command": "bash", "t": 7.0},
        {"tool": "Bash", "command": "python", "ran": "D:/x/scripts/plants.py", "t": 8.0},
        {"tool": "Bash", "command": "pytest", "t": 9.0}], "waits": []}]}
    kids = hb.children(hb.open_work(doc), {}, {}, NOW)["mira"]
    # a wrapper names its script; a wrapper that runs only another wrapper, or nothing known, stays as it is
    assert [k["name"] for k in kids] == ["suite.py", "run.sh", "bash", "plants.py", "pytest"]


def test_a_ran_with_no_file_name_falls_back_and_never_leaves_a_job_unnamed():
    for ran in ("/", "\\", "C:/"):
        assert hb._name({"tool": "Bash", "command": None, "ran": ran, "source": "background"}) == "background call", ran
        assert hb._name({"tool": "Bash", "command": None, "ran": ran, "source": "job"}) == "Bash", ran
        assert hb._name({"tool": "Bash", "command": "bash", "ran": ran, "source": "job"}) == "bash", ran
        assert hb._name({"tool": "Monitor", "ran": ran}) == "monitor", ran


def test_a_lane_with_a_live_watch_child_reads_running_through_the_servers_own_evidence(state, monkeypatch):
    """End to end on a real process: a stand-in `watcher.py watch` running, the lane idle in its watch."""
    import subprocess
    import time as _time

    from command_bridge import agent_state
    from command_bridge import fleet as fleet_mod
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "watcher.py", "watch"])
    try:
        born = _time.time()
        lane = {**WATCHER, "lane": "castor", "waits": [{**WATCHER["waits"][0], "t": born}, WATCHER["waits"][1]]}
        monkeypatch.setattr(agent_state, "read", lambda *a, **k: {"doc": {"agents": [lane]}})
        monkeypatch.setattr(fleet_mod, "cached_agent_panes", lambda: ({}, 0.0))
        got = server._heartbeat_evidence(state, ["castor"], {})["castor"]["children"]
        assert [(k["name"], k["source"]) for k in got] == [("watcher.py", "background")], got
        assert got[0]["over_s"] == 0, "found, by its own process: first seen, so believed until the next heartbeat"
        row = rows({"castor": idle(children=got)}, t=tracker(castor=10))[0]
        assert "1 running: watcher.py" in hb._say(row) and "nothing running" not in hb._say(row)
    finally:
        proc.kill()
        proc.wait(10)


def test_the_slot_source_gives_the_queue_or_the_reason(tmp_path):
    f = tmp_path / "q.py"
    f.write_text("print('{\"queue\": [\"mira\", {\"lane\": \"nova\"}]}')", encoding="utf-8")
    assert hb.read_slot([sys.executable, str(f)], 20) == (["mira", "nova"], None)
    assert hb.read_slot([], 5)[0] is None and "unset" in str(hb.read_slot([], 5)[1])
    f.write_text("print('{}')", encoding="utf-8")
    assert hb.read_slot([sys.executable, str(f)], 20)[0] is None


# ---- the server: stating, clearing, and the tick -------------------------------------------------------------------------

class Post:
    """A request with a JSON body, as a handler reads it."""

    def __init__(self, body: Any):
        self._body, self.query, self.headers = body, {}, {}

    async def json(self) -> Any:
        return self._body


@pytest.fixture
def state(monkeypatch):
    st = server.TunnelState("t", token=None)
    st.liaisons = {"magnus": []}
    for name in LANES:
        if not st.lanes.knows(name):
            st.lanes.add(name)
    monkeypatch.setattr(server, "_session_of", lambda r: st)
    monkeypatch.setattr(server, "_check", lambda r, s: (True, ""))
    monkeypatch.setattr(server.timing, "stamp", lambda *a, **k: None)
    return st


def post(handler: Any, body: Any) -> tuple[int, Any]:
    r = asyncio.run(handler(Post(body)))
    return r.status, json.loads(r.text)


def test_a_wait_is_kept_per_lane_replaced_and_taken_back(state):
    assert post(server.handle_waiting, {"lane": "nova", "kind": "command", "what": "pytest"})[0] == 200
    post(server.handle_waiting, {"lane": "nova", "kind": "slot"})
    assert state.stated_waits["nova"]["kind"] == "slot"
    post(server.handle_waiting, {"lane": "nova", "kind": "none"})
    assert state.stated_waits == {}


def test_a_wait_stated_after_a_brief_was_taken_survives_the_re_arm(state):
    """Read the brief, say what you will now wait on, re-arm: the brief is behind it."""
    state.lane_briefs["nova"] = [{"text": "hi", "at": "x"}]
    post(server.handle_briefs_take, {"lane": "nova", "watch_id": "w"})
    post(server.handle_waiting, {"lane": "nova", "kind": "command"})
    server._watch_opened(state, "nova")
    assert state.stated_waits["nova"]["kind"] == "command"


@pytest.mark.parametrize("body", [{"lane": "nova", "kind": "napping"}, {"kind": "slot"},
                                  {"lane": "nova", "kind": "ruling"}, {"lane": "nova", "kind": "ruling", "what": " "}, []])
def test_a_bad_wait_is_refused_with_a_remedy(state, body):
    status, got = post(server.handle_waiting, body)
    assert status == 400 and got["code"] and got["remedy"] and state.stated_waits == {}


@pytest.mark.parametrize("lane", ["denb", "everyone"])
def test_a_wait_on_a_lane_that_isnt_one_is_refused(state, lane):
    status, got = post(server.handle_waiting, {"lane": lane, "kind": "slot"})
    assert status == 400 and got["code"] == "unknown_lane" and "nova" in got["lanes"] and state.stated_waits == {}


def test_a_stated_wait_survives_a_restart(state, monkeypatch, tmp_path):
    monkeypatch.setattr(server.config, "session_dir", lambda: str(tmp_path))
    state.stated_waits, state.wait_handed = {"nova": wait("ruling", "abc")}, {"nova"}
    server._persist_held(state)
    after = server.TunnelState("t", token=None)
    server._restore_held(after)
    assert after.stated_waits == {"nova": wait("ruling", "abc")} and after.wait_handed == {"nova"}


def test_it_clears_when_the_lane_briefs(state, monkeypatch):
    async def reader(*a):
        return "listening"
    monkeypatch.setattr(server, "_brief_reader", reader)
    state.stated_waits = {"nova": wait("command"), "mira": wait("command")}
    post(server.handle_brief, {"lane": "atlas", "text": "[from nova] done"})
    assert set(state.stated_waits) == {"mira"}


def test_it_clears_when_a_watch_opens_after_a_brief_was_taken_and_not_before(state):
    state.stated_waits = {"nova": wait("command")}
    server._watch_opened(state, "nova")
    assert "nova" in state.stated_waits, "a plain re-arm says nothing new"
    state.lane_briefs["nova"] = [{"text": "hi", "at": "x"}]
    post(server.handle_briefs_take, {"lane": "nova", "watch_id": "w"})
    assert "nova" in state.stated_waits
    server._watch_opened(state, "nova")
    assert state.stated_waits == {}


def test_taking_no_brief_is_nothing_in_hand(state):
    state.stated_waits = {"nova": wait("command")}
    post(server.handle_briefs_take, {"lane": "nova", "watch_id": "w"})
    server._watch_opened(state, "nova")
    assert "nova" in state.stated_waits


def test_a_real_watch_opening_and_real_turns_handed_over_are_wired_in(state, monkeypatch):
    monkeypatch.setattr(server.store, "write_consumed_cursor", lambda *a, **k: None)
    state.stated_waits = {"nova": wait("command")}
    post(server.handle_watching, {"lane": "nova", "open": True, "watch_id": "w1"})
    assert "nova" in state.stated_waits
    post(server.handle_consumed, {"lane": "nova", "cursor": 5})
    post(server.handle_watching, {"lane": "nova", "open": True, "watch_id": "w2"})
    assert "nova" in state.stated_waits, "a watch that returned no turn handed over nothing"
    post(server.handle_consumed, {"lane": "nova", "cursor": 6, "turn_ids": [6]})
    assert "nova" in state.stated_waits, "reading is not yet going back to waiting"
    post(server.handle_watching, {"lane": "nova", "open": True, "watch_id": "w3"})
    assert state.stated_waits == {}


def test_it_clears_when_the_lane_speaks(state, monkeypatch):
    async def said(request):
        return server.web.json_response({"ok": True})
    monkeypatch.setattr(server, "_handle_say", said)
    state.stated_waits = {"nova": wait("command")}
    asyncio.run(server.handle_say(Post({"lane": "nova", "text": "hi"})))  # type: ignore[arg-type]
    assert state.stated_waits == {}


def served(state, monkeypatch, inputs: dict, asks=([], None), slot=(None, "unset")) -> list[dict]:
    queued: list[dict] = []
    monkeypatch.setattr(hb.fleet_digest, "read_asks", lambda argv, timeout: asks)
    monkeypatch.setattr(hb, "read_slot", lambda argv, timeout: slot)
    monkeypatch.setattr(server, "_heartbeat_evidence", lambda st, lanes, seen: {ln: {"children": [], "tail": None} for ln in lanes})
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: (dict.fromkeys(LANES, "p"), 1.0))
    monkeypatch.setattr(server, "queue_alerts", lambda st, new: queued.extend(new))
    asyncio.run(server._heartbeat_pass(state, LANES, inputs))
    return queued


def test_the_tick_queues_the_heartbeat_and_lets_the_next_one_run(state, monkeypatch):
    state.heartbeat_running = True
    q = served(state, monkeypatch, {"nova": idle()})
    assert [a["kind"] for a in q] == ["heartbeat"] and state.heartbeat_running is False


def test_a_heartbeat_nobody_took_goes_once_its_lanes_are_busy_again(state, monkeypatch):
    other = {"kind": "worker_blocked", "lane": "nova", "lead": "magnus"}
    state.lane_alerts = {"magnus": [{"kind": "heartbeat", "lead": "magnus"}, other],
                         "atlas": [{"kind": "heartbeat", "lead": "atlas"}]}
    told: list = []
    monkeypatch.setattr(server, "notify_status", lambda st: told.append(1))
    assert served(state, monkeypatch, {"nova": {"state": "working", "progress": None}}) == []
    assert state.lane_alerts == {"magnus": [other]} and told, "the page's count is pushed"


def test_only_the_lead_with_nobody_quiet_loses_its_heartbeat(state, monkeypatch):
    state.teams = dict(TEAMS)
    mine = {"kind": "heartbeat", "lead": "magnus"}
    state.lane_alerts = {"magnus": [mine], "atlas": [{"kind": "heartbeat", "lead": "atlas"}]}
    q = served(state, monkeypatch, {"nova": idle()})
    assert [a["lead"] for a in q] == ["magnus"] and state.lane_alerts == {"magnus": [mine]}


def test_the_alert_loop_starts_one_when_it_is_due(state, monkeypatch):
    started: list = []

    async def one_pass(st, lanes, inputs):
        started.append(list(lanes))

    async def nothing(*a):
        return None

    class Stop(Exception):
        pass
    sleeps: list = []

    async def sleep(_s):
        sleeps.append(1)
        if len(sleeps) > 2:
            await real_sleep(0)
            raise Stop
    real_sleep = asyncio.sleep
    monkeypatch.setattr(server.asyncio, "sleep", sleep)
    monkeypatch.setattr(server, "_heartbeat_pass", one_pass)
    monkeypatch.setattr(server, "_fleet_digest_pass", one_pass)
    monkeypatch.setattr(server, "_deaf_check", nothing)
    monkeypatch.setattr(server, "_liaison_alert_inputs", lambda *a, **k: {})
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_DIGEST_S", "0")
    state.lanes = SimpleNamespace(names=("magnus", "nova"), default="magnus")
    state.hub = SimpleNamespace(sessions={"t": state})
    state.heartbeat_at = 0.0
    with pytest.raises(Stop):
        asyncio.run(server._liaison_alert_loop({"state": state}))      # type: ignore[arg-type]
    assert started == [["magnus", "nova"]], "once when due, and not again while one runs"


def test_unread_sources_never_stop_it(state, monkeypatch):
    q = served(state, monkeypatch, {"nova": idle()}, asks=(None, "asks source exited 1"))
    assert q[0]["unread"] == {"asks": "asks source exited 1", "slot": "unset"} and q[0]["rows"][0]["next_ask"] is None


def test_a_failed_pass_is_logged_and_the_next_one_still_runs(state, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(hb, "quiet", boom)
    state.heartbeat_running = True
    assert served(state, monkeypatch, {"nova": idle()}) == [] and state.heartbeat_running is False


def test_on_demand_shows_the_rows_and_queues_nothing(state, monkeypatch):
    monkeypatch.setattr(server, "_liaison_alert_inputs", lambda *a, **k: {"nova": idle()})
    state.lanes = SimpleNamespace(names=tuple(LANES), default="magnus")
    served(state, monkeypatch, {})
    queued: list = []
    monkeypatch.setattr(server, "queue_alerts", lambda st, new: queued.extend(new))
    r = asyncio.run(server.handle_fleet_heartbeat(make_mocked_request("GET", "/fleet/heartbeat?lead=magnus")))
    got = json.loads(r.text or "")
    assert [h["lead"] for h in got["heartbeats"]] == ["magnus"] and queued == []
    assert not any(k.startswith("_") for k in got["heartbeats"][0])
    r = asyncio.run(server.handle_fleet_heartbeat(make_mocked_request("GET", "/fleet/heartbeat?lead=atlas")))
    assert json.loads(r.text or "")["heartbeats"] == []


def test_zero_turns_it_off(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_HEARTBEAT_S", "0")
    assert server._heartbeat_due(0.0, False, NOW) is False
    monkeypatch.setenv("COMMAND_BRIDGE_HEARTBEAT_S", "")
    assert server._heartbeat_due(NOW - 299, False, NOW) is False
    assert server._heartbeat_due(NOW - 300, False, NOW) is True
    assert server._heartbeat_due(NOW - 300, True, NOW) is False, "never two at once"


# ---- several lanes over time, made up ----------------------------------------------------------------

def test_a_builder_stuck_16_minutes_is_first_and_one_running_a_long_command_is_not_there():
    silent = {"stuck": NOW, "busy": NOW}
    seen_stuck, seen_busy = [], []
    for tick in range(0, 17 * 60, 300):
        now = NOW + tick
        inp = {ln: {"state": "working", "progress": at, "pane": "p", "children": []} for ln, at in silent.items()}
        inp["busy"]["children"] = [child(cpu=200.0, source="call")]
        q = hb.quiet(["magnus", "stuck", "busy"], inp, LIAISONS, {}, [ask("stuck")], now, TH, live=None)
        r = hb.rows(q, inp, alerts.Tracker(), {"busy": {"kind": "command", "what": "suite", "at": NOW}}, None,
                    [ask("stuck")], now, TH)
        out = [x["lane"] for x in r if not x["accounted"]]
        seen_busy += [tick] if "busy" in out else []
        seen_stuck += [tick] if out[:1] == ["stuck"] else []
    assert seen_stuck == [300, 600, 900] and seen_busy == []


# ---- the surface -----------------------------------------------------------------------------------------------------

def test_the_settings_default_and_are_registered(monkeypatch):
    for name in ("HEARTBEAT_S", "HEARTBEAT_QUIET_S", "WAIT_TTL_S", "SLOT_CMD"):
        monkeypatch.setenv("COMMAND_BRIDGE_" + name, "")
    assert (config.heartbeat_s(), config.heartbeat_quiet_s(), config.wait_ttl_s(), config.slot_argv()) == (300.0, 300.0, 3600.0, [])
    names = {s["key"] for s in config.SETTINGS}
    assert {"COMMAND_BRIDGE_HEARTBEAT_S", "COMMAND_BRIDGE_HEARTBEAT_QUIET_S", "COMMAND_BRIDGE_WAIT_TTL_S",
            "COMMAND_BRIDGE_SLOT_CMD"} <= names


def test_the_cli_sends_a_wait_and_asks_for_the_heartbeat(monkeypatch):
    sent: list = []
    monkeypatch.setattr(cli, "_request", lambda session, path, body=None, **k: sent.append((path, body)) or {"ok": True})
    p = cli.build_parser()
    for argv in (["waiting", "--lane", "nova", "command", "pytest", "-q", "--lane", "tests/test_x.py"], ["fleet", "heartbeat", "--lead", "magnus"]):
        a = p.parse_args(cli._message_argv(argv, p)[0])
        (cli.cmd_waiting if argv[0] == "waiting" else cli.cmd_fleet)(a)
    assert sent == [("/waiting", {"lane": "nova", "kind": "command", "what": "pytest -q --lane tests/test_x.py"}),
                    ("/fleet/heartbeat?lead=magnus", None)]
