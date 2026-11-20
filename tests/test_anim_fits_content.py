"""An .anim.html frame is sized to its content, so no animation can ever show a scrollbar.

JJ 2026-11-19 15:35:38: "wait, this bandwidth frame is showing a scroll bar. Why?" · 15:36:00: "But I thought the frames
would accommodate the content and not the other way around." The canvas sized an animation's box from
window.width/height alone (default 1280x720); a file that drew taller than that (talk-03: a width-fit svg, 868 px)
scrolled inside a box he can't even scroll (pointer-events: none). The page can't read a sandboxed opaque-origin
document, so the frame says its size: ANIM_DRIVER, appended to every .anim.html, reports the content's scroll size
whenever it overflows the box ({cbAnim: true, size: {width, height}}), and the page takes it only from that frame's own
window and grows the box to it. window.width/height stay the first guess. Run under node (skipped without it).
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _driver_js() -> str:
    m = re.search(r'const ANIM_DRIVER = ("<script>.*?<" \+ "/script>");', CANVAS, re.S)
    assert m, "no ANIM_DRIVER in canvas/page.py"
    return m.group(1)


def _run_driver(scroll, client, after_load: str = "") -> dict:
    """Load ANIM_DRIVER into a fake frame whose document scrolls to `scroll` inside a box of `client`, fire load, and
    return what it posted to the page and what it set on the document."""
    return _node(r"""
const posted = [], listeners = {}, observers = [];
globalThis.window = globalThis;
globalThis.performance = globalThis.performance || { now: () => 0 };
const docEl = { scrollWidth: %d, scrollHeight: %d, clientWidth: %d, clientHeight: %d, style: {} };
globalThis.document = { documentElement: docEl, body: { style: {} } };
globalThis.parent = { postMessage: (m) => posted.push(m) };
globalThis.addEventListener = (t, f) => { (listeners[t] = listeners[t] || []).push(f); };
globalThis.requestAnimationFrame = () => 0;
globalThis.ResizeObserver = class { constructor(f) { this.f = f; observers.push(this); } observe() {} };
globalThis.duration = 10; globalThis.seek = () => {};
const html = %s;
const js = html.replace(/^<script>/, "").replace(/<\/script>$/, "");
(0, eval)(js);
(listeners.load || []).forEach(f => f());
%s
process.stdout.write(JSON.stringify({ posted, overflow: docEl.style.overflow, observers: observers.length }));
""" % (scroll[0], scroll[1], client[0], client[1], _driver_js(), after_load))


@needs_node
def test_a_frame_taller_than_its_box_reports_its_content_size():
    # talk-03 before its own fix: declared nothing, so a 1280x720 box; the width-fit svg ran 868 tall.
    out = _run_driver((1280, 868), (1280, 720))
    sizes = [m["size"] for m in out["posted"] if "size" in m]
    assert sizes == [{"width": 1280, "height": 868}], out


@needs_node
def test_a_frame_that_fits_its_box_reports_nothing():
    out = _run_driver((1120, 760), (1120, 760))
    assert not [m for m in out["posted"] if "size" in m], out


@needs_node
def test_it_reports_again_when_the_content_grows_and_only_when_it_changed():
    out = _run_driver((1280, 868), (1280, 720), after_load="""
docEl.scrollHeight = 900; observers.forEach(o => o.f());     // the content grew
observers.forEach(o => o.f());                               // nothing changed: no second message""")
    sizes = [m["size"] for m in out["posted"] if "size" in m]
    assert sizes == [{"width": 1280, "height": 868}, {"width": 1280, "height": 900}], out
    assert out["observers"] >= 1


@needs_node
def test_content_that_grows_with_the_box_is_asked_for_once_and_never_again():
    # mizar 15:48: a 100vh frame with the default 8 px body margin overflows by 16 px at EVERY size, so each grow
    # would bring another ask, up to 4000 px, re-packing the board under his camera. The overflow came back
    # unchanged after a grow: it grows with the box, so the driver stops asking.
    out = _run_driver((1280, 736), (1280, 720), after_load="""
for (let i = 0; i < 6; i++) {
  docEl.clientHeight = docEl.scrollHeight; docEl.scrollHeight += 16;   // the page grew the box; content grew too
  observers.forEach(o => o.f());
}""")
    sizes = [m["size"] for m in out["posted"] if "size" in m]
    assert len(sizes) <= 2 and sizes[0] == {"width": 1280, "height": 736}, sizes


@needs_node
def test_it_never_asks_more_than_three_times():
    out = _run_driver((1280, 800), (1280, 720), after_load="""
for (let i = 0; i < 10; i++) { docEl.scrollHeight += 50 + i * 7; observers.forEach(o => o.f()); }""")
    assert len([m for m in out["posted"] if "size" in m]) <= 3, out


@needs_node
def test_the_frame_never_shows_a_scrollbar_while_it_waits_to_be_grown():
    # Nothing inside an animation can be scrolled (the iframe takes no pointer): a scrollbar only ever hides content.
    assert _run_driver((1280, 868), (1280, 720))["overflow"] == "hidden"


# --- the page's side: only that frame's own window, within bounds -----------------------------------------------------

def _fn(name: str) -> str:
    start = CANVAS.rindex("\n", 0, CANVAS.index(f"function {name}(")) + 1
    return CANVAS[start:CANVAS.index("\n  }\n", start) + len("\n  }")]


@needs_node
def test_the_page_takes_a_size_only_from_that_frames_own_window_and_clamps_it():
    out = _node(_fn("animSize") + r"""
const mine = { n: 1 }, other = { n: 2 };
const evs = [
  { source: mine, data: { cbAnim: true, size: { width: 1280, height: 868 } } },
  { source: other, data: { cbAnim: true, size: { width: 1280, height: 868 } } },
  { source: mine, data: { cbAnim: true, size: { width: 99999, height: 3 } } },
  { source: mine, data: { cbAnim: true, size: { width: "x", height: 868 } } },
  { source: mine, data: { cbAnim: true, ok: true, width: 1280, height: 720 } },
  { source: mine, data: { size: { width: 1280, height: 868 } } },
];
process.stdout.write(JSON.stringify(evs.map(e => animSize(e, mine))));""")
    assert out[0] == {"width": 1280, "height": 868}
    assert out[1] is None                      # another frame's window
    assert out[2] == {"width": 4000, "height": 120}
    assert out[3] is None and out[4] is None and out[5] is None


def test_the_page_listens_for_size_on_every_animation_and_lets_go_when_it_is_gone():
    start = CANVAS.index('msg.kind === "anim"')
    block = CANVAS[start:CANVAS.index("} else {", start)]
    assert "animSize(e, frame.contentWindow)" in block
    assert "frame.isConnected" in block and 'removeEventListener("message"' in block
