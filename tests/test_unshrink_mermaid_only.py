"""`unshrink` sizes only an svg mermaid made, or an svg frame with no size of its own; an author's size stays.

regulus: the canvas sized ANY html frame's first svg from its viewBox. The overlay frames carry
`<svg class="ov-svg" width="588" height="562" viewBox="600 40 900 860">` over a 588x562 still; the page stripped
width and height and drew the svg at 900x860, off its picture, until they were pinned with `!important`.

`unshrink` runs under node against stand-in elements (no browser), the way test_frame_sanitize does."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from command_bridge.canvas import server as canvas

PAGE = canvas.render()
_NODE = shutil.which("node")


def _block(src: str, head: str) -> str:
    start = src.index(head)
    depth, i = 0, src.index("{", start)
    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _run(kind: str, where: str, attrs: dict) -> dict:
    """One svg with `attrs` and a 900x860 viewBox, placed in the frame body at `where`: "child" (the body's own
    child), "nested" (inside a div) or "md-mermaid" (inside the figure markdown wraps a diagram in). The stand-in
    answers each selector the way a DOM would for that position."""
    js = """
const svg = { attrs: %s, style: {}, viewBox: { baseVal: { width: 900, height: 860 } } };
svg.hasAttribute = k => k in svg.attrs;
svg.getAttribute = k => (k in svg.attrs ? svg.attrs[k] : null);
svg.removeAttribute = k => { delete svg.attrs[k]; };
const where = %s;
const matches = { 'svg': true, ':scope > svg': where === 'child', '.md-mermaid > svg': where === 'md-mermaid' };
const root = { querySelector: sel => { if (!(sel in matches)) throw new Error('unmodelled selector ' + sel);
                                       return matches[sel] ? svg : null; } };
%s
unshrink(root, %s);
console.log(JSON.stringify({ attrs: svg.attrs, style: svg.style }));
""" % (json.dumps(attrs), json.dumps(where), _block(PAGE, "function unshrink("), json.dumps(kind))
    assert _NODE
    out =subprocess.run([_NODE, "-e", js], capture_output=True, text=True, encoding="utf-8", check=True, timeout=20).stdout
    return json.loads(out)


SIZED = {"width": "588", "height": "562", "class": "ov-svg"}
FULL = {"width": "900px", "height": "860px"}

pytestmark = pytest.mark.skipif(_NODE is None, reason="node not on PATH")


def test_an_html_frames_own_svg_keeps_the_size_its_author_gave():
    got = _run("html", "child", dict(SIZED))
    assert got["attrs"] == SIZED and got["style"] == {}
    got = _run("html", "nested", dict(SIZED))              # under a div: the overlay frames' shape
    assert got["attrs"] == SIZED and got["style"] == {}


def test_a_mermaid_frames_svg_gets_its_viewbox_size():
    got = _run("mermaid", "child", {"width": "100%", "style": "max-width: 900px"})
    assert "width" not in got["attrs"] and {k: got["style"][k] for k in FULL} == FULL
    assert got["style"]["maxWidth"] == "none"


def test_a_diagram_inside_markdown_gets_its_viewbox_size():
    got = _run("markdown", "md-mermaid", {"width": "100%"})
    assert {k: got["style"][k] for k in FULL} == FULL


def test_a_raw_svg_inside_markdown_keeps_its_size():
    got = _run("markdown", "nested", dict(SIZED))
    assert got["attrs"] == SIZED and got["style"] == {}


def test_an_svg_frame_with_no_size_gets_its_viewbox_size():
    got = _run("svg", "child", {"viewBox": "600 40 900 860"})
    assert {k: got["style"][k] for k in FULL} == FULL


def test_an_svg_frame_stamped_100_percent_gets_its_viewbox_size():
    # an mmdc export dropped as diagram.svg: mermaid's own stamp, not a size its author chose
    got = _run("svg", "child", {"width": "100%", "style": "max-width: 900px"})
    assert "width" not in got["attrs"] and {k: got["style"][k] for k in FULL} == FULL


def test_paint_hands_unshrink_the_frames_kind():
    # the stand-ins call unshrink directly, so only this sees a call site that drops the kind
    assert "unshrink(body, msg.kind);" in PAGE


def test_an_svg_frame_with_a_size_keeps_it():
    got = _run("svg", "child", dict(SIZED))
    assert got["attrs"] == SIZED and got["style"] == {}
