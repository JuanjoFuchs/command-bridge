"""Text that can't be read against what is behind it, in the theme his page is showing, is reported and refused.

He was shown black text over a black background. Only his page knows the colours it is actually
showing, so it rides spec 019's path: the page measures, for each text element in a frame, its colour against
the colour painted behind it (the first opaque background up its ancestors; for SVG text, the filled shape
under it), and posts the worst WCAG ratio with the geometry it sends to /placed. Text over a picture or a
gradient is not judged: unmeasured, never a pass. The page measures again when his colour scheme changes. The
server relays it, only with a page connected; the CLI words it as `low_contrast` and refuses a say that shows
it, under `config.CANVAS_CONTRAST_MIN` (4.5 to 1).
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import canvas, cli, config

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src: str, marker: str) -> str:
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _js(expr: str):
    fns = "\n".join(_block(PAGE, f"function {name}(") for name in
                    ("cssColor", "overColor", "behindColor", "luminance", "contrastRatio", "worstContrast"))
    out = subprocess.run(["node", "-e", fns + f"\nconsole.log(JSON.stringify({expr}));"],
                         capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return json.loads(out)


# --------------------------------------------------------------------------- the page's measure

@needs_node
def test_same_colour_is_one_and_near_black_on_white_is_the_wcag_figure():
    assert _js('contrastRatio(cssColor("#111"), cssColor("#111"))') == 1.0
    assert round(_js('contrastRatio(cssColor("#111"), cssColor("#fff"))'), 1) == 18.9
    assert round(_js('contrastRatio(cssColor("rgb(17, 17, 17)"), cssColor("rgb(255, 255, 255)"))'), 1) == 18.9


@needs_node
def test_computed_colour_forms_parse_and_what_is_not_a_colour_is_null():
    assert _js('cssColor("rgba(0, 0, 0, 0)")') == [0, 0, 0, 0]
    assert _js('cssColor("rgb(17 17 17 / 50%)")') == [17, 17, 17, 0.5]
    assert _js('cssColor("color(srgb 1 0 0 / 0.5)")') == [255, 0, 0, 0.5]
    assert _js('cssColor("url(#grad)")') is None
    assert _js('cssColor("none")') is None


@needs_node
def test_a_transparent_layer_is_composited_over_the_layer_below():
    # Nothing painted: the colour below shows through unchanged.
    assert _js('behindColor([cssColor("rgba(0, 0, 0, 0)")], cssColor("#1e1c1a"))') == [30, 28, 26, 1]
    # Half black over white is mid grey.
    got = _js('behindColor([cssColor("rgba(0, 0, 0, 0.5)")], cssColor("#fff"))')
    assert [round(v) for v in got[:3]] == [128, 128, 128]
    # Layers are given top first: an opaque top layer hides everything under it.
    assert _js('behindColor([cssColor("#000"), cssColor("#fff")], cssColor("#fff"))') == [0, 0, 0, 1]


@needs_node
def test_half_transparent_text_is_judged_as_it_shows():
    # Black text at 50% on white shows as grey: about 3.9 to 1, not 21.
    assert _js('contrastRatio(cssColor("rgba(0, 0, 0, 0.5)"), cssColor("#fff"))') < 4.5


@needs_node
def test_the_worst_measured_sample_is_the_one_named_and_unmeasured_is_counted_not_passed():
    samples = ('[{fg: cssColor("#eee"), bg: cssColor("#111"), text: "fine"},'
               ' {fg: cssColor("#111"), bg: cssColor("#1e1c1a"), text: "black on black"},'
               ' {fg: cssColor("#555"), bg: cssColor("#111"), text: "dim"},'
               ' {fg: null, bg: null, text: "over a picture"}]')
    got = _js(f"worstContrast({samples})")
    assert got["text"] == "black on black" and got["ratio"] < 1.2
    assert got["fg"] == "#111111" and got["bg"] == "#1e1c1a"
    assert got["unmeasured"] == 1
    only_unmeasured = _js('worstContrast([{fg: null, bg: null, text: "x"}])')
    assert only_unmeasured["ratio"] is None and only_unmeasured["unmeasured"] == 1


def test_the_page_reports_it_and_measures_again_when_the_scheme_changes():
    report = _block(PAGE, "function report() {")
    assert "textContrast(" in report and "if (con) g.contrast = con;" in report
    # A frame that reads in light and goes black on black in dark is caught the moment he switches.
    assert 'matchMedia("(prefers-color-scheme: dark)").addEventListener("change"' in PAGE


# A fake DOM, just enough of one for the walker: no layout engine is installed, so each element carries its
# computed style and its client box, and document order is the order elements are made. The real page is checked
# once in a browser too (the isolated shot); this pins the walker's logic: which colour it reads, what it counts
# as behind the text, and what it refuses to judge.
FAKE_DOM = r"""
const Node = { DOCUMENT_POSITION_PRECEDING: 2 };
const NodeFilter = { SHOW_TEXT: 4 };
let made = 0;
class El {
  constructor(tag, style, box, kids, text) {
    this.localName = tag; this.style = style || {}; this.box = box || [0, 0, 100, 20];
    this.kids = kids || []; this.at = made++; this.parentElement = null;
    for (const k of this.kids) k.parentElement = this;
    this.text = text ? { nodeValue: text, parentElement: this } : null;
  }
  get firstElementChild() { return this.kids[0] || null; }
  all() { return this.kids.flatMap((k) => [k, ...k.all()]); }
  getElementsByTagName() { return this.all(); }
  querySelector(sel) { return sel.includes("iframe") ? (this.kids.find((k) => k.localName === "iframe") || null) : null; }
  querySelectorAll(sel) { const tags = sel.split(",").map((s) => s.trim()); return this.all().filter((e) => tags.includes(e.localName)); }
  contains(o) { return o === this || this.all().includes(o); }
  compareDocumentPosition(o) { return (o.at < this.at ? 2 : 4) | (o.contains(this) && o !== this ? 8 : 0); }
  closest(sel) { const tags = sel.split(",").map((s) => s.trim()); for (let e = this; e; e = e.parentElement) if (tags.includes(e.localName)) return e; return null; }
  getBoundingClientRect() { const [l, t, w, h] = this.box; return { left: l, top: t, width: w, height: h, right: l + w, bottom: t + h }; }
}
class SVGElement extends El {
  get ownerSVGElement() { for (let e = this.parentElement; e; e = e.parentElement) if (e instanceof SVGElement && e.localName === "svg") return e; return null; }
  getBBox() { const [l, t, w, h] = this.box; return { x: l, y: t, width: w, height: h }; }
  isPointInFill(p) {
    if (this.localName !== "circle") return true;
    const [l, t, w] = this.box, r = w / 2;
    return Math.hypot(p.x - (l + r), p.y - (t + r)) <= r;
  }
}
class DOMPoint { constructor(x, y) { this.x = x; this.y = y; } }
const BASE = { display: "block", visibility: "visible", opacity: "1", backgroundImage: "none",
               backgroundColor: "rgba(0, 0, 0, 0)", color: "rgb(0, 0, 0)", fill: "none", fillOpacity: "1" };
