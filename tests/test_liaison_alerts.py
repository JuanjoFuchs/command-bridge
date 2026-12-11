"""Spec 058: the lead's watch is told when a worker stops, stalls or is done, and when he goes quiet.

JJ: "I think we need a deterministic, tool based way for doing this, so that you
don't have to remember to check ... especially when I am idle, after ruling on something." And 11:42,
of dexter: "It should show idle and it says API error connection loss mid response."

`alerts.evaluate` is pure, so every episode rule runs on a fake clock; the server's queue and take
are driven directly; the watch runs against the scripted fake from the spec 024 suite.
"""
import asyncio
import json
import types
from typing import Any, cast

import pytest

import command_bridge.cli as cli
from command_bridge import alerts, config, fleet, server
from tests.test_watch_idle import NOW, Fake, _status

T0 = 1_800_000_000.0
LIAISONS = {"magnus": [], "phoenix": ["atlas"]}
LANES = ["magnus", "dexter", "phoenix", "atlas"]
TH = {"idle_s": 600.0, "blocked_s": 300.0, "stall_s": 90.0}


def _inp(state=None, files=None, error=None, **act):
    """`state` is the agent-state file's word for the worker (as `/fleet/state` gives it)."""
    a = dict(act)
    if files is not None:
        a["files"] = files
    return {"state": state, "activity": a or None, "pane": "wA:pA", "error": error}


def _run(tr, inputs, t):
    return alerts.evaluate(tr, LIAISONS, LANES, inputs, t, **TH)


DIRTY = {"D:/r/a.md": {"edit": 1, "in_repo": True, "dirty": True}}
CLEAN = {"D:/r/a.md": {"edit": 1, "in_repo": True, "dirty": False},
         "D:/r/b.md": {"read": 3, "in_repo": True, "dirty": True}}     # only READ: not its work


# ------------------------------------------------------------------ AC1: the state is the file's (TNI 002 FR11)

def _inputs_from(monkeypatch, tmp_path, t):
    from command_bridge import agent_state
    from tests.test_agent_state import write_fixture
    p = write_fixture(tmp_path, t=t)
    monkeypatch.setattr(agent_state, "path", lambda: p)
    monkeypatch.setitem(agent_state.AUTOSTART, "on", False)
    monkeypatch.setattr(fleet, "herdr_panes", lambda: {"kepler": "wA:p5"})
    monkeypatch.setattr(fleet, "herdr_pane_tail", lambda pane: "all good\n")
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: {"lanes": {}})
    return server._liaison_alert_inputs(["kepler", "deneb", "phoenix", "mira", "ghost"])


def test_each_workers_state_comes_from_the_agent_state_file(monkeypatch, tmp_path):
    import time
    got = _inputs_from(monkeypatch, tmp_path, time.time())
    assert {ln: i["state"] for ln, i in got.items()} == {
        "kepler": "working", "deneb": "blocked", "phoenix": "idle", "mira": "off", "ghost": "unknown"}
    assert got["kepler"]["pane"] == "wA:p5" and got["deneb"]["pane"] == ""


def test_a_stale_file_gives_no_state_and_so_no_episode(monkeypatch, tmp_path):
    import time
    got = _inputs_from(monkeypatch, tmp_path, time.time() - 60)
    assert all(i["state"] is None for i in got.values())
    tr = alerts.Tracker()
    _run(tr, {"dexter": got["phoenix"]}, T0)
    assert _run(tr, {"dexter": got["phoenix"]}, T0 + 9999) == [] and tr.episodes == {}


@pytest.mark.parametrize("word", ["off", "unknown", None])
def test_off_or_unknown_is_no_episode(word):
    tr = alerts.Tracker()
    _run(tr, {"dexter": _inp(word, DIRTY)}, T0)
    assert _run(tr, {"dexter": _inp(word, DIRTY)}, T0 + 9999) == [] and "dexter" not in tr.episodes


# ------------------------------------------------------------------ AC2: the stall text

