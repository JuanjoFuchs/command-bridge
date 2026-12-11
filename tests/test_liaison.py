"""Specs 037/038 — liaison mode: the liaisons speak to him and hold the camera; workers speak through them.

Drives the real canvas module (`_on_file_upsert`, `apply`), the real `/liaison`, `/say` and `/lane`
handlers and the real `_flush_lane_held`. No server is started. The page's grouping rule is run in
node against the same cases as `liaison.groups`, so the two cannot drift.
"""
import asyncio
import json
import pathlib
import queue
import re
import shutil
import subprocess
from typing import Any

import pytest

from command_bridge import alerts, liaison, server
from command_bridge.canvas import server as canvas

LEAD = "magnuslz"
LEAD2 = "phoenixlz"
WORKER = "atlaslz"
OTHER = "siriuslz"
PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
UI = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
ALL = (LEAD, LEAD2, WORKER, OTHER)


@pytest.fixture(autouse=True)
def _clean_canvas():
    def clear():
        for d in (canvas._lanes, canvas._look_held, canvas._point, canvas._geometry, canvas._viewport):
            for n in ALL:
                d.pop(n, None)
        canvas.set_liaisons(None)
        canvas.set_liaisons(None, session="t")       # the fixture session's own canvas (spec 059)
    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode("utf-8") * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token="tok")
    st.lanes = server.lanes_mod.LaneRegistry(LEAD)
    for n in (LEAD2, WORKER, OTHER):
        st.lanes.add(n)
    st.lanes.switch(LEAD)
    st.channel_open = True
    st.cues_enabled = False
    canvas.set_live(LEAD)
    return st


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self.remote = "127.0.0.1"
        self.headers = {}
        self.query = {"token": "tok"}
        self.cookies = {}
        self._body = body

    async def json(self):
        return self._body


def _post(handler, state, body) -> Any:
    resp: Any = asyncio.run(handler(_Req(state, body)))   # type: ignore[arg-type]
    return resp.status, json.loads(resp.body)


def _on(state, liaisons=None):
    return _post(server.handle_liaison, state, {"on": True, "liaisons": liaisons or {LEAD: [], LEAD2: [WORKER]}})


# ------------------------------------------------------------------ the rules (pure)

def test_parse_and_who_speaks_for_whom():                              # 038 FR1
    m = liaison.parse(["magnus", "phoenix=atlas,vega"])
    assert m == {"magnus": [], "phoenix": ["atlas", "vega"]}
    assert liaison.liaison_for(m, "vega") == "phoenix"
    assert liaison.liaison_for(m, "sirius") == "magnus"        # unclaimed → the first liaison
    assert liaison.liaison_for(m, "phoenix") == "phoenix"
    assert liaison.liaison_for({}, "sirius") is None
    with pytest.raises(ValueError):
        liaison.parse(["magnus=atlas", "phoenix=atlas"])           # claimed twice


def test_groups_cover_every_lane_once():                               # 038 FR2
    m = {"magnus": [], "phoenix": ["atlas", "vega"]}
    g = liaison.groups(m, ["magnus", "sirius", "atlas", "phoenix", "vega", "rigel"])
    assert g == [{"lead": "magnus", "workers": ["sirius", "rigel"]},
                 {"lead": "phoenix", "workers": ["atlas", "vega"]}]


def test_the_single_liaison_file_of_spec_037_still_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    pathlib.Path(liaison.path("t")).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(liaison.path("t")).write_text('{"lane": "magnus"}', encoding="utf-8")
    assert liaison.load("t") == {"magnus": []}


def _js_function(src, name):
    start = src.index(f"function {name}(")
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_page_groups_exactly_like_the_server():                    # 038 FR2
    cases = [({"magnus": [], "phoenix": ["atlas", "vega"]}, ["magnus", "sirius", "atlas", "phoenix", "vega"], {}),
             ({"magnus": ["dexter"]}, ["dexter", "magnus", "orion"], {}),
             ({}, ["a", "b"], {}),
             # teams: mira under phoenix under aria → aria's group; nova's team lead unclaimed → magnus
             ({"magnus": [], "aria": ["phoenix"]}, ["magnus", "aria", "phoenix", "mira", "nova", "orion"],
              {"phoenix": ["mira"], "orion": ["nova"]})]
    js = _js_function(UI, "teamParents") + "\n" + _js_function(UI, "liaisonGroups") \
        + "\nconst cases = " + json.dumps(cases) + ";\n" \
        "console.log(JSON.stringify(cases.map(([m, l, t]) => liaisonGroups(l, m, t))));"
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    assert json.loads(out) == [liaison.groups(m, lane, t) for m, lane, t in cases]


