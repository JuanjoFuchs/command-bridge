"""A repo box's title strip scales WITH the zoom, not with its square.

Found rendering the sunflower stills (procyon, 2026-11-15; backlogged in the CB note, vela 17:39: fix it, red first):
`cap = (rf + 9) * sc` where `rf = round(11 * sc)` is already scaled, so the strip is about 11 sc^2 px. At 3.9x the `⌘ git`
box was mostly an empty band with its title pushed off the top of a still. The title font grows linearly with the zoom
(spec: "sizes scale WITH the zoom", JJ), so the strip that holds it must too.

`repoBoxStrip` is pure and run here in node.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import server

INDEX = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _strip(*zooms):
    js = (_block(INDEX, "function repoBoxStrip(") +
          f"\nconsole.log(JSON.stringify({json.dumps(list(zooms))}.map(repoBoxStrip)));")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_the_title_strip_grows_linearly_with_the_zoom():
    one, three = _strip(1, 3)
    ratio = three["cap"] / one["cap"]
    assert 2.7 <= ratio <= 3.3, f"3x zoom made the strip {ratio:.1f}x taller (was ~6.3x: the square of the zoom)"


@needs_node
def test_the_strip_still_holds_its_title_at_every_zoom():
    """The fix must not shrink the strip under its own text: the font plus a margin fits at small and large zooms."""
    for s in _strip(0.3, 0.5, 1, 2.4, 4, 8):
        assert s["cap"] >= s["rf"] + 2, s
        assert s["cap"] <= s["rf"] * 2.5, f"no empty band: {s}"


def _stacked_at(zoom):
    """Two repo boxes, B dropped 8 px under A at 1x (a legal drop: nudgeFree's gap), then shown at `zoom`. Returns
    pinShown's offset for B against A, the way the page asks it: B's pin rect against the other pins' rects."""
    blocks = "\n".join(_block(INDEX, f"function {f}(") for f in ("repoBoxStrip", "repoBoxRects", "nudgeFree", "pinShown"))
    js = blocks + f"""
const lbl = (sc) => 0.55 * repoBoxStrip(sc).rf * 14;            // a 14-char name, measured at the strip's font
const at = (c, sc) => repoBoxRects(c.x0 * sc, c.y0 * sc, c.x1 * sc, c.y1 * sc, lbl(sc), sc);
const A = {{x0: 0, y0: 0, x1: 100, y1: 40}};
const a1 = at(A, 1), s1 = repoBoxStrip(1);
const top = a1.box.y1 + 8 + s1.cap + 2;                          // B's content top so B's box starts 8 px under A's
const B = {{x0: 0, y0: top, x1: 100, y1: top + 40}};
const sc = {zoom}, a = at(A, sc), b = at(B, sc);
console.log(JSON.stringify(pinShown([0, 0], b.core, [0, 0], [a.core], sc).off));"""
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_two_stacked_pins_stay_where_they_were_dropped_at_any_zoom():
    """mizar on e9eb93b (via vela 17:41): the strip's font floors at 8 px, so zoomed OUT a box grows past its zoom
    (0.3x: +4.7 px) while the 8 px gap a drop left shrinks to 2.4 px; two stacked pins touch at 0.5x, overlap below
    it, and pinShown nudges them on screen. A legal drop stays apart at any zoom."""
    for zoom in (1, 0.5, 0.3):
        assert _stacked_at(zoom) == [0, 0], f"a legal pin nudged at {zoom}x"


def test_pins_are_kept_apart_by_the_core_rect():
    assert "pinShown(pinned[repo], rn.boxCore" in INDEX, "the shown pin uses its core rect"
    drop = _block(INDEX, "function fleetDrop(")
    assert "nudgeFree(rn.boxCore" in drop, "the drop is judged on the core rect too"
    obs = _block(INDEX, "function fleetObstacles(")
    assert "boxCore" in obs, "the other boxes are obstacles by their core rects"


def test_the_render_draws_boxes_from_the_one_strip_rule():
    render = INDEX[INDEX.index("// repo bounding boxes"):INDEX.index("if (F.mode === \"tree\") fleetTreeLinks")]
    assert "repoBoxStrip(sc)" in render and "(rf + 9) * sc" not in render
