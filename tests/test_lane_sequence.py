"""A lane's arrow order: `canvas sequence` names the frames Left/Right walk, in order.

JJ: "Can you reorganize the frames so that the whole talk, including the agenda, I can follow
through the arrows." magnus's lane holds ~600 frames in creation order; the talk is nine of them. `canvas sequence`
writes `_sequence.txt` in the lane folder (a text frame by extension, so the running watcher carries it to the page
with no restart); the page reads it, never draws it, and steps exactly those ids that are on the lane and sized.
Without one, the arrows walk creation order as before. CLI driven through `cli.main`; page functions under node.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import cli, config
from command_bridge.canvas.server import canvas_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


@pytest.fixture
def lane() -> pathlib.Path:
    d = canvas_root(config.DEFAULT_SESSION) / "magnus"
    d.mkdir(parents=True, exist_ok=True)
    for name in ("talk-plan.md", "talk-01-typing.anim.html", "old-thing.md", "talk-02-speeds.anim.html"):
        (d / name).write_text("x", encoding="utf-8")
    return d


def run(capsys, *argv: str) -> dict:
    cli.main(["canvas", *argv])
    return json.loads(capsys.readouterr().out)


def test_sequence_writes_the_order_and_reports_what_is_not_on_the_lane_yet(lane, capsys):
    out = run(capsys, "sequence", "talk-plan", "talk-01-typing.anim.html", "talk-02-speeds", "github-qr",
              "--lane", "magnus")
    assert out["sequence"] == ["talk-plan", "talk-01-typing", "talk-02-speeds", "github-qr"]
    assert out["missing"] == ["github-qr"]
    text = (lane / "_sequence.txt").read_text(encoding="utf-8")
    assert [ln for ln in text.splitlines() if ln and not ln.startswith("#")] == out["sequence"]


def test_no_ids_shows_it_and_clear_drops_it(lane, capsys):
    run(capsys, "sequence", "talk-plan", "talk-01-typing", "--lane", "magnus")
    assert run(capsys, "sequence", "--lane", "magnus")["sequence"] == ["talk-plan", "talk-01-typing"]
    out = run(capsys, "sequence", "--clear", "--lane", "magnus")
    assert out["cleared"] is True and not (lane / "_sequence.txt").exists()
    assert run(capsys, "sequence", "--lane", "magnus")["sequence"] == []


def test_a_repeat_is_dropped_and_a_path_is_refused(lane, capsys):
    assert run(capsys, "sequence", "talk-plan", "talk-plan", "--lane", "magnus")["sequence"] == ["talk-plan"]
    out = run(capsys, "sequence", "talk-plan", "../vela/x", "--lane", "magnus")
    assert out["code"] == "invalid_input"


def test_it_needs_a_lane(lane, capsys):
    assert run(capsys, "sequence", "talk-plan")["code"] == "invalid_input"


def test_the_other_actions_still_take_one_frame(lane, capsys):
    out = run(capsys, "copy", "a", "b", "--from", "vela", "--lane", "magnus")
    assert out["code"] == "invalid_input"


def test_the_sequence_file_is_a_frame_the_watcher_carries():
    # A text frame by extension: the running server's watcher sends it to the page like any edit, no restart.
    from command_bridge.canvas import folder
    assert folder.kind_of(cli.SEQUENCE_FILE) == ("text", "_sequence")
    assert not folder.ignored(cli.SEQUENCE_FILE)


# --- the page ------------------------------------------------------------------------------------------------------

def _fn(name: str) -> str:
    start = CANVAS.rindex("\n", 0, CANVAS.index(f"function {name}(")) + 1
    return CANVAS[start:CANVAS.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_the_page_reads_one_id_per_line_with_comments_and_repeats_dropped():
    prog = _fn("parseSequence") + r"""
process.stdout.write(JSON.stringify(parseSequence("# order\ntalk-plan\r\n\ntalk-01  # the typing one\ntalk-plan\n")));"""
    assert _node(prog) == ["talk-plan", "talk-01"]


_STEP = r"""
const sequences = new Map(); let live = "magnus";
let order = ["_status", "old-thing", "talk-02", "talk-plan", "talk-01", "unsized"];
const sized = { el: { dataset: {}, offsetWidth: 10, offsetHeight: 10 } };
const cards = new Map([["_status", sized], ["old-thing", sized], ["talk-02", sized], ["talk-plan", sized],
                       ["talk-01", sized], ["unsized", { el: { dataset: {}, offsetWidth: 0, offsetHeight: 0 } }]]);
"""


@needs_node
def test_without_a_sequence_the_arrows_walk_creation_order_as_before():
    assert _node(_STEP + _fn("steppable") + "\nprocess.stdout.write(JSON.stringify(steppable()));") == [
        "old-thing", "talk-02", "talk-plan", "talk-01"]


@needs_node
def test_with_a_sequence_the_arrows_walk_it_first_then_the_rest_of_the_lane():
    # vela: the sequence's frames that are on the lane, in its order, then the rest of the lane in
    # creation order, so a sequence can never leave a frame out of reach.
    out = _node(_STEP + _fn("steppable") + r"""
sequences.set("magnus", ["talk-plan", "talk-01", "missing-one", "talk-02", "unsized"]);
const a = steppable(); live = "vela"; const b = steppable();
process.stdout.write(JSON.stringify([a, b]));""")
    assert out[0] == ["talk-plan", "talk-01", "talk-02", "old-thing"]
    assert out[1] == ["old-thing", "talk-02", "talk-plan", "talk-01"]   # another lane: its own order


@needs_node
def test_a_stale_sequence_whose_frames_are_all_gone_still_leaves_the_arrows():
    # JJ: "I have noticed that the arrows to navigate frames are gone. Why?" magnus's
    # _sequence.txt named art-1..art-6, none still on his lane: the walk was empty and the bar hid.
    out = _node(_STEP + _fn("steppable") + r"""
sequences.set("magnus", ["art-1", "art-2", "art-3", "art-4", "art-5", "art-6"]);
process.stdout.write(JSON.stringify(steppable()));""")
    assert out == ["old-thing", "talk-02", "talk-plan", "talk-01"]


@needs_node
def test_a_sequence_may_still_name_a_background_frame_but_the_rest_skip_them():
    out = _node(_STEP + _fn("steppable") + r"""
sequences.set("magnus", ["talk-01", "_status"]);
process.stdout.write(JSON.stringify(steppable()));""")
    assert out == ["talk-01", "_status", "old-thing", "talk-02", "talk-plan"]


def test_the_page_never_draws_the_sequence_and_forgets_it_when_it_goes():
    start = CANVAS.index('es.addEventListener("frame"')
    frame = CANVAS[start:CANVAS.index("await place(msg)", start)]
    assert "msg.id === SEQUENCE_ID" in frame and "return;" in frame
    start = CANVAS.index('es.addEventListener("remove"')
    assert "sequences.delete" in CANVAS[start:CANVAS.index("});", start)]
    start = CANVAS.index('es.addEventListener("sync"')
    assert "id !== SEQUENCE_ID" in CANVAS[start:CANVAS.index("synced = true", start)]
