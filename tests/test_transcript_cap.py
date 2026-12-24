"""The transcript keeps its newest LOG_KEEP rows; older rows come back from the server as he scrolls to the top.

Every live row of every lane used to be appended all day and never removed (his tab held about 18,000 elements). The
real trimCut, trimLog and loadOlder are cut from index.html and run in node over a stand-in log whose insertBefore
throws like the DOM's when its reference row is gone (the reviewer's race on 2220f9e hid behind a forgiving stand-in).
"""
import json
import pathlib
import re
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
const diag = {};
let activeSession = "main";
function mkRow(id, { h = 20, off = false } = {}) {
  const r = { dataset: id == null ? {} : { id: String(id) }, h, parent: null,
              classList: { contains: (c) => c === "offscope" && off } };
  r.remove = () => { if (r.parent) r.parent.kids = r.parent.kids.filter((k) => k !== r); r.parent = null; };
  Object.defineProperty(r, "parentNode", { get: () => r.parent });
  return r; }
const document = { createDocumentFragment: () => ({ frag: true, kids: [],
  appendChild(d) { if (d.parent) d.remove(); d.parent = this; this.kids.push(d); } }) };
const $log = { kids: [], scrollTop: 0, clientHeight: 200,
  get scrollHeight() { return this.kids.reduce((s, k) => s + k.h, 0); },
  querySelectorAll() { return this.kids.slice(); },
  querySelector() { return this.kids[0] || null; },
  appendChild(d) { const add = d.frag ? d.kids.splice(0) : [d]; for (const k of add) { if (k.parent) k.remove();
    k.parent = this; this.kids.push(k); } },
  insertBefore(d, ref) {
    const at = this.kids.indexOf(ref);
    if (at < 0) throw new Error("NotFoundError: the node before which the new node is to be inserted is not a child");
    const add = d.frag ? d.kids.splice(0) : [d];
    for (const k of add) { if (k.parent && k.parent !== this) k.remove(); k.parent = this; }
    this.kids.splice(at, 0, ...add); },
  addEventListener() {} };
function push(r) { $log.appendChild(r); return r; }
let fetched = [], reply = { rows: [], more: false }, bubblesMuted = false, recolored = 0, duringFetch = null;
async function fetch(url) { fetched.push(url); if (duringFetch) duringFetch();
  return { ok: true, json: async () => reply }; }
function withSession(p) { return p + "?session=" + activeSession; }
function tagView() { return "tag"; }
const lanes = [], defaultLane = "magnus";
function recolorRows() { recolored++; }
function addRow(tag, text, cls, id, lane, restoring) {
  if (id !== undefined && $log.kids.some((k) => k.dataset.id === String(id))) return;
  const d = mkRow(id); $log.appendChild(d); d.text = text; d.restoring = restoring; d.revealed = !insertingOlder;
  if (!restoring) trimLog();
  return d; }
"""


def _run(tail):
    m = re.search(r"  const LOG_KEEP = .*?\n  \$log\.addEventListener\(\"scroll\"", INDEX, re.S)
    assert m, "the cap block moved"
    body = m.group(0)[:-len('\n  $log.addEventListener("scroll"')]
    js = HARNESS + body + "\n(async () => {\n" + tail + "\n})().catch((e) => { console.log(JSON.stringify({ threw: e.message })); });"
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_the_keys_and_the_count_to_drop():
    r = _run("console.log(JSON.stringify({ a: rowsToDrop(305, 300), b: rowsToDrop(12, 300), k1: historyKey(42), "
             "k2: historyKey('c:clip-7'), keep: LOG_KEEP, reading: LOG_READING_MAX }));")
    assert r == {"a": 5, "b": 0, "k1": "t:42", "k2": "c:clip-7", "keep": 300, "reading": 1000}


@needs_node
def test_at_the_end_the_oldest_rows_go_past_the_cap():
    r = _run("""
for (let i = 0; i < 305; i++) push(mkRow(i));
$log.scrollTop = $log.scrollHeight - $log.clientHeight;      // at the end
const before = olderMaybe; trimLog();
console.log(JSON.stringify({ before, after: olderMaybe, n: $log.kids.length, first: $log.kids[0].dataset.id }));
""")
    assert r == {"before": False, "after": True, "n": 300, "first": "5"}


@needs_node
def test_the_cap_counts_only_the_rows_he_can_see():
    """Hidden rows of another lane don't push his out; hidden rows older than the oldest kept go with it."""
    r = _run("""
const rows = [];
for (let i = 0; i < 10; i++) rows.push(mkRow("h" + i, { off: true }));   // ten hidden, oldest
for (let i = 0; i < 4; i++) rows.push(mkRow(i));                         // four shown
for (let i = 0; i < 3; i++) rows.push(mkRow("x" + i, { off: true }));    // three hidden, newest
console.log(JSON.stringify({ keep3: trimCut(rows, 3, 1000), keep4: trimCut(rows, 4, 1000), ceiling: trimCut(rows, 4, 12) }));
""")
    assert r == {"keep3": 11, "keep4": 0, "ceiling": 5}