DEXTER = """  Running 1 shell command…

  ⎿  API Error: Connection error.

──────────────────── dexter ─
❯
─────────────────────────────
   2.1.301     $1842.50 …
   🟢 4:45     main     …
"""


def test_an_api_error_in_the_last_lines_is_found():
    assert alerts.find_api_error(DEXTER) == "⎿ API Error: Connection error."


# CLAUDE CODE'S OWN BANNER SHAPES (this machine's logs, 2026-11-15: the logged texts, and the retry line it shows while
# retrying). Each starts its line, after the TUI's own glyphs, with 'API Error' then ':' or ' ('.
BANNERS = [
    "  ⎿  API Error (Connection error.) · Retrying in 8 seconds… (attempt 4/10)",
    "  ⎿  API Error (Request timed out.) · Retrying in 1 seconds… (attempt 1/10)",
    "API Error: 500 Internal server error. This is a server-side issue, usually temporary — try again in a moment.",
    "API Error: 529 Overloaded. This is a server-side issue, usually temporary — try again in a moment.",
    "  ⎿  API Error: Server error mid-response. The response above may be incomplete.",
]

# NOT A STALL (vela 18:16, live: at 18:16 the server raised worker_stalled on mizar, idle and fine, because mizar's own
# report QUOTED the words). mizar's pane at 18:14, verbatim, and a test run's output, which a long foreground tool call
# leaves on screen.
NOT_BANNERS = [
    "● The patterns include on-screen retry text such as \"Request timed out\", \"Connection error\" and \"fetch failed\". "
    "Briefing vela the read-gate verdict, with the one risk I can't settle by",
    "    while it runs, as every worker's did before. If the test output on screen happens to say \"Connection error\" or "
    "\"fetch failed\", it can still raise a false stall alert.",
    "TypeError: fetch failed",
    "E       requests.exceptions.ConnectionError: Connection error: socket hang up",
    "FAILED tests/test_net.py::test_retry - ECONNRESET",
    "● connection lost mid response",
    "x\nRequest timed out",
]


@pytest.mark.parametrize("line", BANNERS)
def test_claude_codes_banner_is_a_stall(line):
    assert alerts.find_api_error("working...\n" + line + "\n\n❯\n") is not None


@pytest.mark.parametrize("text", NOT_BANNERS)
def test_words_that_only_quote_or_echo_an_error_are_not_a_stall(text):
    assert alerts.find_api_error(text + "\n\n❯\n") is None


def test_a_scrolled_off_error_or_a_clean_pane_is_not_a_stall():
    scrolled = "API Error: Connection error.\n" + "\n".join(f"line {i}" for i in range(40))
    assert alerts.find_api_error(scrolled) is None
    assert alerts.find_api_error("all good\n❯\n") is None
    assert alerts.find_api_error(None) is None


# ------------------------------------------------------------------ AC3: episodes, once each

def test_idle_fires_once_at_the_threshold_then_again_for_a_new_episode():
    tr = alerts.Tracker()
    assert _run(tr, {"dexter": _inp("idle", DIRTY)}, T0) == []
    assert _run(tr, {"dexter": _inp("idle", DIRTY)}, T0 + 599) == []
    out = _run(tr, {"dexter": _inp("idle", DIRTY)}, T0 + 600)
    assert [(a["kind"], a["lane"], a["lead"], a["for_s"], a["uncommitted"]) for a in out] == \
        [("worker_idle", "dexter", "magnus", 600, 1)]
    assert "dexter" in out[0]["text"] and "brief --lane dexter" in out[0]["next"]
    assert _run(tr, {"dexter": _inp("idle", DIRTY)}, T0 + 900) == []          # once per episode
    _run(tr, {"dexter": _inp("working")}, T0 + 901)
    _run(tr, {"dexter": _inp("idle", DIRTY)}, T0 + 902)
    again = _run(tr, {"dexter": _inp("idle", DIRTY)}, T0 + 1502)
    assert [a["kind"] for a in again] == ["worker_idle"]


