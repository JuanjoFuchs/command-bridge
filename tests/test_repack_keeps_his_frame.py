"""A re-pack never moves the frame he is looking at out from under him.

JJ: "I saw that you were showing me this frame, but you didn't speak. Why?" Repro (procyon's
camera_probe on an isolated copy of magnus's lane, 13:56): `canvas copy` of a bigger anthropic-ant-live grew it
775 -> 913 px, the packer re-flowed the lane, and v02-cli-loop, the frame on his screen, moved 1493 px in canvas space.
The camera followed only because the probe's look was 3 s old (holdLook, 30 s); his was minutes old, so the board slid
under a camera that did not move. Now any re-pack keeps the frame in view where it was on the screen. The pure shift
runs under node (skipped without it); the real page is camera_probe.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = CANVAS.rindex("\n", 0, CANVAS.index(f"function {name}(")) + 1
    return CANVAS[start:CANVAS.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_the_camera_moves_with_the_frame_so_the_screen_shows_the_same_thing():
    out = _node(_fn("followShift") + r"""
const cam = { x: -9311, y: -16816, k: 0.655 };
const moved = followShift(cam, { x: 14811, y: 25696 }, { x: 16304, y: 25696 });
// The frame's screen spot before and after: x*k + cam.x
const before = 14811 * cam.k + cam.x, after = 16304 * moved.k + moved.x;
process.stdout.write(JSON.stringify({ same: Math.abs(before - after) < 0.01, k: moved.k, y: moved.y }));""")
    assert out == {"same": True, "k": 0.655, "y": -16816}


@needs_node
def test_a_frame_that_did_not_move_leaves_the_camera_alone():
    out = _node(_fn("followShift") + r"""
const cam = { x: 5, y: 6, k: 1 };
process.stdout.write(JSON.stringify(followShift(cam, { x: 10, y: 10 }, { x: 10, y: 10 }) === null));""")
    assert out is True


@needs_node
def test_a_card_never_packed_has_no_place_to_follow():
    """A reloaded page builds every card at the canvas origin, unpacked. The first pack then follows whichever card sat
    at the view's centre FROM the origin TO its packed place, and the camera, restored to where he left it, moved by
    that card's whole offset: the neighbour was named after a canvas reload, a session back and a restart."""
    out = _node(_fn("placedAt") + r"""
const fresh = { style: { left: "" }, offsetLeft: 0, offsetTop: 0 };
const packed = { style: { left: "463px" }, offsetLeft: 463, offsetTop: 0 };
process.stdout.write(JSON.stringify([placedAt(fresh), placedAt(packed), placedAt(null)]));""")
    assert out == [None, {"x": 463, "y": 0}, None]


def test_layout_follows_only_a_card_that_had_a_place_before_the_pack():
    start = CANVAS.index("  function layout(why) {")
    body = CANVAS[start:CANVAS.index("\n  }\n", start)]
    assert "const anchorAt = placedAt(anchorEl);" in body


def test_layout_keeps_the_frame_in_view_across_the_repack():
    start = CANVAS.index("  function layout(why) {")
    body = CANVAS[start:CANVAS.index("\n  }\n", start)]
    assert "frameInView()" in body and "followShift(" in body
    assert body.index("frameInView()") < body.index("packFrames(") < body.index("followShift(")