@needs_node
def test_while_he_reads_above_the_rows_he_loaded_stay_up_to_the_reading_ceiling():
    r = _run("""
for (let i = 0; i < 400; i++) push(mkRow(i));
$log.scrollTop = 0;                                             // reading at the top
trimLog();
const reading = $log.kids.length;
for (let i = 400; i < 1100; i++) push(mkRow(i));
trimLog();
console.log(JSON.stringify({ reading, ceiling: $log.kids.length }));
""")
    assert r == {"reading": 400, "ceiling": 1000}


@needs_node
def test_older_rows_load_above_the_oldest_in_order_and_his_view_stays():
    r = _run("""
for (let i = 10; i < 14; i++) push(mkRow(i));
olderMaybe = true; $log.scrollTop = 5;
reply = { more: true, rows: [ { from: "you", id: 7, text: "seven", addressed: true },
                               { from: "agent", key: "c:clip-1", text: "reply", lane: "vela" },
                               { from: "you", id: 9, text: "nine" } ] };
await loadOlder();
console.log(JSON.stringify({ url: fetched[0], ids: $log.kids.map((k) => k.dataset.id), top: $log.scrollTop,
  more: olderMaybe, revealed: $log.kids.filter((k) => k.revealed).length, restoring: $log.kids[0].restoring,
  inserting: insertingOlder, muted: bubblesMuted, recolored, loading: loadingOlder }));
""")
    assert r["url"] == "/history?session=main&limit=100&before=t%3A10"
    assert r["ids"] == ["7", "c:clip-1", "9", "10", "11", "12", "13"]
    assert r["top"] == 5 + 3 * 20, "the rows above grew by three rows' height: his view stays on the same row"
    assert r["more"] is True and r["revealed"] == 0 and r["restoring"] is True
    assert r["inserting"] is False and r["muted"] is False and r["recolored"] == 1 and r["loading"] is False


@needs_node
def test_a_live_row_arriving_during_the_fetch_trims_nothing_and_breaks_nothing():
    """The reviewer's race: at the cap, a live row during the fetch used to trim away the row the older ones went above."""
    r = _run("""
for (let i = 100; i < 400; i++) push(mkRow(i));                 // exactly at the cap
$log.scrollTop = $log.scrollHeight - $log.clientHeight;
olderMaybe = true;
duringFetch = () => { addRow("tag", "live", "", 9999, "magnus"); };   // a live row arrives mid-fetch
reply = { more: false, rows: [ { from: "you", id: 98, text: "a" }, { from: "you", id: 99, text: "b" } ] };
await loadOlder();
console.log(JSON.stringify({ n: $log.kids.length, first: $log.kids.slice(0, 3).map((k) => k.dataset.id),
  last: $log.kids[$log.kids.length - 1].dataset.id, threw: null }));
""")
    assert r == {"n": 303, "first": ["98", "99", "100"], "last": "9999", "threw": None}


@needs_node
def test_a_page_whose_row_went_in_a_rebuild_during_the_fetch_is_dropped():
    """A reconnect reloads /history mid-fetch: the rows paged back from an old oldest row would sit above a gap."""
    r = _run("""
push(mkRow(10)); push(mkRow(11)); olderMaybe = true;
duringFetch = () => { for (const k of $log.kids.slice()) k.remove(); push(mkRow(50)); push(mkRow(51)); };
reply = { more: true, rows: [ { from: "you", id: 7, text: "seven" } ] };
await loadOlder();
console.log(JSON.stringify({ ids: $log.kids.map((k) => k.dataset.id), loading: loadingOlder }));
""")
    assert r == {"ids": ["50", "51"], "loading": False}


@needs_node
def test_rows_from_a_session_he_left_during_the_fetch_are_dropped():
    r = _run("""
push(mkRow(10)); olderMaybe = true;
duringFetch = () => { activeSession = "demo"; };
reply = { more: true, rows: [ { from: "you", id: 7, text: "old session" } ] };
await loadOlder();
console.log(JSON.stringify({ ids: $log.kids.map((k) => k.dataset.id), loading: loadingOlder }));
""")
    assert r == {"ids": ["10"], "loading": False}


@needs_node
def test_nothing_is_asked_once_the_server_said_there_is_no_more():
    r = _run("""
push(mkRow(3)); olderMaybe = false;
await loadOlder();
console.log(JSON.stringify({ fetched: fetched.length }));
""")
    assert r == {"fetched": 0}


def test_a_live_row_trims_and_scrolls_but_an_older_one_does_neither():
    body = _block(INDEX, "function addRow(")
    assert "if (!restoring) trimLog();" in body
    assert 'if (!insertingOlder && !d.classList.contains("offscope")) revealRow(d);' in body
    assert body.index("scopeRow(d);") < body.index("revealRow(d);"), "a hidden row is known to be hidden first"
    assert body.rstrip("}").rstrip().endswith("return d;")


def test_the_first_load_learns_whether_older_rows_exist():
    body = _block(INDEX, "async function loadHistory(")
    assert "olderMaybe = !!body.more;" in body
