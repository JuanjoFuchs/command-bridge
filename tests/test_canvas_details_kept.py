"""A <details> he opened or closed keeps his state when its frame is repainted; one he never touched follows the markup.

found on 27c7bad: the old tasks board's "Show N more" was a <details>, and every re-render (a refresh,
a move, the live frame updating) replaced the frame's body, so a cell he had expanded snapped shut under him. mizar on
441022b: the inverse, a <details open> in the markup that he closed snapped open again. vela on
80b630d: keep only the state HE changed, recorded from his own toggle (a click on the <summary>), so for every section
he never touched the markup wins and an agent that opens one to draw his eye still can. Keyed by `data-key`, else the
place among the frame's <details>. Any frame's <details>. The functions, and place() itself, run under node (skipped
without it).
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = CANVAS.rindex("\n", 0, CANVAS.index(f"function {name}(")) + 1
    return CANVAS[start:CANVAS.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# A <details> with its <summary>, and a frame body that takes listeners. `click` is his click on the summary: the
# listeners run, then (unless prevented) the browser's default action flips `open`, then a tick passes.
_DOM = r"""
const det = (key, open) => {
  const d = { open, tagName: "DETAILS", dataset: key ? { key } : {} };
  d.summary = { parentElement: d, closest: (s) => s === "summary" ? d.summary : null };
  d.querySelector = (s) => s === ":scope > summary" ? d.summary : null;
  return d;
};
const mkBody = () => {
  const b = { list: [], on: {}, style: {}, getClientRects: () => [1] };
  b.querySelectorAll = (s) => s === "details" ? b.list : [];
  b.addEventListener = (type, fn) => { (b.on[type] = b.on[type] || []).push(fn); };
  return b;
};
const tick = () => new Promise(r => setTimeout(r, 5));
async function click(b, d, prevented) {
  (b.on.click || []).forEach(fn => fn({ target: d.summary }));
  if (!prevented) d.open = !d.open;
  await tick();
}
const ships = (b, list) => { b.list = list.map(([k, o]) => det(k, o)); return b.list; };
const opens = (b) => b.list.map(d => d.open);
"""


def _run(js: str):
    fns = "\n".join(_fn(n) for n in ("detailsKey", "watchDetails", "restoreDetails"))
    return _node(_DOM + fns + "\n(async () => {\n" + js + "\n})();")


@needs_node
def test_his_toggles_are_put_back_by_key_after_the_repaint():
    out = _run(r"""
const c = { body: mkBody() }; watchDetails(c);
const [vt, vs] = ships(c.body, [["vela|todo", false], ["vela|show", true], ["magnus|todo", false]]);
await click(c.body, vt);   // he opens one shipped closed
await click(c.body, vs);   // and closes one shipped open
// the repaint: new elements, a cell added in front, each back at the markup's state
ships(c.body, [["rigel|todo", false], ["vela|todo", false], ["vela|show", true], ["magnus|todo", false]]);
restoreDetails(c.body, c.touched);
process.stdout.write(JSON.stringify({ touched: [...c.touched], open: opens(c.body) }));""")
    assert out == {"touched": [["vela|todo", True], ["vela|show", False]], "open": [False, True, False, False]}


@needs_node
def test_without_a_key_its_place_among_the_frames_details_is_the_key():
    out = _run(r"""
const c = { body: mkBody() }; watchDetails(c);
const [, second] = ships(c.body, [[null, false], [null, false]]);
await click(c.body, second);
ships(c.body, [[null, false], [null, false]]);
restoreDetails(c.body, c.touched);
process.stdout.write(JSON.stringify(opens(c.body)));""")
    assert out == [False, True]


@needs_node
def test_one_he_never_touched_follows_the_markup():
    """vela: an agent opens a section to draw his eye; it opens. Beside it, one he closed stays closed."""
    out = _run(r"""
const c = { body: mkBody() }; watchDetails(c);
const [mine] = ships(c.body, [["mine", true], ["agents", false]]);
await click(c.body, mine);   // he closes the one shipped open
ships(c.body, [["mine", true], ["agents", true]]);   // the agent's markup flips the untouched one to open
restoreDetails(c.body, c.touched);
const first = opens(c.body);
ships(c.body, [["mine", true], ["agents", false]]);   // and back to closed: still the markup's call
restoreDetails(c.body, c.touched);
process.stdout.write(JSON.stringify([first, opens(c.body)]));""")
    assert out == [[False, True], [False, False]]


@needs_node
def test_a_script_setting_open_or_a_prevented_click_is_not_his():
    out = _run(r"""
const c = { body: mkBody() }; watchDetails(c);
const [byScript, prevented] = ships(c.body, [["s", false], ["p", false]]);
byScript.open = true;               // a frame script, or our own restore, sets open: no click, nothing recorded
await tick();
await click(c.body, prevented, true);   // his click, but the frame's script prevented the toggle
process.stdout.write(JSON.stringify([...c.touched]));""")
    assert out == []


# place() itself, creating the card the way the canvas does, with only what a plain frame's paint touches stubbed. The
# fake paint replaces the body's <details> with the ones the message ships, as a live frame's update does.
_PLACE = r"""
const cbody = mkBody();
const bar = { textContent: "", appendChild() {} };
const document = { createElement: () => ({ dataset: {}, set innerHTML(_) {},
  querySelector: (s) => s === ".body" ? cbody : s === ".bar" ? bar : null }) };
const lanes = { main: { cards: new Map(), order: [], el: { appendChild() {} } } };
const canvasFor = (lane) => lanes[lane];
const frameArrived = () => {}, chartKey = (l, i) => l + "|" + i, views = new Map(), RO = { observe() {} };
const addCopyTools = () => {}, paintAges = () => {}, paintLanes = () => {}, reportRendered = () => {};
const needsLayout = () => false, libsLackedBy = () => [], showSource = () => {};
const CB_LIBS = { done: true }, live = "elsewhere";
const paint = async (b, msg) => { ships(b, msg.ships); return null; };
const frame = (list) => ({ lane: "main", id: "board", kind: "markdown", ships: list });
"""


@needs_node
def test_place_keeps_his_toggles_and_lets_the_markup_move_the_rest():
    fns = "\n".join(_fn(n) for n in ("detailsKey", "watchDetails", "restoreDetails", "place"))
    out = _node(_DOM + _PLACE + fns + r"""
(async () => {
  await place(frame([["a", true], ["b", false], ["c", false]]));
  await click(cbody, cbody.list[0]);   // he closes the one shipped open
  await click(cbody, cbody.list[2]);   // and opens one shipped closed
  await place(frame([["a", true], ["b", true], ["c", false], ["d", true]]));   // the agent opens b; d is new
  const first = opens(cbody);
  await tick();                        // our restore set `open` by script: still only his two recorded
  await place(frame([["a", true], ["b", false], ["c", false], ["d", true]]));   // the agent closes b again
  process.stdout.write(JSON.stringify([first, opens(cbody), [...lanes.main.cards.get("board").touched]]));
})();""")
    assert out == [[False, True, True, True], [False, False, True, True], [["a", False], ["c", True]]]


def test_place_puts_his_state_back_after_the_paint():
    start = CANVAS.index("async function place(")
    place = CANVAS[start:CANVAS.index("\n  }\n", start)]
    assert "watchDetails(c)" in place
    assert place.index("await paint(c.body, msg)") < place.index("restoreDetails(c.body, c.touched)")