# ------------------------------------------------------------------ teams (2026-10-27)
# JJ: "Mira should be under Phoenix" · "you talk to Phoenix, right? And Phoenix controls
# Mira." A team lead is a worker that leads workers; it is not a liaison and never speaks to him.

def test_parse_all_reads_teams_with_a_colon():
    assert liaison.parse_all(["magnus", "phoenix:mira,nova"]) == ({"magnus": []}, {"phoenix": ["mira", "nova"]})
    # order-free: the team may come before the liaison that holds its lead, and teams nest
    assert liaison.parse_all(["phoenix:mira", "mira:orion", "aria=phoenix", "magnus"]) == \
        ({"aria": ["phoenix"], "magnus": []}, {"phoenix": ["mira"], "mira": ["orion"]})
    assert liaison.parse(["magnus", "phoenix:mira"]) == {"magnus": []}     # the liaison half


@pytest.mark.parametrize("specs", [
    ["magnus=phoenix:mira"],                 # mixes = and :
    ["phoenix:mira"],                        # no liaison above it
    ["magnus", "magnus:mira"],               # a liaison leading a team is `magnus=mira`
    ["magnus", "phoenix:"],                  # a team with no workers
    ["magnus", ":mira"],                     # no team lead
    ["magnus", "phoenix:mira", "aria:mira"],  # mira claimed twice
    ["magnus=mira", "phoenix:mira"],         # claimed by a liaison and a team
    ["magnus", "phoenix:mira", "phoenix:nova"],   # the same team lead twice
    ["magnus", "phoenix:mira", "mira:phoenix"],   # a cycle
    ["magnus", "phoenix:magnus"],            # a liaison inside a team
])
def test_parse_all_refuses_a_bad_team(specs):
    with pytest.raises(ValueError):
        liaison.parse_all(specs)


def test_a_team_worker_is_spoken_for_by_the_top_liaison():
    m, t = {"magnus": [], "aria": ["phoenix"]}, {"phoenix": ["mira"], "mira": ["orion"], "kepler": ["nova"]}
    assert liaison.liaison_for(m, "mira", t) == "aria"            # phoenix's liaison, not phoenix
    assert liaison.liaison_for(m, "orion", t) == "aria"           # two levels down
    assert liaison.liaison_for(m, "nova", t) == "magnus"          # its team lead unclaimed → the first
    assert liaison.liaison_for(m, "mira") == "magnus"             # without teams: the old rule
    assert liaison.is_worker(m, "phoenix") and liaison.team_lead(t, "orion") == "mira"
    # a cycle (never parsed, but a hand-edited file) does not hang
    assert liaison.liaison_for(m, "x", {"x": ["y"], "y": ["x"]}) == "magnus"


def test_teams_round_trip_and_an_old_file_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    liaison.save("t", {"magnus": ["phoenix"]}, {"phoenix": ["mira", "nova"]})
    assert liaison.load("t") == {"magnus": ["phoenix"]}
    assert liaison.load_teams("t") == {"phoenix": ["mira", "nova"]}
    liaison.save("t", {"magnus": []})
    assert json.loads(pathlib.Path(liaison.path("t")).read_text(encoding="utf-8")) == {"liaisons": {"magnus": []}}
    assert liaison.load_teams("t") == {}                          # a pre-teams file: no teams
    pathlib.Path(liaison.path("t")).write_text('{"lane": "magnus"}', encoding="utf-8")
    assert liaison.load_teams("t") == {} and liaison.load("t") == {"magnus": []}


def test_teams_without_dissolves_a_gone_team_lead():
    t = {"phoenix": ["mira", "nova"], "mira": ["orion"]}
    assert liaison.teams_without(t, "phoenix") == {"mira": ["orion"]}
    assert liaison.teams_without(t, "orion") == {"phoenix": ["mira", "nova"]}   # mira's team, emptied, goes


