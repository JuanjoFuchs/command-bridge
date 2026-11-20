"""`point <id> --look` right after the frame's file is written lands the camera on THAT frame.

JJ, 2026-10-23 10:46: "I am not seeing that frame. For whatever reason you have focused the driving frame
from two hours ago." · "You need to fix that by the way."

The live case: magnus ran `canvas copy evasion-hit --from kepler --lane magnus`, then at once
`point --lane magnus --look evasion-hit`, then `say`. The point answered ok, but the watcher (a poll plus a
settle debounce) had not ingested the copied file yet, so the server published a look at an id his page had
no element for, the page silently did nothing, and he was left on an old frame. Pointing again ~5 s later
worked. Since 2026-10-22 an edit never moves the camera, so that point was the ONLY camera move he got.

The seam is the real canvas page in a real browser on an isolated port, fed by the real watcher from a
temp lane folder (the page fixture is shared with test_edits_never_move_the_camera). A frame file is
written and pointed at BEFORE the watcher has scanned it — the race — and the watcher catches up after.
What is asserted is what he sees: where the new frame's card sits in the viewport, measured from its
on-screen box. The contract half (a point at a frame that does not exist is an error, not ok) is checked
through `apply` with no browser.

Needs Chromium (Playwright); the browser tests skip without it.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from tests.test_edits_never_move_the_camera import (  # noqa: F401  (page_url: a fixture, imported so it applies here)
    LANE,
    box,
    forget_lanes,
    open_board,
    page_url,
)


@pytest.fixture
def board(request, tmp_path, monkeypatch):
    """test_edits_never_move_the_camera's board, built here rather than imported (an imported fixture is shadowed by
    its use). The served page comes by name, so this module's `page_url` stays the one shared server."""
    with open_board(request.getfixturevalue("page_url"), tmp_path, monkeypatch) as b:
        yield b

# How the new card sits in the viewport: centre offset from the viewport centre, and whether it is whole.
WHERE = """(id) => {
  const c = document.querySelector(`[data-frame="${id}"]`);
  if (!c) return null;
  const v = document.getElementById('view').getBoundingClientRect();
  const b = c.getBoundingClientRect();
  return { dx: Math.abs((b.left + b.width / 2) - (v.left + v.width / 2)),
           dy: Math.abs((b.top + b.height / 2) - (v.top + v.height / 2)),
           whole: b.left >= v.left - 1 && b.right <= v.right + 1
                  && b.top >= v.top - 1 && b.bottom <= v.bottom + 1,
           fill: Math.max(b.width / v.width, b.height / v.height) };
}"""


def drop_file(board, fid: str, html: str) -> Path:
    """Write a frame file the way `canvas copy` does, and DON'T let the watcher see it yet."""
    p = board.root / LANE / f"{fid}.html"
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(p)
    return p


def watcher_catches_up(board) -> None:
    """The watcher's next poll and its settle, a beat after the point already went out."""
    board.watcher.scan(board.t)
    board.t += 0.2
    board.watcher.scan(board.t)
    board.t += 1.0


def assert_framed(board, fid: str) -> None:
    where = board.page.evaluate(WHERE, fid)
    assert where is not None, f"no card for {fid!r} on his page"
    port = board.page.locator("#view").bounding_box()
    # Framed = the whole card on screen, centred, and big enough that it is what he is looking at.
    assert where["whole"], where
    assert where["dx"] < port["width"] * 0.1 and where["dy"] < port["height"] * 0.1, where
    assert where["fill"] > 0.5, where


def test_point_look_at_a_frame_the_watcher_has_not_ingested_yet_lands_on_it(board):
    drop_file(board, "evasion-hit", box(500, 360, "#fc9"))
    code, body = canvas.apply("/point", {"selector": "evasion-hit", "look": True, "lane": LANE})
    assert code == 200, body
    board.page.wait_for_timeout(300)
    watcher_catches_up(board)
    board.page.wait_for_timeout(1600)   # past every settle timer and a 600ms flight
    assert_framed(board, "evasion-hit")


def test_a_look_held_while_the_canvas_was_hidden_is_not_replayed_over_a_newer_one(board):
    """His canvas closed: an earlier look is parked until it opens. A newer `point --look` at a frame
    that has not been ingested yet must win when it opens — not the old one (the 'driving' frame)."""
    page = board.page
    page.evaluate("() => { document.getElementById('view').style.display = 'none'; }")
    page.wait_for_timeout(200)
    board.look("b")                     # parked: the canvas cannot be framed while hidden
    drop_file(board, "fresh", box(450, 320, "#9cf"))
    code, body = canvas.apply("/point", {"selector": "fresh", "look": True, "lane": LANE})
    assert code == 200, body
    page.wait_for_timeout(300)
    watcher_catches_up(board)
    page.wait_for_timeout(800)
    page.evaluate("() => { document.getElementById('view').style.display = ''; }")
    page.wait_for_timeout(1600)
    assert_framed(board, "fresh")


# ---- the contract: a point at nothing is an error, not ok (no browser) -------------------------------

@pytest.fixture
def lane_folder(tmp_path, monkeypatch):
    root = tmp_path / "contract.canvas"
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(root))
    forget_lanes()
    canvas.set_live(LANE)
    folder = root / LANE
    folder.mkdir(parents=True)
    yield folder
    canvas.set_live("main")
    forget_lanes()


def test_point_at_a_frame_file_not_yet_ingested_registers_it_before_answering(lane_folder):
    (lane_folder / "copied.html").write_text(box(300, 200), encoding="utf-8")
    code, body = canvas.apply("/point", {"selector": "copied", "look": True, "lane": LANE})
    assert code == 200, body
    assert "copied" in canvas.state().lanes.get(LANE, {})
    assert (canvas.shown_frame(LANE) or {}).get("id") == "copied"   # `say`'s frame gate sees it


def test_point_look_at_a_frame_that_does_not_exist_is_an_error(lane_folder):
    (lane_folder / "real.html").write_text(box(300, 200), encoding="utf-8")
    canvas.apply("/point", {"selector": "real", "lane": LANE})   # registered
    code, body = canvas.apply("/point", {"selector": "evasion-hti", "look": True, "lane": LANE})
    assert code == 404, body
    assert body["code"] == "no_such_frame"
    assert "real" in body["frames"]
    assert "remedy" in body


def test_point_into_a_frame_that_does_not_exist_is_an_error(lane_folder):
    code, body = canvas.apply("/point", {"selector": "ghost:node-a", "lane": LANE})
    assert code == 404, body
    assert body["code"] == "no_such_frame"


def test_point_at_a_name_inside_a_frame_is_still_ok(lane_folder):
    """A bare selector that is not a frame id may be a node, an alias or a label inside one; the server
    cannot resolve those (only the page can), so it must not refuse them."""
    (lane_folder / "flow.mmd").write_text("flowchart LR\n  gate --> kept\n", encoding="utf-8")
    canvas.apply("/point", {"selector": "flow", "lane": LANE})
    code, body = canvas.apply("/point", {"selector": "kept", "look": True, "lane": LANE})
    assert code == 200, body
    code, body = canvas.apply("/point", {"selector": "flow:gate", "lane": LANE})
    assert code == 200, body
    code, body = canvas.apply("/point", {"selector": "#flow .node", "lane": LANE})
    assert code == 200, body
