"""The agents' tree column folds to a thin rail, and every fit takes the width it gives back.

JJ: "I would like um to be able to collapse the agent card's sidebar." vela:
"Leave the collapsed view plain with just the chevron for now." The page functions run under node (skipped without
it); the fold itself, the handle and the remembered state are checked in a browser on a ?mock=fleet page.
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

TREE_RIGHT = 218   # wvGeom's right edge on a desktop: L 16 + IND 30 + CHIPW 172


def _line_fn(name: str) -> str:
    m = re.search(r"^  function " + name + r"\(.*$", PAGE, re.M)
    assert m, name
    return m.group(0)


def _run(expr: str):
    assert NODE is not None
    prog = ("const WV_FOLD_W = 36;\n" + _line_fn("wvStripOf") + "\n" + _line_fn("wvLeftOf") + "\n"
            "process.stdout.write(JSON.stringify(" + expr + "));")
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_rail_is_the_width_the_page_names():
    assert re.search(r"const WV_FOLD_W = 36\b", PAGE), \
        "the folded rail is 36 px (a lead's dot with its live ring, JJ); the tests below assume it"


@needs_node
def test_folded_the_glass_strip_is_the_rail_and_open_it_is_the_tree():
    got = _run(f"[wvStripOf(false, false, {TREE_RIGHT}), wvStripOf(false, true, {TREE_RIGHT}), "
               f"wvStripOf(true, false, {TREE_RIGHT}), wvStripOf(true, true, {TREE_RIGHT})]")
    assert got == [226, 36, 0, 0], "open: the tree + 8; folded: the rail; the phone's dot row has no strip either way"


@needs_node
def test_every_fit_keeps_clear_of_the_rail_not_the_tree_once_folded():
    got = _run(f"[wvLeftOf(false, false, {TREE_RIGHT}, 1400), wvLeftOf(false, true, {TREE_RIGHT}, 1400), "
               f"wvLeftOf(false, true, {TREE_RIGHT}, 500), wvLeftOf(true, true, {TREE_RIGHT}, 1400)]")
    assert got == [258, 76, 46, 0], "folded, the views start 40 px (10 on a narrow page) right of the rail"
