"""Every `/history` load leaves a stamp in the page diag, and the load itself behaves as before.

vela, 2026-11-12: the session picker harness's first transcript row came late in 2 of 3 runs, and
`loadHistory` returned quietly on every failure (an error status, a failed fetch, bad JSON), so
nothing said why. `diag.history` now records each outcome: status, row count, session, time. The
shipped functions run under node against stubs (skipped without node).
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


def _fn(name: str) -> str:
    start = INDEX.index(f"function {name}(")
    start = INDEX.rindex("\n", 0, start) + 1
    return INDEX[start:INDEX.index("\n  }\n", start) + len("\n  }")]


_HARNESS = r"""
const diag = {};
let activeSession = "main", lanes = [], defaultLane = "magnus", bubblesMuted = false;
const added = [];
let removed = 0;
const $log = { querySelectorAll: () => ({ forEach: (f) => { removed++; } }) };
function withSession(p) { return p + "?session=" + activeSession; }
function addRow(tag, text) { added.push(text); }
function tagView() { return "you"; }
function recolorRows() {}
function paintReceipts() {}
var logView;
let insertingOlder = false;
function logPlaceNow() { return null; }
function goToLogPlace() {}
function takeSavedLogPlace() { return null; }
let fetch;
""" + _fn("stampHistory") + "\n" + _fn("loadHistory") + r"""
async function run(cases) {
  const out = [];
  for (const c of cases) {
    added.length = 0; removed = 0;
    fetch = async () => {
      if (c.kind === "throw") throw new Error("connection refused");
      return { ok: c.status === 200, status: c.status,
               json: async () => { if (c.kind === "badjson") throw new Error("bad"); return c.body; } };
    };
    await loadHistory();
    const last = diag.history[diag.history.length - 1];
    out.push({ stamp: { status: last.status, rows: last.rows, session: last.session,
                        error: last.error && last.error.split(":")[0], timed: typeof last.at === "number" },
               added: added.length, cleared: removed > 0 });
  }
  return out;
}
"""


def _run(cases) -> list:
    assert NODE is not None
    prog = _HARNESS + f"\nrun({json.dumps(cases)}).then((o) => process.stdout.write(JSON.stringify(o)));"
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


ROWS = [{"from": "you", "text": "Main only", "id": 1, "addressed": True},
        {"from": "agent", "text": "hi", "key": "c:1"}]


@needs_node
def test_each_failure_is_stamped_and_leaves_the_log_untouched():
    out = _run([{"kind": "throw"}, {"status": 403, "body": {"error": "no"}},
                {"status": 200, "kind": "badjson"}, {"status": 200, "body": {"rows": "x"}}])
    assert [o["stamp"] for o in out] == [
        {"status": None, "rows": None, "session": "main", "error": "fetch", "timed": True},
        {"status": 403, "rows": None, "session": "main", "error": "not ok", "timed": True},
        {"status": 200, "rows": None, "session": "main", "error": "json", "timed": True},
        {"status": 200, "rows": None, "session": "main", "error": "no rows array", "timed": True}]
    assert all(o["added"] == 0 and not o["cleared"] for o in out), "a failed load must not touch the log"


@needs_node
def test_a_good_load_is_stamped_with_its_row_count_and_rebuilds_as_before():
    out = _run([{"status": 200, "body": {"rows": ROWS}}, {"status": 200, "body": {"rows": []}}])
    assert out[0] == {"stamp": {"status": 200, "rows": 2, "session": "main", "error": None, "timed": True},
                      "added": 2, "cleared": True}
    # An empty answer is still an answer: it clears and adds nothing, and says 0 rows.
    assert out[1]["stamp"]["rows"] == 0 and out[1]["cleared"] and out[1]["added"] == 0


@needs_node
def test_the_stamp_keeps_the_last_twenty():
    out = _run([{"status": 403, "body": {}}] * 25)
    prog = _HARNESS + "\nrun(" + json.dumps([{"status": 403, "body": {}}] * 25) + \
        ").then(() => process.stdout.write(String(diag.history.length)));"
    assert NODE is not None
    n = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20).stdout
    assert len(out) == 25 and n == "20"


def test_the_session_picker_harness_prints_the_stamp_when_the_first_row_is_late():
    """No browser here: this pins that the row waits go through `wait_row`, which reads the stamp."""
    src = (ROOT / "scripts" / "sessionpicker.py").read_text(encoding="utf-8")
    helper = src[src.index("def wait_row("):src.index("raise", src.index("def wait_row("))]
    assert "window.__voiceTunnel.history" in helper and "print(" in helper
    assert 'wait_row("Main only", 10000)' in src, "the first-row wait must print the stamp on timeout"
    assert "includes('Main only'))\"" not in src and "includes('Tinkerers only'))\"" not in src, \
        "a row wait that bypasses wait_row says nothing on timeout"
