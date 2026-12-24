"""A line he has typed and not sent outlives the page: a pushed change reloads it under him, and his words stay.

The page's own functions run under node (skipped without it). Each `_page` below is one load of the page; what it left
in sessionStorage is what the next one starts with.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

PAGE = (pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

_SIM = """
const stored = %s, sent = [];
const sessionStorage = { getItem: (k) => (k in stored ? stored[k] : null), setItem: (k, v) => { stored[k] = v; },
                         removeItem: (k) => { delete stored[k]; } };
const $typein = { value: "", on: {}, addEventListener(k, fn) { this.on[k] = fn; } };
const $typebox = { hidden: true }, $typebtn = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } };
const $typestate = { textContent: "" }, $typesend = { setAttribute() {} };
let typedRef = 0, typedWaiting = null, typedClear = null, typedTimer = 0, typedHeld = false, typedText = "";
const TYPED_CONFIRM_MS = 1, TYPED_PAGE = "%s-";
const SH = { sendTyped: (text, ref) => { sent.push([text, ref]); return true; } };
function setTimeout() { return 1; }
function type(text) { $typein.value = text; $typein.on.input(); }
"""


def _fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


def _between(start: str, end: str) -> str:
    assert PAGE.count(start) == 1, (PAGE.count(start), start)
    at = PAGE.index(start)
    return PAGE[at:PAGE.index(end, at)]


def _page(stored: dict, steps: str, name: str = "a") -> dict:
    prog = (_SIM % (json.dumps(stored), name) + _between("  const TYPED_KEPT_KEY", "  // THE SEND BUTTON IS HELD")
            + "\n".join(_fn(n) for n in ("typedRefusalText", "setTypeState", "holdTypedSend", "onTypedReply", "sendTypedLine"))
            + "\n" + _between("  $typein.addEventListener(\"input\"", "  $typebox.addEventListener(\"submit\"") + steps
            + "\nconsole.log(JSON.stringify({ stored, sent, text: $typein.value, open: !$typebox.hidden,"
              " pressed: $typebtn.attrs['aria-expanded'] }));")
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_half_typed_line_is_there_after_a_reload_in_an_open_box():
    after = _page(_page({}, "type('half a thou');")["stored"], "", "b")
    assert (after["text"], after["open"], after["pressed"]) == ("half a thou", True, "true")


def test_a_page_with_nothing_typed_starts_with_the_box_closed():
    assert _page({}, "")["open"] is False
    emptied = _page({}, "type('half'); type('');")
    assert emptied["stored"] == {} and _page(emptied["stored"], "", "b")["open"] is False


def test_a_line_that_went_does_not_come_back():
    went = _page({}, "type('hello'); sendTypedLine(); onTypedReply({ type: 'typed_ack', ref: 'a-1' });")
    assert went["stored"] == {} and _page(went["stored"], "", "b")["text"] == ""


def test_a_refused_line_stays():
    refused = _page({}, "type('hello'); sendTypedLine(); onTypedReply({ type: 'typed_refused', ref: 'a-1', code: 'muted' });")
    assert _page(refused["stored"], "", "b")["text"] == "hello"


def test_a_send_cut_off_by_the_reload_is_the_same_send_when_he_sends_it_again_and_another_line_is_not():
    cut = _page({}, "type('hello'); sendTypedLine();")["stored"]
    assert _page(cut, "sendTypedLine();", "b")["sent"] == [["hello", "a-1"]]
    assert _page(cut, "type('hello there'); sendTypedLine();", "b")["sent"] == [["hello there", "b-1"]]


def test_words_typed_while_a_send_waits_are_the_ones_kept():
    assert _page(_page({}, "type('one'); sendTypedLine(); type('one two');")["stored"], "", "b")["text"] == "one two"


def test_words_typed_while_a_send_waits_are_not_cleared_by_its_answer():
    got = _page({}, "type('one'); sendTypedLine(); type('two'); onTypedReply({ type: 'typed_ack', ref: 'a-1' });")
    assert got["text"] == "two" and _page(got["stored"], "", "b")["text"] == "two"


@pytest.mark.parametrize("kept", ['{"text":"old","at":0}', '{"text":5,"at":9e15}', "not json", '{"text":"x"}', "null"])
def test_an_old_or_broken_kept_line_is_left_alone(kept):
    got = _page({"command-bridge.typed": kept}, "")
    assert got["text"] == "" and got["open"] is False