def test_idle_and_clean_is_teardown_ready_and_committing_later_fires_it_once():
    tr = alerts.Tracker()
    _run(tr, {"dexter": _inp("idle", CLEAN)}, T0)
    assert [a["kind"] for a in _run(tr, {"dexter": _inp("idle", CLEAN)}, T0 + 600)] == ["teardown_ready"]
    assert _run(tr, {"dexter": _inp("idle", CLEAN)}, T0 + 700) == []
    tr = alerts.Tracker()
    _run(tr, {"dexter": _inp("idle", DIRTY)}, T0)
    assert [a["kind"] for a in _run(tr, {"dexter": _inp("idle", DIRTY)}, T0 + 600)] == ["worker_idle"]
    assert [a["kind"] for a in _run(tr, {"dexter": _inp("idle", CLEAN)}, T0 + 700)] == ["teardown_ready"]
    assert _run(tr, {"dexter": _inp("idle", CLEAN)}, T0 + 800) == []


def test_uncommitted_counts_only_files_holding_the_workers_own_lines():
    """A shared note it edited and committed, dirtied since by others, is not its uncommitted work."""
    files = {"D:/r/shared.md": {"edit": 2, "in_repo": True, "dirty": True, "own_dirty": False},
             "D:/r/mine.md": {"edit": 1, "in_repo": True, "dirty": True, "own_dirty": True},
             "D:/r/old.md": {"write": 1, "in_repo": True, "dirty": True}}      # no hashes: counts as before
    assert alerts.uncommitted({"files": files}) == 2


def test_idle_with_only_others_lines_dirty_is_teardown_ready():
    others = {"D:/r/shared.md": {"edit": 3, "in_repo": True, "dirty": True, "own_dirty": False}}
    tr = alerts.Tracker()
    _run(tr, {"dexter": _inp("idle", others)}, T0)
    out = _run(tr, {"dexter": _inp("idle", others)}, T0 + 600)
    assert [(a["kind"], a["uncommitted"]) for a in out] == [("teardown_ready", 0)]


def test_blocked_fires_once_after_its_threshold():
    tr = alerts.Tracker()
    _run(tr, {"dexter": _inp("blocked")}, T0)
    assert _run(tr, {"dexter": _inp("blocked")}, T0 + 299) == []
    out = _run(tr, {"dexter": _inp("blocked")}, T0 + 300)
    assert [(a["kind"], a["state"]) for a in out] == [("worker_blocked", "blocked")]
    assert "herdr pane read wA:pA --source visible" in out[0]["next"]
    assert _run(tr, {"dexter": _inp("blocked")}, T0 + 600) == []


def test_a_stall_fires_even_while_herdr_says_working_and_holds_back_idle():
    tr = alerts.Tracker()
    err = "API Error: Connection error."
    _run(tr, {"dexter": _inp("working", error=err)}, T0)
    assert _run(tr, {"dexter": _inp("working", error=err)}, T0 + 89) == []
    out = _run(tr, {"dexter": _inp("working", error=err)}, T0 + 90)
    assert [(a["kind"], a["error"]) for a in out] == [("worker_stalled", err)]
    assert out[0]["text"] == f"stalled: dexter, {err}, 1m"
    assert "herdr agent prompt wA:pA" in out[0]["next"]
    # idle under a current stall is held back; the stall itself does not repeat
    tr2 = alerts.Tracker()
    _run(tr2, {"dexter": _inp("idle", DIRTY, error=err)}, T0)
    kinds = [a["kind"] for a in _run(tr2, {"dexter": _inp("idle", DIRTY, error=err)}, T0 + 700)]
    assert kinds == ["worker_stalled"]
    assert _run(tr2, {"dexter": _inp("idle", DIRTY, error=err)}, T0 + 800) == []
    # the error clears: a fresh sighting is a new episode
    _run(tr2, {"dexter": _inp("working")}, T0 + 801)
    _run(tr2, {"dexter": _inp("working", error=err)}, T0 + 802)
    assert [a["kind"] for a in _run(tr2, {"dexter": _inp("working", error=err)}, T0 + 900)] == \
        ["worker_stalled"]


