"""Spec 060 — the work view: the agent tree on the left of the repo canvas.

The geometry and the brief routes are pure functions of the page, run under node so the shape the
page draws is the shape asserted here (the page's own source, not a copy).
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import cli, server

UI = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _js_function(src, name):
    start = src.index(f"function {name}(")
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _run(body):
    js = "\n".join(_js_function(UI, n) for n in ("teamParents", "liaisonGroups", "liaisonTree", "wvTree",
                                                 "wvGeom", "wvBandOrder", "wvRoute", "crewOrder")) \
        + "\nconst F = {};\nlet liaisonTeams = {};\n" + body
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)


TWO_LEADS = {"magnus": ["rigel", "dexter", "bellatrix"], "phoenix": ["atlas", "vega"]}
LANES = ["magnus", "rigel", "dexter", "bellatrix", "phoenix", "atlas", "vega"]


@node
@pytest.mark.parametrize("W", [1580, 390])
def test_every_lead_is_a_root_and_every_row_ends_flush(W):                # FR1 / AC2
    out = _run(f"let lanes = {json.dumps(LANES)}, liaisons = {json.dumps(TWO_LEADS)};\n"
               f"const t = wvTree(); console.log(JSON.stringify({{t, g: wvGeom({W}, t)}}));")
    t, pos = out["t"], out["g"]["pos"]
    assert t["roots"] == ["magnus", "phoenix"]
    assert "phoenix" not in t["parent"]                         # a promoted lead has no line back
    assert pos["magnus"]["x0"] == pos["phoenix"]["x0"]           # both at the left edge
    assert {pos[w]["x0"] for w in ("rigel", "dexter", "atlas")} == {pos["magnus"]["x0"] + out["g"]["IND"]}
    assert len({round(p["x0"] + p["w"], 3) for p in pos.values()}) == 1   # right edges flush
    rows = sorted(pos.values(), key=lambda p: p["y0"])
    assert all(a["y0"] + a["h"] <= b["y0"] for a, b in zip(rows, rows[1:], strict=False))   # no overlap
    assert pos["magnus"]["h"] > pos["rigel"]["h"]                # a lead is a card, a worker a chip


@node
def test_no_liaisons_means_every_lane_is_a_root():                     # FR1
    out = _run('let lanes = ["a", "b", "c"], liaisons = {};\nconsole.log(JSON.stringify(wvTree()));')
    assert out == {"roots": ["a", "b", "c"], "kids": {}, "parent": {}}


@node
def test_a_brief_runs_from_under_its_lead_into_the_worker_and_not_between_roots():   # FR2 / AC2
    out = _run(f"let lanes = {json.dumps(LANES)}, liaisons = {json.dumps(TWO_LEADS)};\n"
               "const t = wvTree(), g = wvGeom(1580, t);\n"
               "console.log(JSON.stringify({g, down: wvRoute(g, t, 'magnus', 'dexter'),\n"
               "  up: wvRoute(g, t, 'bellatrix', 'magnus'), across: wvRoute(g, t, 'magnus', 'atlas')}));")
    pos, down, up = out["g"]["pos"], out["down"], out["up"]
    m, d = pos["magnus"], pos["dexter"]
    assert down[0] == [m["x0"] + out["g"]["IND"] / 2, m["y0"] + m["h"]]   # leaves from under the lead
    assert down[-1] == [d["x0"], d["y"]]                                  # lands on the chip's edge
    assert up[0] == [pos["bellatrix"]["x0"], pos["bellatrix"]["y"]] and up[-1] == down[0]
    assert out["across"] == []                                            # two trees share no line


def test_the_page_handles_the_brief_event_and_keeps_only_the_newest_no_repo_files():   # FR2 / FR4
    assert 'msg.type === "brief"' in UI and "wvBrief(msg.from, msg.to);" in UI
    assert "NOREPO_KEEP: 2," in UI and "nr.slice(F.NOREPO_KEEP)" in UI
    assert "function liaisonGeom(" not in UI and "function fleetRowGeom(" not in UI   # the row is gone


def test_describe_names_the_page_event():                              # AC3
    assert "spec 060" in json.dumps(cli.DESCRIBE["commands"]["brief"])


# ------------------------------------------------------------------ teams: a worker leading workers
# JJ, 2026-10-27 10:48: "Mira should be under Phoenix" · 10:49: "Phoenix controls Mira". Phoenix is not
# promoted (10-26 16:29: "it is under Magnus"), so it stays a worker under magnus, its team one deeper.

TEAM_LANES = ["magnus", "rigel", "phoenix", "mira", "nova", "dexter"]
TEAM_SETUP = (f"let lanes = {json.dumps(TEAM_LANES)}, liaisons = {json.dumps({'magnus': []})};\n"
              "liaisonTeams = {phoenix: ['mira', 'nova']};\n")


@node
@pytest.mark.parametrize("W", [1580, 390])
def test_a_team_nests_one_level_under_its_team_lead(W):
    out = _run(TEAM_SETUP + f"const t = wvTree(); console.log(JSON.stringify({{t, g: wvGeom({W}, t)}}));")
    t, g = out["t"], out["g"]
    pos, IND = g["pos"], g["IND"]
    assert t["roots"] == ["magnus"]                                 # phoenix is not a second root
    assert t["kids"]["magnus"] == ["rigel", "phoenix", "dexter"]
    assert t["kids"]["phoenix"] == ["mira", "nova"]
    assert t["parent"]["mira"] == "phoenix" and t["parent"]["phoenix"] == "magnus"
    assert [r["lane"] for r in g["rows"]] == ["magnus", "rigel", "phoenix", "mira", "nova", "dexter"]
    assert pos["phoenix"]["depth"] == 1 and pos["mira"]["depth"] == 2 and pos["nova"]["depth"] == 2
    assert pos["mira"]["x0"] == pos["phoenix"]["x0"] + IND == pos["magnus"]["x0"] + 2 * IND
    assert len({round(p["x0"] + p["w"], 3) for p in pos.values()}) == 1   # still flush on the right
    rows = sorted(pos.values(), key=lambda p: p["y0"])
    assert all(a["y0"] + a["h"] <= b["y0"] for a, b in zip(rows, rows[1:], strict=False))


@node
def test_a_brief_travels_two_levels_through_the_team_lead():
    out = _run(TEAM_SETUP + "const t = wvTree(), g = wvGeom(1580, t);\n"
               "console.log(JSON.stringify({g, down: wvRoute(g, t, 'magnus', 'mira'),\n"
               "  hop: wvRoute(g, t, 'phoenix', 'mira')}));")
    pos, IND, down, hop = out["g"]["pos"], out["g"]["IND"], out["down"], out["hop"]
    m, p, mi = pos["magnus"], pos["phoenix"], pos["mira"]
    assert down[0] == [m["x0"] + IND / 2, m["y0"] + m["h"]]            # leaves from under magnus
    assert [p["x0"], p["y"]] in down                                   # into phoenix's chip ...
    assert [p["x0"] + IND / 2, p["y0"] + p["h"]] in down               # ... out from under it
    assert down[-1] == [mi["x0"], mi["y"]] == hop[-1]                  # lands on mira
    assert hop[0] == [p["x0"] + IND / 2, p["y0"] + p["h"]]


@node
def test_the_crew_strip_orders_a_team_after_its_lead():
    out = _run(TEAM_SETUP + "console.log(JSON.stringify([crewOrder(lanes, liaisons, liaisonTeams),\n"
               "  crewOrder(lanes, liaisons), crewOrder(lanes, {}, liaisonTeams)]));")
    assert out[0] == ["magnus", "rigel", "phoenix", "mira", "nova", "dexter"]
    assert out[1] == TEAM_LANES                                         # no teams: registration order
    assert out[2] == TEAM_LANES                                         # no liaisons: no hierarchy


@node
def test_a_team_whose_lead_is_absent_falls_back_under_the_liaison():
    out = _run('let lanes = ["magnus", "mira"], liaisons = {magnus: []};\n'
               "liaisonTeams = {phoenix: ['mira']};\nconsole.log(JSON.stringify(wvTree()));")
    assert out["kids"] == {"magnus": ["mira"]} and out["parent"] == {"mira": "magnus"}


# ------------------------------------------------------------------ the phone: dots in the top bar
# JJ, 2026-10-28 10:30: "making the tree horizontal instead, and reclaiming the top bar, because what we
# have is height, not width" · 11:20: "your idea of using dots? With the colours, but on horizontal mode."
# In phone portrait each card is a dot in the header, in the tree's reading order, a gap between teams.


@node
def test_the_band_reads_the_tree_in_order_with_a_gap_before_each_team():
    out = _run(f"let lanes = {json.dumps(LANES)}, liaisons = {json.dumps(TWO_LEADS)};\n"
               "console.log(JSON.stringify(wvBandOrder(wvTree())));")
    assert [o["lane"] for o in out] == ["magnus", "rigel", "dexter", "bellatrix", "phoenix", "atlas", "vega"]
    assert [o["lane"] for o in out if o["brk"]] == ["phoenix"]          # the gap comes before a second lead
    out = _run(TEAM_SETUP + "console.log(JSON.stringify(wvBandOrder(wvTree())));")
    assert [(o["lane"], o["depth"]) for o in out] == [("magnus", 0), ("rigel", 1), ("phoenix", 1),
                                                      ("mira", 2), ("nova", 2), ("dexter", 1)]
    assert not any(o["brk"] for o in out)                                # one lead: one flow


def test_the_band_is_gated_on_the_phone_portrait_query():
    q = "(max-width:759.98px) and (orientation: portrait), (max-width:559.98px)"
    assert f'const WV_PHONE_Q = "{q}";' in UI and f"@media {q}" in UI   # the same query as the CSS
    # 12:23: the dots sit on the repo canvas, not in the top bar — the live node stays on the stage
    assert "head.insertBefore($orbs, $headctl)" not in UI
    assert "body.fleet.wvband #stage #orbs" in UI and "body.fleet.wvband #head h1" not in UI


def test_the_page_reads_teams_from_the_server_and_the_fixture():
    assert UI.count("liaisonTeams = msg.teams || {};") == 2              # ready + liaison broadcast
    assert "teams: s.teams || {}" in UI and "worktree3: {" in UI


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_dot_holds_its_state_through_a_flap():
    """JJ, 2026-10-28 14:41, on the phone: "There is this weird jitter or flickering that I see in the
    dots right now. All of the dots flickering between filled and empty." A dot shows a new state only
    once it has held for WV_DOT_HOLD_MS; the first reading shows at once, and waiting (a raised hand)
    is never delayed. Runs the page's own `wvSettle`, so the Python-string escaping is what ships."""
    html = UI
    js = (_js_function(html, "wvSettle") + "\nconst H = 1200, m = {}, out = [];\n"
          "out.push(wvSettle(m, 'a', 'idle', 0, H));\n"          # first reading: shown now
          "out.push(wvSettle(m, 'a', 'working', 100, H));\n"     # a flap begins: held back
          "out.push(wvSettle(m, 'a', 'idle', 300, H));\n"        # back: never shown working
          "out.push(wvSettle(m, 'a', 'working', 400, H));\n"
          "out.push(wvSettle(m, 'a', 'working', 1700, H));\n"    # held 1.3 s: now shown
          "out.push(wvSettle(m, 'a', 'waiting', 1750, H));\n"    # a raised hand: at once
          "console.log(JSON.stringify(out));")
    got = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert got == ["idle", "idle", "idle", "idle", "working", "waiting"]
    assert "el.dataset.wv = wvSettle(" in html