def test_the_server_persists_broadcasts_and_refuses_a_team_worker(state, monkeypatch):
    MIRA = "miralz"
    state.lanes.add(MIRA)
    sent: list = []

    async def capture(_state, msg):
        sent.append(msg)
    monkeypatch.setattr(server, "_broadcast_json", capture)
    status, body = _post(server.handle_liaison, state,
                         {"on": True, "liaisons": {LEAD: [], LEAD2: [WORKER]}, "teams": {WORKER: [MIRA]}})
    assert status == 200 and body["teams"] == {WORKER: [MIRA]}
    assert body["groups"] == [{"lead": LEAD, "workers": [OTHER]}, {"lead": LEAD2, "workers": [WORKER, MIRA]}]
    assert {"type": "liaison", "liaisons": {LEAD: [], LEAD2: [WORKER]}, "teams": {WORKER: [MIRA]}} in sent
    assert state.snapshot()["teams"] == {WORKER: [MIRA]}
    assert server.TunnelState("t", token="tok").teams == {WORKER: [MIRA]}     # survives a restart
    # the team worker's say: refused naming the TOP liaison, its remedy a brief to its team lead
    status, body = _post(server.handle_say, state, {"text": "mira here", "lane": MIRA})
    assert status == 409 and body["liaison"] == LEAD2 and body["team_lead"] == WORKER
    assert f"brief --session t --lane {WORKER}" in body["remedy"]
    # the team lead is still a worker: refused naming its liaison
    assert _post(server.handle_say, state, {"text": "atlas", "lane": WORKER})[1]["liaison"] == LEAD2
    # a brief to the team lead is queued (brief is never refused by liaison mode)
    assert _post(server.handle_brief, state, {"lane": WORKER, "text": f"[from {MIRA}] done"})[0] == 200
    assert {"type": "brief", "from": MIRA, "to": WORKER} in sent
    # removing the team lead dissolves its team; off clears it
    assert _post(server.handle_lane, state, {"action": "remove", "name": WORKER})[0] == 200
    assert state.teams == {} and liaison.load_teams("t") == {}
    assert _post(server.handle_liaison, state, {"on": False})[1]["teams"] == {}


def test_the_server_refuses_a_bad_team(state):
    status, body = _post(server.handle_liaison, state, {"on": True, "liaisons": {LEAD: []}, "teams": {LEAD: [WORKER]}})
    assert status == 400 and body["code"] == "bad_request" and "remedy" in body
    status, body = _post(server.handle_liaison, state, {"on": True, "liaisons": {LEAD: []}, "teams": {WORKER: ["ghost"]}})
    assert status == 400 and body["code"] == "unknown_lane"


def test_describe_documents_the_team_syntax():
    from command_bridge import cli
    d = cli.DESCRIBE["commands"]["liaison"]
    assert "TEAMLEAD:WORKER[,...]" in d["args"] and "phoenix:mira,nova" in d["args"]["TEAMLEAD:WORKER[,...]"]
    assert "teams" in d["returns"]


# ------------------------------------------------------------------ the server

def test_liaisons_persist_and_are_reported(state):                      # AC1
    status, body = _on(state)
    assert status == 200 and body["liaisons"] == {LEAD: [], LEAD2: [WORKER]}
    assert body["groups"] == [{"lead": LEAD, "workers": [OTHER]}, {"lead": LEAD2, "workers": [WORKER]}]
    snap = state.snapshot()
    assert snap["liaison"] == LEAD and snap["liaisons"] == {LEAD: [], LEAD2: [WORKER]}
    assert server.TunnelState("t", token="tok").liaisons == {LEAD: [], LEAD2: [WORKER]}
    assert _post(server.handle_liaison, state, {"on": False})[1]["liaisons"] == {}
    assert liaison.load("t") == {}


def test_the_037_single_lane_form_still_works(state):
    assert _post(server.handle_liaison, state, {"on": True, "lane": LEAD})[1]["liaisons"] == {LEAD: []}


def test_an_unknown_lane_is_refused(state):                            # AC1
    status, body = _on(state, {"nobody": []})
    assert status == 400 and body["code"] == "unknown_lane"


