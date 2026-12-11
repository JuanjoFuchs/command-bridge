"""The canvas page's own styles never reach inside a frame.

JJ, on a tasks mock in his laptop canvas: "it's weird ... These are not cards, these are lines."
The frame named its task boxes `.card`, and the page's own `.card` rule (its frame chrome: position:absolute,
width:max-content) is global, so every task box was absolutely positioned and they stacked into lines. A frame's HTML
renders inline in the page, so any page rule keyed on a bare common class reaches it: `.card`, `.lane`, `.halo`.

The page's chrome rules are therefore qualified by what only the page's own elements carry: a card is
`.card[data-frame]` (data-frame is set on every card the page makes), the lane chips live in `#lanes`, a halo is a
direct child of `#stage`. The JS that finds a card does the same. Text checks on the rendered page: no browser.
"""
import json
import re
import shutil
import subprocess

import pytest

from command_bridge.canvas import server as canvas

PAGE = canvas.render()
CSS = re.sub(r"/\*.*?\*/", "", "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", PAGE, re.S)), flags=re.S)
JS = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", PAGE, re.S))


def _selectors():
    for m in re.finditer(r"([^{}]+)\{[^{}]*\}", CSS):
        for sel in m.group(1).split(","):
            sel = " ".join(sel.split())
            if sel and not sel.startswith("@"):
                yield sel


def test_every_card_rule_names_a_real_card():
    bare = [s for s in _selectors() if re.search(r"\.card(?![\w-])(?!\[data-frame\])", s)]
    assert not bare, ("a page rule a frame's own .card would match", bare[:6])


def test_the_lane_chip_and_halo_rules_are_scoped_to_where_the_page_puts_them():
    lane = [s for s in _selectors() if re.search(r"(^|[\s>+~])\.lane(?![\w-])", s) and not s.startswith("#lanes")]
    halo = [s for s in _selectors() if re.search(r"\.halo(?![\w-])", s) and not s.startswith("#stage > .halo")]
    assert not lane and not halo, (lane, halo)


def test_the_page_never_looks_up_a_bare_card_in_script():
    bare = re.findall(r"""closest\(\s*["']\.card(?![\w-])(?!\[data-frame\])[^"']*["']""", JS)
    bare += re.findall(r"""querySelector(?:All)?\(\s*["']\.card(?![\w-])(?!\[data-frame\])[^"']*["']""", JS)
    assert not bare, bare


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


_NODE = shutil.which("node")


@pytest.mark.skipif(_NODE is None, reason="node not on PATH")
def test_a_frames_own_halo_and_pointed_survive_a_point():
    """mizar on 5b0aa27 (vela 11:35): the page's JS cleared `.pointed` and removed `.halo` across the whole stage, so a
    frame's own elements of those names lost their class or were deleted on every point. The page clears only what it
    made: a halo straight under the stage, and what it marked `data-cb-pointed`. A stand-in stage answers each selector
    as a browser would."""
    js = """
const stage = {};
function El(cls, parent, attrs) {
  const el = { cls: new Set(cls), parent, attrs: Object.assign({}, attrs), removed: false,
    classList: { add: c => el.cls.add(c), remove: c => el.cls.delete(c), contains: c => el.cls.has(c) },
    setAttribute(k, v) { el.attrs[k] = v; }, removeAttribute(k) { delete el.attrs[k]; },
    hasAttribute(k) { return k in el.attrs; }, remove() { el.removed = true; } };
  return el;
}
const body = El([], stage);
const own = { halo: El(['halo'], body), pointed: El(['pointed'], body) };   // the frame's own
const target = El([], body);
const pageHalo = El(['halo'], stage);
const all = [own.halo, own.pointed, target, pageHalo];
stage.querySelectorAll = sel => all.filter(e => !e.removed && (
  sel === '.halo' ? e.cls.has('halo') : sel === ':scope > .halo' ? e.cls.has('halo') && e.parent === stage :
  sel === '.pointed' ? e.cls.has('pointed') : sel === '[data-cb-pointed]' ? ('data-cb-pointed' in e.attrs) : false));
stage.querySelector = sel => stage.querySelectorAll(sel)[0] || null;
let lastPointed = '';
const findEls = () => [target];
const beatOf = () => null;
const halo = () => {};
// point() also drives an animation frame's own highlight (test_anim_highlight.py); none is pointed at here.
let litAnim = null, beatAsked = null;
const lightOf = () => null;
""" + _block(PAGE, "function point(") + """
point('#target');
point('#target');
console.log(JSON.stringify({ ownHalo: !own.halo.removed, ownPointed: own.pointed.cls.has('pointed'),
  pageHaloGone: pageHalo.removed, targetLit: 'data-cb-pointed' in target.attrs,
  targetClass: target.cls.has('pointed') }));
"""
    got = json.loads(subprocess.run([_NODE, "-e", js], capture_output=True, text=True, encoding="utf-8", check=True, timeout=20).stdout)
    assert got == {"ownHalo": True, "ownPointed": True, "pageHaloGone": True, "targetLit": True,
                   "targetClass": False}, got   # mizar's nit on 7086f8b: the mark is the attribute, never the class


def test_the_page_never_touches_a_pointed_class():
    assert not re.findall(r"""classList\.\w+\(\s*["']pointed["']""", JS), "the page's mark is data-cb-pointed only"
    bare = [s for s in _selectors() if re.search(r"\.pointed(?![\w-])", s)]
    assert not bare, ("a page rule a frame's own .pointed would match", bare[:6])


def test_the_page_finds_its_halo_and_its_pointer_by_what_only_it_sets():
    assert not re.findall(r"""querySelector(?:All)?\(\s*["']\.halo""", JS), "a halo lookup a frame's own .halo would match"
    assert not re.findall(r"""querySelector(?:All)?\(\s*["']\.pointed""", JS)
    assert not re.findall(r"""classList\.contains\(\s*["']pointed""", JS), "read the page's mark, not the class"
    point = _block(JS, "function point(")
    assert "data-cb-pointed" in point, point


def test_every_pointed_rule_names_what_the_page_pointed():
    bare = [s for s in _selectors() if re.search(r"\.pointed(?![\w-])(?!\[data-cb-pointed\])", s)]
    assert not bare, bare


def test_every_card_the_page_makes_carries_data_frame():
    made = [m.start() for m in re.finditer(r'className = "card"', JS)]
    assert made, "the page makes its cards with className = \"card\""
    for at in made:
        assert "dataset.frame = " in JS[at:at + 200], JS[at:at + 200]