def test_only_workers_are_watched_each_by_its_own_lead():
    tr = alerts.Tracker()
    idle = {ln: _inp("idle", DIRTY) for ln in LANES}
    _run(tr, idle, T0)
    out = _run(tr, idle, T0 + 600)
    assert sorted((a["lane"], a["lead"]) for a in out) == [("atlas", "phoenix"), ("dexter", "magnus")]
    assert alerts.evaluate(alerts.Tracker(), {}, LANES, idle, T0 + 9999, **TH) == []


# A lead under a lead (JJ): "you talk to Phoenix and Phoenix talks to its team."
# magnus -> phoenix -> {atlas, vega}, and vega -> orion one level deeper.
T_LIAISONS = {"magnus": []}
T_TEAMS = {"phoenix": ["atlas", "vega"], "vega": ["orion"]}


def _team_run(tr, inputs, t, lanes):
    return alerts.evaluate(tr, T_LIAISONS, lanes, inputs, t, teams=T_TEAMS, **TH)


def test_a_team_workers_alert_goes_to_its_team_lead_not_the_top_liaison():
    lanes = ["magnus", "phoenix", "atlas", "vega", "orion", "dexter"]
    idle = {ln: _inp("idle", DIRTY) for ln in lanes}
    tr = alerts.Tracker()
    _team_run(tr, idle, T0, lanes)
    out = _team_run(tr, idle, T0 + 600, lanes)
    assert sorted((a["lane"], a["lead"]) for a in out) == [
        ("atlas", "phoenix"), ("dexter", "magnus"), ("orion", "vega"),
        ("phoenix", "magnus"), ("vega", "phoenix")]
    by = {a["lane"]: a for a in out}
    assert "[from phoenix]" in by["atlas"]["next"]          # the nudge is phoenix's to send


@pytest.mark.parametrize("kind,state,error,at", [
    ("worker_blocked", "blocked", None, 300),
    ("worker_stalled", "working", "API Error: Connection error.", 90)])
def test_every_alert_kind_follows_the_team(kind, state, error, at):
    lanes = ["magnus", "phoenix", "atlas"]
    inp = {"atlas": _inp(state, error=error)}
    tr = alerts.Tracker()
    _team_run(tr, inp, T0, lanes)
    out = _team_run(tr, inp, T0 + at, lanes)
    assert [(a["kind"], a["lead"]) for a in out] == [(kind, "phoenix")]


def test_a_team_lead_with_no_lane_passes_the_alert_up_never_drops_it():
    # vega's lane is gone but the map still names it: orion's alert goes to phoenix; with phoenix gone
    # too, to the liaison. An alert addressed to a lane nobody runs would never be taken.
    tr = alerts.Tracker()
    lanes = ["magnus", "phoenix", "orion"]
    _team_run(tr, {"orion": _inp("blocked")}, T0, lanes)
    assert [a["lead"] for a in _team_run(tr, {"orion": _inp("blocked")}, T0 + 300, lanes)] == ["phoenix"]
    tr = alerts.Tracker()
    lanes = ["magnus", "orion"]
    _team_run(tr, {"orion": _inp("blocked")}, T0, lanes)
    assert [a["lead"] for a in _team_run(tr, {"orion": _inp("blocked")}, T0 + 300, lanes)] == ["magnus"]


def test_a_restart_never_fires_at_once():
    """KD5: a fresh tracker starts every episode now."""
    assert _run(alerts.Tracker(), {"dexter": _inp("idle", DIRTY)}, T0) == []


# ------------------------------------------------------------------ herdr pane ids

