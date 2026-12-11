"""The view fills the page and the bars are glass over it; what fits in the view, TNI and the speaking bubble all read
one measure of where the glass is.

JJ: "draw the T and I window like in the whole uh avail available real estate except
at the top bar" · "the agent cards on the left would be drawn on top of the TNI or sunflower views". On the
mock: "I like this ... the glass bar where the agent cards sit should go the full height". Then: "the agent
speech bubbles should appear on top of the screen right below the top bar." The page functions run under node (skipped
without it); the CSS itself is checked in a browser by scripts/layout.py.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
CASES = json.loads((ROOT / "tests" / "fixtures" / "tni_insets.json").read_text(encoding="utf-8"))
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# What each fixture case is made of, measured on the page: the top bar's bottom edge, the phone's dot row (its height
# plus the 6 px gap, wvTop), the tree's glass strip (--wv-left), and the open transcript (a column, or a phone panel).
PARTS = {
    "desktop-folded": {"head": 40, "band": 0, "strip": 226, "logRight": 0, "logBottom": 0},
    "desktop-transcript": {"head": 40, "band": 0, "strip": 226, "logRight": 277.35, "logBottom": 0},
    "phone": {"head": 40, "band": 40, "strip": 0, "logRight": 0, "logBottom": 0},
    "phone-transcript": {"head": 40, "band": 40, "strip": 0, "logRight": 0, "logBottom": 258},
}


@needs_node
def test_the_insets_tni_fits_against_are_the_ones_the_page_computes():
    # The fixture is the contract with TNI (regulus: TNI keeps a byte copy and fits its floors against it).
    got = _node(_fn("glassInsets") + "\nconst P = " + json.dumps(PARTS) + ";\n"
                "process.stdout.write(JSON.stringify(Object.fromEntries("
                "Object.entries(P).map(([k, m]) => [k, glassInsets(m)]))));")
    for case in CASES:
        want = {k: v for k, v in case["message"].items() if k != "tni"}
        assert got[case["name"]] == want, case["name"]
    assert {c["name"] for c in CASES} == set(PARTS)


TNI_REPO = ROOT.parent / "tokens-not-included"
TNI_COPY = "web/fixtures/insets/cb-insets.json"


@pytest.mark.skipif(not (TNI_REPO / "HEAD").exists() and not (TNI_REPO / ".git").exists(),
                    reason="no TNI checkout beside this repo")
def test_tni_fits_against_the_same_cases_this_page_sends():
    # mizar: "one file both repos read, or a byte check that fails on drift". TNI ships apart and
    # keeps a copy (regulus); compared parsed, since the two checkouts may differ in line endings. A copy
    # missing from TNI's main fails too: TNI's side must be live before this page posts insets (mizar's deploy order).
    out = subprocess.run(["git", "-C", str(TNI_REPO), "show", f"main:{TNI_COPY}"],
                         capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, f"TNI main has no {TNI_COPY}: {out.stderr.strip()}"
    assert json.loads(out.stdout) == CASES


@needs_node
def test_the_colony_is_told_on_a_change_and_on_every_new_document_not_every_second():
    out = _node("let colonyFrame = { contentWindow: { sent: [], postMessage(m, o) { this.sent.push([m, o]); } } };\n"
                "const location = { origin: 'http://127.0.0.1:8765' };\n"
                "let G = { top: 40, left: 226, right: 0, bottom: 0 };\nconst glassNow = () => G;\n"
                "let colonyInsetsSent = \"\";\n" + _fn("colonyInsets") + "\n"
                "colonyInsets(false); colonyInsets(false);            // the 1 s re-sync, nothing changed: one post\n"
                "G = { top: 40, left: 226, right: 277, bottom: 0 }; colonyInsets(false);   // the transcript opened\n"
                "colonyInsets(true);                                  // a new document (TNI reloaded): told again\n"
                "process.stdout.write(JSON.stringify(colonyFrame.contentWindow.sent));")
    assert [m for m, _ in out] == [
        {"tni": "insets", "top": 40, "left": 226, "right": 0, "bottom": 0},
        {"tni": "insets", "top": 40, "left": 226, "right": 277, "bottom": 0},
        {"tni": "insets", "top": 40, "left": 226, "right": 277, "bottom": 0},
    ]
    assert {o for _, o in out} == {"http://127.0.0.1:8765"}   # same origin only, like pause and resume


@needs_node
def test_the_speaking_bubble_sits_under_the_top_bar_right_of_the_cards():
    out = _node(_fn("saidSpot") + "\nprocess.stdout.write(JSON.stringify(["
                "saidSpot({ top: 40, left: 226, right: 0, bottom: 0 }, 1849),"
                "saidSpot({ top: 52, left: 226, right: 0, bottom: 0 }, 1849),"   # a taller top bar moves it down
                "saidSpot({ top: 80, left: 0, right: 0, bottom: 0 }, 411)]));")
    assert out == [{"top": 48, "left": 242, "maxWidth": 1591}, {"top": 60, "left": 242, "maxWidth": 1591},
                   {"top": 88, "left": 16, "maxWidth": 379}]


@needs_node
def test_a_box_dropped_under_the_glass_is_pushed_out_of_it():
    # fleetObstacles: the repo boxes stay out of the top bar, the cards' column and an open transcript.
    out = _node("const F = { canvas: { clientWidth: 1849, clientHeight: 1103 }, nodes: [] };\n"
                "const wvLeft = () => 258, wvTop = () => 0;\n"
                "const glassParts = () => ({ head: 40, band: 0, strip: 226, logRight: 277, logBottom: 0 });\n"
                + _fn("fleetObstacles") + "\n"
                "const rn = { box: { x0: 0, y0: 0, x1: 10, y1: 10 } };\n"
                "process.stdout.write(JSON.stringify(fleetObstacles(rn, false)));")
    assert {"x0": -1e6, "y0": -1e6, "x1": 1e6, "y1": 40} in out          # the top bar
    assert {"x0": 1849 - 277, "y0": -1e6, "x1": 1e6, "y1": 1e6} in out   # the open transcript
    assert {"x0": -1e6, "y0": -1e6, "x1": 258, "y1": 1e6} in out        # the cards' column, as before
