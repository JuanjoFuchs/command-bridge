"""Which lanes hold a frame, answered without parsing any document.

Measured on the live server (one page open, the fleet view polling every 2.5 s): `board.frames` cost 51 ms a call, 7 s
of 333. `_canvas_frame_lanes` asked `_rendered` of every lane, and `_rendered` regex-parses every document frame's text
(`_embedded`) to hide the images a document draws inside itself. But an image is hidden that way only when a NON-HIDDEN
document on the same lane embeds it, and that document is itself a frame of the lane; so a lane has a rendered frame
exactly when it has any frame that is not hidden. The test below holds the two answers equal over many random lanes,
and that the answer reads no document text.
"""
import random

from command_bridge import server
from command_bridge.canvas import folder as canvas_folder
from command_bridge.canvas import server as canvas_server

KINDS = ["markdown", "html", "svg", "image", "image", "mermaid", "vega", "anim"]


def _lane(rng: random.Random) -> dict:
    frames: dict = {}
    images = [f"pic{i}.png" for i in range(rng.randint(0, 4))]
    for i in range(rng.randint(0, 6)):
        kind = rng.choice(KINDS)
        f: dict = {"kind": kind, "hidden": rng.random() < 0.4}
        if kind == "image":
            f["file"] = rng.choice(images) if images else f"lone{i}.png"
            if rng.random() < 0.3:
                f["shown_at"] = 1.0                      # shown long ago: still embedded
        elif kind in canvas_server.DOCUMENT_KINDS:
            f["content"] = " ".join(f"![x]({p})" for p in images if rng.random() < 0.6) or "words"
        frames[f"f{i}"] = f
    return frames


def _old(lanes: dict) -> set:
    return {ln for ln, frames in lanes.items() if canvas_server._rendered(frames)}


def test_a_lane_has_a_frame_exactly_when_the_old_rule_said_so(monkeypatch):
    rng = random.Random(1207)
    lanes = {f"lane{i}": _lane(rng) for i in range(400)}
    st = canvas_server.state()
    monkeypatch.setattr(st, "lanes", lanes)
    want = _old(lanes)
    assert 0 < len(want) < len(lanes), "the sample must hold lanes both ways, or it proves nothing"
    assert server._canvas_frame_lanes() == want


def test_it_reads_no_document_text(monkeypatch):
    lanes = {"a": {"doc": {"kind": "markdown", "content": "![x](p.png)", "hidden": False},
                   "p": {"kind": "image", "file": "p.png", "hidden": False}},
             "b": {"old": {"kind": "html", "content": "<p>x</p>", "hidden": True}}}
    monkeypatch.setattr(canvas_server.state(), "lanes", lanes)

    def no(_text):
        raise AssertionError("parsed a document to say whether a lane holds a frame")
    monkeypatch.setattr(canvas_folder, "embedded_refs", no)
    assert server._canvas_frame_lanes() == {"a"}