def test_pane_ids_come_from_the_same_pane_list():
    sample = {"result": {"panes": [
        {"agent": "claude", "agent_status": "idle", "label": "dexter", "pane_id": "wA:pA"},
        {"label": "shell", "pane_id": "wA:p9"}]}}
    assert fleet.parse_herdr_pane_ids(sample) == {"dexter": "wA:pA"}
    assert fleet.parse_herdr_pane_ids(None) == {}


# ------------------------------------------------------------------ AC4: the server's queue

class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


def _take(state, lane):
    async def go():
        resp = await server.handle_alerts_take(cast(Any, _Req(state, {"lane": lane})))
        return json.loads(cast(bytes, resp.body))
    return asyncio.run(go())


def test_server_queues_publishes_takes_and_drops_stale(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None, gate_enabled=False)
    tr = st.alert_tracker
    _run(tr, {"dexter": _inp("idle", DIRTY), "atlas": _inp("blocked")}, T0)
    server.queue_alerts(st, _run(tr, {"dexter": _inp("idle", DIRTY), "atlas": _inp("blocked")},
                                 T0 + 600))
    assert st.snapshot()["lane_alerts_pending"] == {"magnus": 1, "phoenix": 1}
    # Only a blocked or stalled worker wakes its lead (2026-11-11), so only those are counted here.
    assert st.snapshot()["lane_alerts_urgent"] == {"phoenix": 1}
    got = _take(st, "magnus")
    assert [a["kind"] for a in got["alerts"]] == ["worker_idle"]
    assert not any(k.startswith("_") for k in got["alerts"][0])
    assert _take(st, "magnus")["alerts"] == []
    # atlas went back to work before phoenix looked: its alert is dropped, not delivered
    _run(tr, {"dexter": _inp("idle", DIRTY), "atlas": _inp("working")}, T0 + 610)
    stale = _take(st, "phoenix")
    assert stale["alerts"] == [] and stale["dropped"] == 1
    assert st.snapshot()["lane_alerts_pending"] == {}


def test_the_queue_is_capped(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None, gate_enabled=False)
    server.queue_alerts(st, [{"lead": "magnus", "lane": f"w{i}", "kind": "worker_idle"}
                             for i in range(config.LIAISON_ALERTS_MAX + 5)])
    assert len(st.lane_alerts["magnus"]) == config.LIAISON_ALERTS_MAX
    assert st.lane_alerts["magnus"][0]["lane"] == "w5"


# ------------------------------------------------------------------ AC5/AC6: the lead's watch

class AlertFake(Fake):
    def __init__(self, statuses, alerts_=None, **kw):
        super().__init__(statuses, **kw)
        self.alerts = list(alerts_ or [])

    def request(self, session, path, payload=None):
        if path == "/alerts/take":
            self.posts.append((path, payload))
            out, self.alerts = self.alerts, []
            return {"alerts": out}
        return super().request(session, path, payload)


ALERT = {"kind": "worker_stalled", "lane": "dexter", "lead": "magnus", "state": "working",
         "for_s": 95, "text": "stalled: dexter, API Error: Connection error., 1m", "next": "nudge"}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_LIAISON_QUIET_S", raising=False)


def _args(**kw):
    base = {"session": "s", "since": 5, "force": False, "timeout": 0.5, "all_turns": False,
            "lane": "magnus", "idle": None, "context": True}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _lead_status(**kw):
    # magnus's clip played 20 s ago: under the 60 s auto-quiet, so only the alert can wake it
    return _status(liaisons={"magnus": ["dexter"]}, **kw)


