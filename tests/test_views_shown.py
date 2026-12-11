"""A view that is not shown draws nothing (`viewShown` in index.html).

On the phone app, with the colony picked, opening the canvas showed the sunflower rendering underneath, its lines to
the agent dots, and the frames flickered; and of the tree: "I would like to make sure that the same is not happening
with the tree". The sunflower drew at the full frame rate on the colony tab, hidden only by CSS that stopped matching
once the canvas opened.

The page's own `fleetRender` and `colonySync` run here under node with their surroundings stood in for (skipped
without node): every tab with the canvas closed and open, whether the repo view is drawn, whether the hidden canvas
asks for a frame, and what the colony is told. The real page is `scripts/repotree.py --views`.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


def _line(src: str, prefix: str) -> str:
    start = src.index(prefix)
    return src[start:src.index("\n", start)]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


# fleetRender with what it calls stood in for: reaching the repo view's drawing (its first call, `repoBoxStrip`) is
# recorded as "drew" and stops the frame there, so only the path up to it has to run
_RENDER = r"""
let open = false;
const document = { body: { classList: { contains: (c) => c === "canvasopen" ? open : false } } };
const calls = [];
const F = { mode: "gatherer", raf: 0, slowT: 0, moving: false, ctx: { setTransform() {}, clearRect() {}, save() {}, translate() {}, restore() {} },
            canvas: { clientWidth: 100, clientHeight: 100, width: 100, height: 100 }, sim: null, nodes: [], layout: "toprow",
            userMoved: true, t0: 0, view: { k: 1 } };
const diag = { viewDraws: {} };
const devicePixelRatio = 1, treeFolded = false;
function fleetOn() { return true; }
function fleetMoves() {}
function fleetSeparateBoxes() {}
function fleetFit() {}
function fleetPlaceCards() { calls.push("cards"); }
function wvScrollTop() { return 0; }
function wvDrawTree() { calls.push("agent tree"); }
function fleetNext() { calls.push("next frame"); }
function repoBoxStrip() { throw new Error("drew"); }
__DEFS__
function frame(mode, canvasOpen) {
  F.mode = mode; open = canvasOpen; calls.length = 0;
  const before = JSON.stringify(diag.viewDraws);
  let drew = false;
  try { fleetRender(); } catch (e) { if (e.message !== "drew") throw e; drew = true; }
  return { drew, counted: JSON.stringify(diag.viewDraws) !== before, calls: calls.slice() };
}
const out = {};
for (const mode of ["gatherer", "tree", "colony"]) for (const o of [false, true]) out[mode + (o ? " open" : " closed")] = frame(mode, o);
process.stdout.write(JSON.stringify(out));
"""


def _defs(*names: str) -> str:
    # (REPO_VIEWS and viewShown are one line each)
    one_line = [_line(INDEX, "const REPO_VIEWS = "), _line(INDEX, "function viewShown(")]
    return "\n".join(one_line + [_fn(INDEX, n) for n in names])


@needs_node
def test_only_the_view_shown_is_drawn_every_tab_the_canvas_open_or_closed():
    out = _node(_RENDER.replace("__DEFS__", _defs("repoLayoutOf", "fleetRender")))
    # the control: sunflower 2 and tree draw while picked and the canvas is closed, and each frame is counted
    for tab in ("gatherer", "tree"):
        assert out[f"{tab} closed"]["drew"] and out[f"{tab} closed"]["counted"], out[f"{tab} closed"]
    # the canvas open over any tab: no repo view, only the agent tree beside it (how he moves between lanes)
    for tab in ("gatherer", "tree", "colony"):
        o = out[f"{tab} open"]
        assert not o["drew"] and not o["counted"], (tab, o)
        assert "agent tree" in o["calls"] and "next frame" in o["calls"], (tab, o)
    # the colony tab, canvas closed: its canvas is hidden under TNI, so nothing at all and no next frame
    c = out["colony closed"]
    assert not c["drew"] and not c["counted"], c
    assert c["calls"] == ["cards"], c


_SYNC = r"""
let open = false, timer = 0;
const told = [];
const document = { body: { classList: { contains: (c) => c === "canvasopen" ? open : false, toggle() {} } } };
const location = { search: "?mock=fleet" };
const F = { mode: "colony" };
const $colony = { hidden: false, style: {} };
let colonyTimer = 1, colonyFrame = {}, colonyShown = false;
function fleetOn() { return true; }
function colonySwitchStart() {}
function colonyTell(shown) { told.push(shown); }
function colonyInsets() {}
function colonyDownTwice() { return Promise.resolve(false); }
__DEFS__
for (const o of [false, true, false]) { open = o; colonySync(); }
F.mode = "tree"; colonySync();
process.stdout.write(JSON.stringify(told));
"""


@needs_node
def test_the_colony_is_paused_whenever_it_is_not_shown():
    told = _node(_SYNC.replace("__DEFS__", _defs("repoLayoutOf", "colonySync")))
    # picked, then the canvas opened over it, then closed again, then another tab picked
    assert told == [True, False, True, False], told