def test_an_edit_never_moves_the_camera_in_liaison_mode(state):   # 037 AC2 / 038 FR3
    # Liaison mode is per session (spec 059 FR7): watch THIS session's canvas.
    cv = canvas.state(state.session)
    q: queue.Queue = queue.Queue()
    cv.subscribers.append(q)
    try:
        _on(state)
        canvas._on_file_upsert(LEAD, {"id": "plan", "kind": "markdown", "content": "# x", "file": "plan.md"},
                               session=state.session)
        canvas._on_file_upsert(LEAD2, {"id": "p2", "kind": "markdown", "content": "# y", "file": "p2.md"},
                               session=state.session)
    finally:
        cv.subscribers.remove(q)
    sent = [q.get_nowait() for _ in range(q.qsize())]
    frames = [p for ev, p in sent if ev == "frame"]
    assert frames and not any(p.get("focus") for p in frames)
    assert LEAD2 not in cv.look_held


def test_only_liaisons_move_the_camera(state):                         # 037 AC3
    _on(state)
    s = state.session                                  # liaison mode is this session's (spec 059 FR7)
    canvas.set_live(LEAD, session=s)
    canvas.apply("/frame", {"id": "plan", "kind": "markdown", "content": "# x", "lane": LEAD}, s)
    code, body = canvas.apply("/point", {"selector": "plan", "look": True, "lane": WORKER}, s)
    assert code == 409 and body["code"] == "liaison_mode"
    assert canvas.apply("/look", {"id": "plan", "lane": OTHER}, s)[0] == 409
    code, body = canvas.apply("/point", {"selector": "plan", "look": True, "lane": LEAD}, s)
    assert code == 200 and body["look"] is True


def test_a_workers_say_is_refused_naming_its_liaison(state, monkeypatch):     # 037 AC4 / 038 FR1
    called = []
    monkeypatch.setattr(server.tts, "synthesize", lambda *a, **k: called.append(1) or (b"\0\0", 22050))
    _on(state)
    status, body = _post(server.handle_say, state, {"text": "atlas here", "lane": WORKER})
    assert status == 409 and body["code"] == "liaison_mode" and body["liaison"] == LEAD2
    assert f"brief --session t --lane {LEAD2}" in body["remedy"]
    status, body = _post(server.handle_say, state, {"text": "sirius here", "lane": OTHER})
    assert status == 409 and body["liaison"] == LEAD                  # unclaimed → the first liaison
    assert called == []


def test_a_workers_held_clips_stay_held(state):                        # 037 AC4
    asyncio.run(server._speak(state, "atlas result", None, lane=WORKER))   # held: off-lane
    assert state.lane_held.get(WORKER)
    _on(state)
    assert asyncio.run(server._flush_lane_held(state, WORKER)) == 0
    assert state.lane_held.get(WORKER)


def test_removing_a_leads_lanes_leaves_no_group_behind(state):
    # JJ: "now that you have removed Phoenix and their team, for some reason your
    # lane has not redrawn to take the full width". `lane remove` left {phoenix: [atlas]} behind,
    # and the page kept a column for a lead that no longer exists.
    _on(state, {LEAD: [], LEAD2: [WORKER]})
    assert _post(server.handle_lane, state, {"action": "remove", "name": WORKER})[0] == 200
    assert state.liaisons == {LEAD: [], LEAD2: []}                      # gone as a worker
    assert _post(server.handle_lane, state, {"action": "remove", "name": LEAD2})[0] == 200
    assert state.liaisons == {LEAD: []}                                 # gone as a lead
    assert liaison.load("t") == {LEAD: []}                              # and on disk
    assert server.TunnelState("t", token="tok").liaisons == {LEAD: []}


def _alert(lead, lane, kind="worker_blocked"):
    return {"kind": kind, "lane": lane, "lead": lead, "state": "blocked", "text": f"blocked: {lane}",
            "next": f"... `command-bridge brief --lane {lane} \"[from {lead}] status?\"` ...",
            "_since": 1_800_000_000.0}


def _team_on(state):
    # LEAD the liaison; LEAD2 a worker leading WORKER (a team); WORKER leading OTHER one level deeper.
    return _post(server.handle_liaison, state, {"on": True, "liaisons": {LEAD: []},
                                                "teams": {LEAD2: [WORKER], WORKER: [OTHER]}})


