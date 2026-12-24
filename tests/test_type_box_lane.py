"""The text box says who it sends to and wears that agent's colour, and a line that went needs no toast.

JJ, on voice: the box's placeholder should name the lane he is on ("Send a message to magnus") instead of "Type to the
agent you're on", and its border take that agent's colour, both following the lane as he switches. And: "whenever I
send a message, you show a notification that says sent to Magnus, which is redundant ... with the bubble that appeared
and the color of the agent." So a line that went shows no toast (his bubble is the confirmation); a line refused still
says why. The page's own functions run under node (skipped without it); the look on a phone is a still.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


def _line(start: str) -> str:
    at = PAGE.index(start)
    return PAGE[at:PAGE.index("\n", at)]


def _node(prog: str):
    assert NODE
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# A box and its input, as the page has them: placeholder, aria-label and the box's border colour.
_BOX = r"""
const els = { typein: { placeholder: "", attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } },
              typebox: { style: { borderColor: "" } } };
const document = { getElementById: (id) => els[id] || null };
"""


@needs_node
def test_the_box_names_the_lane_and_wears_its_colour_and_follows_a_switch():
    got = _node(_line("const LANE_HUES") + "\n" + _BOX + "let laneColors = { magnus: '#c04a8f' };\n"
                + "let lanes = ['magnus', 'draco', 'vela'], liveLane = 'magnus';\n"
                + _fn("laneHue") + "\n" + _fn("typeBoxLook") + "\n" + _fn("applyTypeBox") + r"""
      const seen = [];
      const look = () => seen.push([els.typein.placeholder, els.typein.attrs["aria-label"], els.typebox.style.borderColor]);
      applyTypeBox(); look();
      liveLane = "draco"; applyTypeBox(); look();     // no colour of its own: the hue its orb shows
      liveLane = null; applyTypeBox(); look();        // nobody to send to: the old words, the plain border
      console.log(JSON.stringify(seen));
    """)
    assert got == [["Send a message to magnus", "Send a message to magnus", "#c04a8f"],
                   ["Send a message to draco", "Send a message to draco", "#0f7a63"],
                   ["Type to the agent you're on", "Type to the agent you're on", ""]]


@needs_node
def test_a_lane_not_in_the_strip_names_itself_with_the_plain_border():
    got = _node(_line("const LANE_HUES") + "\nlet laneColors = {};\n" + _fn("laneHue") + "\n" + _fn("typeBoxLook")
                + "\nconsole.log(JSON.stringify(typeBoxLook('orion', laneHue(['magnus'], 'orion'))));")
    assert got == {"placeholder": "Send a message to orion", "border": ""}


def test_every_lane_change_repaints_the_box():
    """Every path that moves the live lane (his tap, the server's lane message, the ready frame) ends in applyLanes,
    so the box is repainted there, before applyLanes can return early with no strip to draw."""
    body = _fn("applyLanes")
    assert "applyTypeBox();" in body
    assert body.index("applyTypeBox();") < body.index("if (!view.shown)")


@needs_node
def test_a_line_that_went_shows_no_toast_and_a_refused_one_says_why():
    prog = (r"""
      const $typestate = { textContent: "Sending…" }, $typein = { value: "hello" };
      let typedWaiting = "7", typedTimer = 0, typedClear = null, typedText = "hello";
      function keepTyped() {}
      function setTimeout() { return 1; } function clearTimeout() {} function holdTypedSend() {}
    """ + _fn("typedRefusalText") + "\n" + _fn("setTypeState") + "\n" + _fn("onTypedReply") + r"""
      const out = {};
      onTypedReply({ type: "typed_ack", ref: "7", lane: "magnus" });
      out.sent = { state: $typestate.textContent, box: $typein.value };
      typedWaiting = "8"; $typein.value = "again"; $typestate.textContent = "Sending…";
      onTypedReply({ type: "typed_refused", ref: "8", code: "muted" });
      out.refused = { state: $typestate.textContent, box: $typein.value };
      console.log(JSON.stringify(out));
    """)
    got = _node(prog)
    assert got["sent"] == {"state": "", "box": ""}, "the bubble is the confirmation: no 'Sent to magnus.'"
    assert got["refused"] == {"state": "Not sent: you're muted.", "box": "again"}
    assert not re.search(r'"Sent to "\s*\+', PAGE), "no sent-to toast left anywhere in the page"