function getComputedStyle(el) { return Object.assign({}, BASE, el.style); }
let dark = true;
function matchMedia() { return { matches: dark }; }
const h = (tag, style, box, kids, text) => new El(tag, style, box, kids, text);
const s = (tag, style, box, kids, text) => new SVGElement(tag, style, box, kids, text);
function walk(root) {
  const nodes = [root, ...root.all()].filter((e) => e.text).map((e) => e.text);
  let i = 0;
  return { nextNode: () => nodes[i++] || null };
}
const pageBody = h("body", { backgroundColor: "rgb(23, 21, 19)" });
const document = { body: pageBody, documentElement: null, createTreeWalker: walk };
function card(kids) { const b = h("div", {}, [0, 0, 400, 400], kids); h("div", { backgroundColor: "rgb(30, 28, 26)" }, [0, 0, 400, 400], [b]); return b; }
"""


def _walk(scene: str):
    consts = "\n".join(ln for ln in PAGE.splitlines()
                       if "const CONTRAST_MAX_TEXTS" in ln or "const contrastSeen" in ln)
    fns = "\n".join(_block(PAGE, f"function {name}(") for name in
                    ("cssColor", "overColor", "behindColor", "luminance", "contrastRatio", "worstContrast",
                     "textContrast"))
    js = FAKE_DOM + consts + "\n" + fns + "\n" + scene
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return json.loads(out)


@needs_node
def test_the_walker_finds_black_html_text_on_the_dark_card():
    got = _walk('console.log(JSON.stringify(textContrast(card(['
                'h("p", {color: "rgb(17, 17, 17)"}, [10, 10, 200, 20], [], "black on black"),'
                'h("p", {color: "rgb(238, 238, 238)"}, [10, 40, 200, 20], [], "fine")]))));')
    assert got["text"] == "black on black" and got["fg"] == "#111111" and got["bg"] == "#1e1c1a"
    assert got["ratio"] < 1.2 and got["unmeasured"] == 0


@needs_node
def test_the_walker_judges_svg_text_against_the_filled_shape_painted_under_it():
    # Mermaid's light node colours on a dark card: dark text on a light rect reads fine. Judged against the card
    # instead, it would read about 1.4 to 1 and refuse a frame he can read.
    got = _walk('const node = s("rect", {fill: "rgb(238, 241, 245)"}, [0, 0, 200, 60]);'
                'const t = s("text", {fill: "rgb(45, 49, 66)"}, [20, 20, 100, 20], [], "Node label");'
                'const svg = s("svg", {}, [0, 0, 400, 400], [s("g", {}, [0, 0, 200, 60], [node, t])]);'
                'console.log(JSON.stringify(textContrast(card([svg]))));')
    assert got["bg"] == "#eef1f5" and got["ratio"] > 10


@needs_node
def test_svg_text_is_read_by_its_fill_not_its_css_color():
    # SVG text paints with `fill`; its CSS `color` (black by default here) is not what shows.
    got = _walk('const t = s("text", {fill: "rgb(238, 238, 238)", color: "rgb(0, 0, 0)"}, [20, 20, 100, 20], [], "Light");'
                'console.log(JSON.stringify(textContrast(card([s("svg", {}, [0, 0, 400, 400], [t])]))));')
    assert got["fg"] == "#eeeeee" and got["ratio"] > 10


@needs_node
def test_a_shape_painted_after_the_text_is_not_behind_it():
    got = _walk('const t = s("text", {fill: "rgb(45, 49, 66)"}, [20, 20, 100, 20], [], "Label");'
                'const later = s("rect", {fill: "rgb(238, 241, 245)"}, [0, 0, 200, 60]);'
                'console.log(JSON.stringify(textContrast(card([s("svg", {}, [0, 0, 400, 400], [t, later])]))));')
    assert got["bg"] == "#1e1c1a" and got["ratio"] < 4.5


@needs_node
def test_a_circle_whose_box_covers_the_text_but_not_its_fill_is_not_behind_it():
    # The text centre (110, 110) is inside the circle's box but outside the circle.
    got = _walk('const c = s("circle", {fill: "rgb(255, 255, 255)"}, [100, 100, 200, 200]);'
                'const t = s("text", {fill: "rgb(238, 238, 238)"}, [100, 100, 20, 20], [], "corner");'
                'console.log(JSON.stringify(textContrast(card([s("svg", {}, [0, 0, 400, 400], [c, t])]))));')
    assert got["bg"] == "#1e1c1a"


@needs_node
def test_text_over_a_gradient_or_a_pattern_fill_is_unmeasured_never_a_pass():
    got = _walk('const grad = h("div", {backgroundImage: "linear-gradient(red, blue)"}, [0, 0, 200, 60],'
                '  [h("span", {color: "rgb(17, 17, 17)"}, [10, 10, 50, 20], [], "on a gradient")]);'
                'const pat = s("rect", {fill: "url(\\"#p\\")"}, [0, 100, 200, 60]);'
                'const t = s("text", {fill: "rgb(17, 17, 17)"}, [10, 110, 50, 20], [], "on a pattern");'
                'console.log(JSON.stringify(textContrast(card([grad, s("svg", {}, [0, 0, 400, 400], [pat, t])]))));')
    assert got == {"ratio": None, "unmeasured": 2}


@needs_node
def test_hidden_text_and_style_text_are_skipped_and_a_live_frame_is_out_of_reach():
    got = _walk('console.log(JSON.stringify(textContrast(card(['
                'h("style", {}, [0, 0, 10, 10], [], ".x{}"),'
                'h("p", {color: "rgb(17, 17, 17)", display: "none"}, [0, 0, 10, 10], [], "hidden"),'
                'h("p", {color: "rgb(238, 238, 238)"}, [0, 20, 10, 10], [], "shown")]))));')
    assert got["text"] == "shown"
    assert _walk('console.log(JSON.stringify(textContrast(card([h("iframe")]))));') is None


@needs_node
def test_a_theme_change_measures_again():
    got = _walk('const b = card([h("p", {color: "rgb(17, 17, 17)"}, [0, 0, 10, 10], [], "x")]);'
                'const first = textContrast(b);'
                'b.parentElement.style.backgroundColor = "rgb(255, 255, 255)"; dark = false;'
                'console.log(JSON.stringify([first.ratio, textContrast(b).ratio]));')
    assert got[0] < 1.2 and got[1] > 15


def test_svg_text_is_judged_against_the_shape_under_it():
    walker = _block(PAGE, "function textContrast(")
    assert "isPointInFill" in walker and "fill" in walker
    assert "backgroundImage" in walker     # a picture or gradient behind: unmeasured


# --------------------------------------------------------------------------- the CLI's check and gate

def _status(frame, clients=1):
    return {"clients": clients, "lanes": {"magnus": [frame]}}


LOW = {"ratio": 1.1, "fg": "#111111", "bg": "#1e1c1a", "text": "Controller", "unmeasured": 0}


def test_the_threshold_is_the_one_decided():
    assert config.CANVAS_CONTRAST_MIN == 4.5


def test_canvas_check_reports_low_contrast():
    frame = {"id": "map", "kind": "html", "file": "map.html", "contrast": LOW}
    issues = cli._canvas_issues(_status(frame), "magnus")
    assert issues == [{"id": "map", "file": "map.html", "low_contrast": {**LOW, "needs": 4.5}}]
    problem = cli._canvas_problem(issues[0])
    assert problem.startswith("low_contrast: 1.1:1, #111111 on #1e1c1a")
    assert "4.5:1" in problem


def test_readable_unmeasured_and_no_page_are_no_claim():
    ok = {**LOW, "ratio": 4.6}
    assert cli._canvas_issues(_status({"id": "a", "kind": "html", "contrast": ok}), "magnus") == []
    none = {**LOW, "ratio": None, "unmeasured": 3}
    assert cli._canvas_issues(_status({"id": "a", "kind": "html", "contrast": none}), "magnus") == []
    frame = {"id": "a", "kind": "html", "contrast": LOW}
    assert cli._canvas_issues(_status(frame, clients=0), "magnus") == []


def test_a_say_showing_a_low_contrast_frame_is_refused():
    frame = {"id": "map", "kind": "svg", "file": "map.svg", "contrast": LOW, "updated_s": 99,
             "min_font_px": 14, "readable": True}
    st = {**_status(frame), "shown": {"magnus": {"id": "map", "age_s": 1}}}
    got = cli._frame_gate(st, "magnus", about="map")
    assert got and got["reason"] == "low_contrast" and got["spoke"] is False
    assert got["ratio"] == 1.1 and got["needs"] == 4.5
    assert "map.svg" in got["remedy"]


def test_markdown_is_refused_on_contrast_too():
    # The markdown exception is for tallness only: black on black is unreadable in any kind.
    frame = {"id": "note", "kind": "markdown", "file": "note.md", "contrast": LOW, "updated_s": 99,
             "min_font_px": 14, "readable": True}
    st = {**_status(frame), "shown": {"magnus": {"id": "note", "age_s": 1}}}
    got = cli._frame_gate(st, "magnus", about="note")
    assert got and got["reason"] == "low_contrast"


def test_describe_names_it():
    assert "low_contrast" in json.dumps(cli.DESCRIBE)
    assert "low_contrast" in cli.ERROR_CODES[config.FRAME_REFUSAL_CODE]


def test_the_page_measurement_reaches_the_agent_through_the_real_status_projection(monkeypatch, tmp_path):
    import asyncio
    import queue as _q

    from aiohttp.test_utils import make_mocked_request

    from command_bridge.canvas import aio
    from command_bridge.canvas import server as canvas_server
    from command_bridge.canvas.folder import FolderStore

    monkeypatch.setattr(canvas_server.state(), "store", FolderStore(tmp_path / "canvas"))
    lane = "_contrast_status"
    canvas_server.set_live(lane)
    canvas_server.apply("/frame", {"id": "map", "kind": "html", "content": "<p>x</p>", "lane": lane})
    canvas_server.apply("/placed", {"lane": lane,
                                    "frames": {"map": {"x": 0, "y": 0, "w": 800, "h": 450, "fit_scale": 1.0,
                                                       "min_font_px": 14, "contrast": LOW}},
                                    "viewport": {"visible": ["map"], "partial": [], "offscreen": [],
                                                 "scale": 1.0, "width": 1600, "height": 900}})

    def status():
        return json.loads(asyncio.run(aio.handle_canvas_status(
            make_mocked_request("GET", "/canvas/status"))).body.decode())

    sub = _q.Queue()
    canvas_server._subscribers.append(sub)
    try:
        st = status()
        assert st["lanes"][lane][0].get("contrast") == LOW, "the page's measurement rides through"
        issues = cli._canvas_issues(st, lane)
        assert issues and issues[0]["low_contrast"]["ratio"] == 1.1, "and `say` reports it"
        assert canvas_server._frame_view(lane, "map", measured=True).get("contrast") == LOW
        assert "contrast" not in canvas_server._frame_view(lane, "map", measured=False)   # no page, no reading
    finally:
        canvas_server._subscribers.remove(sub)
        st = status()
        canvas_server._viewport.pop(lane, None)
        canvas_server._geometry.pop(lane, None)
        canvas_server._lanes.pop(lane, None)
    assert st["lanes"][lane][0].get("contrast") is None and not cli._canvas_issues(st, lane)