def test_removing_a_team_lead_hands_its_queued_alerts_to_whoever_now_hears_that_worker(state):
    # mizar's gap on 2e1f37d (vela, 2026-11-13 11:26): an alert already queued for a team lead whose
    # lane is then removed sat in lane_alerts[that lead], where no watch would ever take it.
    assert _team_on(state)[0] == 200
    state.lane_alerts = {LEAD2: [_alert(LEAD2, WORKER)]}
    assert _post(server.handle_lane, state, {"action": "remove", "name": LEAD2})[0] == 200
    assert LEAD2 not in state.lane_alerts
    moved = state.lane_alerts[LEAD]
    assert [(a["lane"], a["lead"]) for a in moved] == [(WORKER, LEAD)]
    assert f"[from {LEAD2}]" not in moved[0]["next"]
    assert state.snapshot()["lane_alerts_pending"] == {LEAD: 1}
    assert state.snapshot()["lane_alerts_urgent"] == {LEAD: 1}      # a blocked worker still wakes


def test_a_nested_team_leads_queue_goes_where_its_workers_now_report(state):
    # WORKER leads OTHER; WORKER goes, its team dissolves, so OTHER falls back to the liaison rules —
    # the same lead the next alert about OTHER will name.
    assert _team_on(state)[0] == 200
    state.lane_alerts = {WORKER: [_alert(WORKER, OTHER, "worker_idle")]}
    _post(server.handle_lane, state, {"action": "remove", "name": WORKER})
    assert [(a["lane"], a["lead"]) for a in state.lane_alerts[LEAD]] == [(OTHER, LEAD)]
    assert f"[from {LEAD}]" in state.lane_alerts[LEAD][0]["next"]      # the nudge is re-signed
    assert WORKER not in state.lane_alerts


def test_handed_up_alerts_join_the_queue_behind_what_is_there_and_keep_the_cap(state):
    assert _team_on(state)[0] == 200
    cap = server.config.LIAISON_ALERTS_MAX
    state.lane_alerts = {LEAD: [_alert(LEAD, f"old{i}", "worker_idle") for i in range(cap - 1)],
                         LEAD2: [_alert(LEAD2, WORKER), _alert(LEAD2, WORKER, "worker_stalled")]}
    _post(server.handle_lane, state, {"action": "remove", "name": LEAD2})
    q = state.lane_alerts[LEAD]
    assert len(q) == cap and q[-1]["kind"] == "worker_stalled" and q[0]["lane"] == "old1"


def test_an_alert_about_the_removed_lane_itself_goes_with_it(state):
    # Nobody needs to hear that a lane he just tore down went idle.
    assert _team_on(state)[0] == 200
    state.lane_alerts = {LEAD: [_alert(LEAD, LEAD2, "worker_idle"), _alert(LEAD, OTHER)]}
    _post(server.handle_lane, state, {"action": "remove", "name": LEAD2})
    assert [a["lane"] for a in state.lane_alerts[LEAD]] == [OTHER]


def test_a_moved_alert_keeps_its_facts_and_its_episode_and_refreshes_its_age():
    # mizar's gap (a) on 3d3ebaa: pin what the move carries. `_since` must survive or the tracker
    # drops it as stale at take; `for_s` is how long the worker has been stuck NOW.
    since = 1_800_000_000.0
    q = {LEAD2: [{"kind": "worker_stalled", "lane": WORKER, "lead": LEAD2, "state": "working",
                  "for_s": 90, "pane": "wA:p7", "error": "API Error: Connection error.",
                  "text": "x", "next": "y", "_since": since},
                 {"kind": "worker_idle", "lane": OTHER, "lead": LEAD2, "state": "idle",
                  "for_s": 600, "uncommitted": 3, "text": "x", "next": "y", "_since": since}]}
    out = alerts.hand_up(q, LEAD2, {LEAD: []}, {}, [LEAD, WORKER, OTHER], since + 1000)
    stalled, idle = out[LEAD]
    assert (stalled["kind"], stalled["lane"], stalled["state"], stalled["pane"], stalled["error"],
            stalled["_since"], stalled["for_s"]) == (
        "worker_stalled", WORKER, "working", "wA:p7", "API Error: Connection error.", since, 1000)
    assert (idle["uncommitted"], idle["for_s"], idle["_since"]) == (3, 1000, since)
    assert "pane" not in idle                                  # none before, none invented
    assert f"[from {LEAD}]" in idle["next"] and stalled["text"].startswith("stalled: ")


