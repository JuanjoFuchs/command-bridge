"""A frame's smallest text is measured on the text he can see, never on a container by the size it inherits.

The say gate refused good frames on his phone as too small (4.3 px, 3.1 px). The phone_fit rig explained it: the page
counted as a "leaf" any element whose text no single child carried whole, so a card's root, nav or body div, holding
no text of its own, was measured at the canvas's inherited 15 px. Cards that set their font on the root read fine;
cards that set it only on h1, p and li read 15 px at the width fit. The page now measures each element that holds a
non-blank text node of its own and can be seen, so a small caption still reads small and an empty or hidden element
never counts. The page's own minFontPx runs under node on a small fake DOM (skipped without node).
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


# A DOM just big enough for the measure: elements with tag, own style, children and a box; text nodes. Font size
# inherits from the parent, 15 px at the top (the canvas page's default); visibility inherits too. A box of 0 is
# an element laid out to nothing (display:none, or empty).
_DOM = r"""
class T { constructor(t) { this.nodeType = 3; this.textContent = t; this.parentElement = null; } }
class E {
  constructor(tag, st, kids, box) {
    this.nodeType = 1; this.tagName = tag.toUpperCase(); this.st = st || {}; this.box = box || [100, 40];
    this.childNodes = []; this.parentElement = null; this.dataset = {}; this.className = this.st.cls || "";
    for (const k of kids || []) { const n = typeof k === "string" ? new T(k) : k; n.parentElement = this; this.childNodes.push(n); }
  }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get textContent() { return this.childNodes.map(n => n.textContent).join(""); }
  get offsetHeight() { return this.st.display === "none" ? 0 : this.box[1]; }
  getBoundingClientRect() { const h = this.offsetHeight; return { width: h ? this.box[0] : 0, height: h }; }
  all() { return this.children.flatMap(c => [c, ...c.all()]); }
  querySelectorAll(sel) { const tags = sel.split(",").map(s => s.trim().toUpperCase()); return this.all().filter(e => tags.includes(e.tagName)); }
  querySelector() { return null; }
  closest() { return null; }
}
const inherit = (el, key, dflt) => { for (let e = el; e; e = e.parentElement) if (e.st && e.st[key] !== undefined) return e.st[key]; return dflt; };
function getComputedStyle(el) {
  return { fontSize: inherit(el, "font", 15) + "px", display: el.st.display || "block",
           visibility: inherit(el, "visibility", "visible"), opacity: String(el.st.opacity ?? 1) };
}
function renderedCam() { return { k: 1 }; }
const h = (tag, st, ...kids) => new E(tag, st, kids);
"""


def _min(cases: dict) -> dict:
    prog = (_DOM + _fn("renderedFontPx") + "\n" + _fn("minFontPx") + "\nconst out = {};\n"
            + "\n".join(f"out[{json.dumps(k)}] = minFontPx({v});" for k, v in cases.items())
            + "\nconsole.log(JSON.stringify(out));")
    assert NODE
    done = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@needs_node
def test_a_root_with_no_font_of_its_own_is_never_measured_by_what_it_inherits():
    """(a) sites-1's shape: the root sets no font, every word is in a 34 to 40 px child. It reads 34, not 15."""
    got = _min({"sites": 'h("div", {}, h("div", {cls: "sc1"}, h("h1", {font: 40}, "1. What most of them put first"), '
                         'h("p", {font: 34}, "Most of the 14 open on their name"), '
                         'h("ul", {}, h("li", {font: 38}, "Hi, I am Sam."), h("li", {font: 38}, "Hey, I am Alex!"))))'})
    assert got == {"sites": 34}


@needs_node
def test_text_that_really_is_small_still_reads_small():
    """(b) the fix must not hide a true fault: a 13 px caption, on its own or inside a 38 px paragraph."""
    got = _min({"alone": 'h("div", {}, h("div", {font: 38}, h("p", {}, "The point"), h("small", {font: 13}, "source: a note")))',
                "inline": 'h("div", {}, h("p", {font: 38}, "The point ", h("small", {font: 13}, "(a note)")))'})
    assert got == {"alone": 13, "inline": 13}


@needs_node
def test_hidden_empty_and_style_text_never_count():
    """(c) a display:none or visibility:hidden span, an empty one, one laid out to nothing, text at font-size 0 (the
    screen-reader-only trick), and the text of a style block (CSS, not words he reads) never decide the reading."""
    got = _min({"hidden": 'h("div", {}, h("style", {}, ".a { font: 36px }"), h("div", {font: 38}, h("p", {}, "Seen"), '
                          'h("span", {font: 6, display: "none"}, "gone"), h("span", {font: 7, visibility: "hidden"}, "invisible"), '
                          'h("span", {font: 5}), new E("span", {font: 8}, ["zero"], [0, 0]), '
                          'new E("span", {font: 0}, ["screen reader only"], [20, 20]), '
                          'new E("span", {font: 9}, ["clipped to no width"], [0, 20])))'})
    assert got == {"hidden": 38}


@needs_node
def test_text_under_a_transparent_ancestor_never_counts():
    """Opacity is not inherited: a 6 px line inside a wrapper at opacity 0 has its own opacity 1, yet he sees none of
    it. Every ancestor up to the card body is checked."""
    got = _min({"faded": 'h("div", {}, h("div", {font: 38}, h("p", {}, "Seen"), '
                         'h("div", {opacity: 0}, h("section", {}, h("p", {font: 6}, "faded out")))))'})
    assert got == {"faded": 38}


@needs_node
def test_no_text_at_all_reads_none():
    got = _min({"empty": 'h("div", {}, h("div", {font: 30}, h("span", {font: 9})))'})
    assert got == {"empty": None}