def test_pending_alerts_wake_the_leads_watch(monkeypatch):
    """A server that predates `lane_alerts_urgent` cannot say which kind is pending, so every pending
    alert still wakes (absent is not "nothing urgent"): the watch never goes deaf on an old server."""
    fake = AlertFake([_lead_status(lane_alerts_pending={"magnus": 1})], alerts_=[ALERT],
                     turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 1, "an old server's pending alert did not wake the watch"
    assert out["reason"] == "alert" and out["alerts"] == [ALERT]
    take = [p for path, p in fake.posts if path == "/alerts/take"]
    # (it names the watch too, so the server keeps the alerts until this watch has printed them: test_handed_delivery)
    assert len(take) == 1 and take[0]["lane"] == "magnus" and take[0]["watch_id"]
    assert "--context" in out["next"] and "--idle" not in out["next"]


# ------------------------------------------------------------------ quiet wakes (2026-11-11)
# JJ, "yes, let's go with both": one lead had 662 wakes in 7 days that only
# re-armed the watch. An event the lead will not act on rides the next real wake instead of ending
# the wait. A hung worker still wakes at once: "whenever something's hung for a long time, I should know".

IDLE_ALERT = {"kind": "worker_idle", "lane": "dexter", "lead": "magnus", "state": "idle",
              "for_s": 610, "uncommitted": 2, "text": "idle: dexter, 10m, 2 uncommitted", "next": "ask"}
TEARDOWN = {"kind": "teardown_ready", "lane": "atlas", "lead": "magnus", "state": "idle",
            "for_s": 610, "uncommitted": 0, "text": "teardown ready: atlas", "next": "tear down"}
BLOCKED = {"kind": "worker_blocked", "lane": "dexter", "lead": "magnus", "state": "blocked",
           "for_s": 310, "text": "blocked: dexter, at a prompt", "next": "read it"}
TURN = {"id": 6, "session": "s", "text": "hey", "addressed": True, "final": True, "lane": "magnus"}


def test_idle_and_teardown_alerts_do_not_wake_and_ride_the_next_real_wake(monkeypatch):
    """Two quiet alerts pending from the first look; his turn arrives on the fourth poll. The watch
    holds until the turn, and the alerts come back with it."""
    s = _lead_status(lane_alerts_pending={"magnus": 2}, lane_alerts_urgent={})
    fake = AlertFake([s], alerts_=[IDLE_ALERT, TEARDOWN], turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 4, "a worker_idle / teardown_ready alert ended the wait on its own"
    assert out["reason"] == "turns"
    assert out["alerts"] == [IDLE_ALERT, TEARDOWN]


def test_quiet_alerts_ride_an_empty_heartbeat_too(monkeypatch):
    """Whatever exit comes next takes them — here the quiet ceiling — and they are not its reason."""
    s = _lead_status(lane_alerts_pending={"magnus": 1}, lane_alerts_urgent={})
    AlertFake([s], alerts_=[TEARDOWN]).install(monkeypatch)
    out = cli.cmd_watch(_args())
    assert out["reason"] == "quiet" and out["alerts"] == [TEARDOWN]


def test_a_blocked_worker_still_wakes_the_lead_at_once(monkeypatch):
    s = _lead_status(lane_alerts_pending={"magnus": 2}, lane_alerts_urgent={"magnus": 1})
    fake = AlertFake([s], alerts_=[TEARDOWN, BLOCKED], turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 1 and out["reason"] == "alert"
    assert out["alerts"] == [TEARDOWN, BLOCKED]


def test_a_turn_and_a_brief_still_wake_a_lead_at_once(monkeypatch):
    """The quiet events pending (an idle alert, a silence past LIAISON_QUIET_S) change nothing for
    the events that do wake: a turn on the first poll returns on the first poll, as does a brief."""
    monkeypatch.setattr(cli, "BRIEF_SETTLE_S", 0.0)
    played = {"magnus": {"clip": "clip-a", "played_at": NOW - 70}}
    s = _lead_status(lane_alerts_pending={"magnus": 1}, lane_alerts_urgent={},
                     lane_last_played=played)
    fake = AlertFake([s], alerts_=[IDLE_ALERT], turns_at={0: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 1 and out["reason"] == "turns" and out["alerts"] == [IDLE_ALERT]
    s = _lead_status(lane_alerts_pending={"magnus": 1}, lane_alerts_urgent={},
                     lane_last_played=played, lane_briefs_pending={"magnus": 1})
    fake = AlertFake([s], alerts_=[IDLE_ALERT],
                     briefs=[{"text": "[from dexter] done", "at": "x"}]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 1 and out["reason"] == "context" and out["alerts"] == [IDLE_ALERT]


def test_alerts_ride_back_with_turns(monkeypatch):
    turn = {"id": 6, "session": "s", "text": "hey", "addressed": True, "final": True, "lane": "magnus"}
    AlertFake([_lead_status(lane_alerts_pending={"magnus": 1})], alerts_=[ALERT],
              turns_at={0: [turn]}).install(monkeypatch)
    out = cli.cmd_watch(_args())
    assert out["reason"] == "turns" and out["alerts"] == [ALERT]


def test_a_reply_check_neither_wakes_on_nor_takes_alerts(monkeypatch):
    fake = AlertFake([_lead_status(lane_alerts_pending={"magnus": 1})], alerts_=[ALERT]).install(monkeypatch)
    out = cli.cmd_watch(_args(reply=True))
    assert "alerts" not in out and out["reason"] != "alert"
    assert not any(p == "/alerts/take" for p, _ in fake.posts)


def test_a_leads_watch_hears_his_silence_without_idle(monkeypatch):
    """FR7, as amended 2026-11-11: the lead's last clip played 70 s ago; no --idle; the 60 s default
    no longer ends the wait. The silence is reported as a fact (`idle_since`) on the next exit, once."""
    s = _lead_status(lane_last_played={"magnus": {"clip": "clip-a", "played_at": NOW - 70}})
    fake = AlertFake([s], turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 4, "the automatic lead idle ended the wait on its own"
    assert out["reason"] == "turns"
    assert out["idle_since"] == {"idle_s": 70.0, "anchor_clip": "clip-a"}
    assert ("/idle/fired", {"clip": "clip-a", "lane": "magnus"}) in fake.posts
    assert "anchor_clip" not in out and "auto_idle" not in out


def test_an_automatic_idle_rides_an_empty_heartbeat_as_a_fact(monkeypatch):
    s = _lead_status(lane_last_played={"magnus": {"clip": "clip-a", "played_at": NOW - 70}})
    AlertFake([s]).install(monkeypatch)
    out = cli.cmd_watch(_args())
    assert out["reason"] == "quiet" and out["idle_since"]["anchor_clip"] == "clip-a"
    assert out["next"].startswith("command-bridge watch") and "--idle" not in out["next"]


def test_a_silence_that_ended_during_the_wait_is_not_reported(monkeypatch):
    """vela, 2026-11-12: the silence after clip-a came due, then the lead spoke again (clip-b, 5 s ago),
    so the silence it would report had ended. The exit carries no `idle_since` and marks nothing fired."""
    due = _lead_status(lane_last_played={"magnus": {"clip": "clip-a", "played_at": NOW - 70}})
    ended = _lead_status(lane_last_played={"magnus": {"clip": "clip-b", "played_at": NOW - 5}})
    fake = AlertFake([due] * 4 + [ended]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls > 1, "the wait never looked again after the silence came due"
    assert out["reason"] == "quiet"
    assert "idle_since" not in out, "reported a silence that a newer clip had already ended"
    assert not any(p == "/idle/fired" for p, _ in fake.posts)


@pytest.mark.parametrize("after", [{"channel_open": False}, {"lane": "kepler"}], ids=["orb_off", "lane_switch"])
def test_a_silence_stops_being_reported_when_he_turns_the_orb_off_or_switches_lane(monkeypatch, after):
    played = {"magnus": {"clip": "clip-a", "played_at": NOW - 70}}
    fake = AlertFake([_lead_status(lane_last_played=played)] * 4
                     + [_lead_status(lane_last_played=played, **after)]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls > 1 and out["reason"] == "quiet"
    assert "idle_since" not in out
    assert not any(p == "/idle/fired" for p, _ in fake.posts)


def test_a_silence_still_due_reports_the_latest_look(monkeypatch):
    """Every look replaces the reading: the seconds keep counting, and a newer clip that is itself past
    the quiet threshold becomes the anchor reported and marked fired."""
    first = {"magnus": {"clip": "clip-a", "played_at": NOW - 70}}
    later = {"magnus": {"clip": "clip-a", "played_at": NOW - 90}}
    fake = AlertFake([_lead_status(lane_last_played=first)] * 4
                     + [_lead_status(lane_last_played=later)]).install(monkeypatch)
    assert cli.cmd_watch(_args(timeout=2.0))["idle_since"] == {"idle_s": 90.0, "anchor_clip": "clip-a"}
    newer = {"magnus": {"clip": "clip-b", "played_at": NOW - 65}}
    fake = AlertFake([_lead_status(lane_last_played=first)] * 4
                     + [_lead_status(lane_last_played=newer)]).install(monkeypatch)
    assert cli.cmd_watch(_args(timeout=2.0))["idle_since"] == {"idle_s": 65.0, "anchor_clip": "clip-b"}
    assert ("/idle/fired", {"clip": "clip-b", "lane": "magnus"}) in fake.posts
    assert not any(p == "/idle/fired" and b["clip"] == "clip-a" for p, b in fake.posts)


def test_an_explicit_idle_on_a_lead_still_wakes(monkeypatch):
    """The old behaviour stays available: a lead that has just asked him something passes --idle."""
    s = _lead_status(lane_last_played={"magnus": {"clip": "clip-a", "played_at": NOW - 70}})
    fake = AlertFake([s], turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(idle=65.0, timeout=2.0))
    assert fake.polls == 1 and out["reason"] == "idle" and out["anchor_clip"] == "clip-a"
    assert "idle_since" not in out and "auto_idle" not in out
    assert "--idle 65" in out["next"]


def test_auto_quiet_is_for_leads_only_and_can_be_turned_off(monkeypatch):
    played = {"magnus": {"clip": "clip-a", "played_at": NOW - 70}}
    AlertFake([_status(lane_last_played=played, liaisons={"phoenix": ["magnus"]})]).install(monkeypatch)
    assert cli.cmd_watch(_args())["reason"] == "quiet"            # magnus is a worker here
    monkeypatch.setenv("COMMAND_BRIDGE_LIAISON_QUIET_S", "0")
    AlertFake([_lead_status(lane_last_played=played)]).install(monkeypatch)
    assert cli.cmd_watch(_args())["reason"] == "quiet"
    monkeypatch.delenv("COMMAND_BRIDGE_LIAISON_QUIET_S")
    AlertFake([_lead_status(lane_last_played=played)]).install(monkeypatch)
    out = cli.cmd_watch(_args(idle=120.0))                        # explicit --idle wins
    assert out["reason"] == "quiet"


# ------------------------------------------------------------------ AC7: describe

def test_describe_documents_alerts_and_settings():
    text = json.dumps(cli.DESCRIBE)
    for needle in ("worker_idle", "teardown_ready", "worker_blocked", "worker_stalled", "lane_hung", "idle_since",
                   "COMMAND_BRIDGE_LIAISON_IDLE_S", "COMMAND_BRIDGE_LIAISON_BLOCKED_S",
                   "COMMAND_BRIDGE_LIAISON_STALL_S", "COMMAND_BRIDGE_LIAISON_QUIET_S",
                   "COMMAND_BRIDGE_LIAISON_HANG_S", "COMMAND_BRIDGE_LIAISON_HANG_JOB_S"):
        assert needle in text, needle
    watch = cli.DESCRIBE["commands"]["watch"]
    alerts_doc = watch["returns"]["alerts"]
    assert "only `worker_blocked`, `worker_stalled` and `lane_hung` wake" in alerts_doc
    assert "ride" in watch["returns"]["idle_since"]
    assert "auto_idle" not in json.dumps(watch), "a field the watch no longer returns"