def test_ending_liaison_mode_clears_every_leads_queue(state):
    # mizar's gap (b) on 3d3ebaa: with the mode off nobody is a lead, but a queued blocked alert still
    # counted as urgent and could wake an ex-team-lead's watch for an alert dropped as stale on take.
    assert _team_on(state)[0] == 200
    state.lane_alerts = {LEAD: [_alert(LEAD, LEAD2)], LEAD2: [_alert(LEAD2, WORKER)],
                         WORKER: [_alert(WORKER, OTHER)]}
    assert _post(server.handle_liaison, state, {"on": False})[0] == 200
    assert state.lane_alerts == {}
    snap = state.snapshot()
    assert not snap["lane_alerts_pending"] and not snap["lane_alerts_urgent"]


def test_removing_the_last_liaison_clears_a_team_leads_queue_too(state):
    # mizar FAIL on 50f0cf4 (vela, 11:51): liaisons {phoenix: []}, teams {sirius: [atlas]}, sirius holds
    # a blocked alert about atlas, remove phoenix -> the mode ends but {sirius: 1} stayed pending/urgent.
    assert _post(server.handle_liaison, state, {"on": True, "liaisons": {LEAD2: []},
                                                "teams": {OTHER: [WORKER]}})[0] == 200
    state.lane_alerts = {OTHER: [_alert(OTHER, WORKER)]}
    assert _post(server.handle_lane, state, {"action": "remove", "name": LEAD2})[0] == 200
    assert state.liaisons == {}
    assert state.lane_alerts == {}
    snap = state.snapshot()
    assert not snap["lane_alerts_pending"] and not snap["lane_alerts_urgent"]


def test_removing_the_last_liaison_drops_its_queue_with_the_mode(state):
    _on(state, {LEAD2: [WORKER]})
    state.lane_alerts = {LEAD2: [_alert(LEAD2, WORKER)]}
    _post(server.handle_lane, state, {"action": "remove", "name": LEAD2})
    assert state.liaisons == {} and state.lane_alerts == {}


def test_removing_the_last_liaison_ends_liaison_mode(state):
    _on(state, {LEAD2: [WORKER]})
    _post(server.handle_lane, state, {"action": "remove", "name": LEAD2})
    assert state.liaisons == {} and liaison.load("t") == {}


def test_he_cannot_switch_to_a_worker(state):                          # 038 FR2
    _on(state)
    status, body = _post(server.handle_lane, state, {"action": "switch", "name": WORKER})
    assert status == 409 and body["liaison"] == LEAD2
    assert state.lanes.current == LEAD
    assert _post(server.handle_lane, state, {"action": "switch", "name": LEAD2})[0] == 200
    assert state.lanes.current == LEAD2


# ------------------------------------------------------------------ the pages

def test_the_canvas_lets_an_explicit_look_win():                       # 037 AC5
    # point --look, look, zoom; each names itself as what supersedes a look still waiting
    for call in ('explicitCamera(msg.replay ? "replay" : "point");', 'explicitCamera(msg.replay ? "replay" : "look");',
                 'explicitCamera("zoom");'):
        assert call in PAGE, call
    assert 'liveCardEl(String(selector).replace(/^[#.]/, "")) || cardEl(selector)' in PAGE
    assert "lookWhenShown = { el, margin };" in PAGE


def test_a_worker_card_is_a_name_and_working_or_idle():                # 038 FR2
    block = UI[UI.index("if (isWorker(row.name)) {"):UI.index("b.className = \"laneorb\" + (row.live")]
    assert "b.append(wn, wst);" in block and "return b;" in block
    for absent in ("wave", "laneopen", "lanetimer", "lanewait"):
        assert absent not in block
    assert "b.disabled = true;" in block
    assert "if (isWorker(name)) return;" in UI           # switchLane
    assert re.search(r"/\^\(idle\|listening\|off\|waiting\|asleep\)\$/", UI)
