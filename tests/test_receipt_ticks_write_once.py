"""A receipt tick is written only when it changes: a second paint over the same view writes nothing.

paintReceipts runs on every turn and every read receipt, over every addressed row. It used to set each tick's text,
state and label every time, and setting textContent replaces the text node even when it is the same: about 290 node
changes a call on a day's log. The real function is run here in node, over stand-in rows that count their writes.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

INDEX = (pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "index.html").read_text(
    encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


HARNESS = r"""
let writes = 0, created = 0;
function fakeTick() {
  let text = "", attrs = {};
  const data = new Proxy({}, { set(o, k, v) { writes++; o[k] = String(v); return true; } });
  return {
    className: "",
    get textContent() { return text; }, set textContent(v) { writes++; text = String(v); },
    dataset: data,
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { writes++; attrs[k] = String(v); },
    remove() { writes++; },
  };
}
function fakeRow(id, lane) {
  let tick = null;
  const row = {
    dataset: { id: String(id), lane },
    querySelector(sel) { return sel === ".tick" ? tick : null; },
    appendChild(t) { writes++; tick = t; },
  };
  return row;
}
const rows = [fakeRow(1, "vela"), fakeRow(2, "vela"), fakeRow(3, "mizar")];
const $log = { querySelectorAll() { return rows; } };
const document = { createElement() { created++; return fakeTick(); } };
const consumed = { vela: 1, mizar: 0 };
function consumedFor(lane) { return consumed[lane]; }
function receiptView({ id, consumed }) {
  return id <= consumed ? { ticks: "✓✓", state: "read", aria: "read" } : { ticks: "✓", state: "sent", aria: "sent" };
}
let laneUnread = {}, orbPaints = 0;
function applyLaneOrbs() { orbPaints++; }
"""


def _run(tail):
    js = HARNESS + _block(INDEX, "function paintReceipts(") + "\n" + tail
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True,
                                     encoding="utf-8").stdout)


@needs_node
def test_a_second_paint_over_the_same_view_writes_nothing():
    r = _run("""
paintReceipts(); const first = writes, made = created; writes = 0;
paintReceipts();
console.log(JSON.stringify({ first, made, second: writes, created, orbPaints }));
""")
    assert r["made"] == 3 and r["first"] > 0, r
    assert r["second"] == 0 and r["created"] == 3, r
    assert r["orbPaints"] == 1, "the unread count did not change, so the orbs repaint once"


@needs_node
def test_a_tick_that_changes_is_written():
    """The guard must not freeze a tick: a read receipt moves row 2 from sent to read."""
    r = _run("""
paintReceipts(); writes = 0;
consumed.vela = 2;
paintReceipts();
console.log(JSON.stringify({ second: writes, text: rows[1].querySelector(".tick").textContent,
                             state: rows[1].querySelector(".tick").dataset.state }));
""")
    assert r["text"] == "✓✓" and r["state"] == "read", r
    assert r["second"] == 3, "exactly row 2's text, state and label"
