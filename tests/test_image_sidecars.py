"""An image a document frame draws inside itself is that frame's media, not a frame of its own.

magnus 2026-11-18 13:32 (vela 13:32): `canvas copy` of an .md frame brought its pictures along (its `media`), and each
then showed as a frame of its own on the target lane (room-1..3, mockup-1..8 on his lane). The same
happened on the source lane: every top-level image in a lane folder was a frame. vela 13:40 chose the reference
rule: an image a document frame in the SAME lane embeds (`![](x)`, `src=`, `poster=`) is not sent to the page; a
LINK to an image still leaves it a frame (a link flies the camera to it); and an agent who shows the image itself
(`point`, `say --show`) gets it as its own frame, kept while that show is fresh.

The real lane folder, the real watcher driven by hand and the events his page would get (test_frame_expiry's Board).
No server, no browser.
"""
from __future__ import annotations

import time
import types

import pytest

from command_bridge import cli
from command_bridge.canvas import server as canvas
from tests.test_frame_expiry import LANE, Board, open_board

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture()
def board(tmp_path, monkeypatch):
    """test_frame_expiry's board, built here rather than imported (an imported fixture is shadowed by its use)."""
    with open_board(tmp_path, monkeypatch) as b:
        yield b


def _img(b: Board, name: str, lane: str = LANE) -> None:
    p = b.path(name, lane)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(PNG)


def _frames_sent(b: Board) -> list[str]:
    return [d.get("id") for e, d in b.events() if e == "frame"]


def test_an_image_the_md_embeds_is_not_a_frame(board):
    _img(board, "room.png")
    _img(board, "other.png")
    board.put("notes.md", text="# Room\n\n![the room](room.png)\n")
    board.scan()
    assert sorted(board.sent()) == ["notes", "other"]


def test_an_html_frame_embeds_by_src_and_poster(board):
    _img(board, "pic.png")
    _img(board, "still.png")
    board.put("page.html", text='<img src="pic.png"><video poster="./still.png"></video>')
    board.scan()
    assert board.sent() == ["page"]


def test_a_link_to_an_image_leaves_it_a_frame(board):
    _img(board, "map.png")
    board.put("summary.md", text="[See the map](map.png) and [it too](map)\n")
    board.scan()
    assert sorted(board.sent()) == ["map", "summary"]


def test_an_image_arriving_after_its_document_is_never_sent(board):
    board.put("notes.md", text="![](late.png)\n")
    board.scan()
    board.events()
    _img(board, "late.png")
    board.scan()
    assert "late" not in _frames_sent(board)
    assert board.sent() == ["notes"]


def test_a_document_that_starts_embedding_an_image_takes_it_off_the_page(board):
    _img(board, "room.png")
    board.put("notes.md", text="# Notes\n")
    board.scan()
    assert sorted(board.sent()) == ["notes", "room"]
    board.events()
    board.put("notes.md", text="# Notes\n\n![](room.png)\n")
    board.scan()
    removed = [d.get("id") for e, d in board.events() if e == "remove"]
    assert removed == ["room"] and board.sent() == ["notes"]


def test_dropping_the_embed_or_the_document_brings_the_image_back(board):
    _img(board, "room.png")
    board.put("notes.md", text="![](room.png)\n")
    board.scan()
    board.events()
    board.put("notes.md", text="no picture now\n")
    board.scan()
    assert "room" in _frames_sent(board) and sorted(board.sent()) == ["notes", "room"]
    board.put("notes.md", text="![](room.png)\n")
    board.scan()
    assert board.sent() == ["notes"]
    board.events()
    board.path("notes.md").unlink()
    board.scan()
    assert "room" in _frames_sent(board) and board.sent() == ["room"]


def test_an_agent_showing_the_image_itself_gets_it_as_a_frame_and_a_restart_keeps_it(board):
    """vela 13:40's guard: `point` / `say --show` at the image's id opens it alone; an agent may mean exactly that."""
    _img(board, "room.png")
    board.put("notes.md", text="![](room.png)\n")
    board.scan()
    board.events()
    assert canvas.keep_fresh(LANE, "room", canvas.state())
    assert "room" in _frames_sent(board) and sorted(board.sent()) == ["notes", "room"]
    board.persist()
    board.restart()
    assert sorted(board.sent()) == ["notes", "room"], "the show is recorded, so a restart keeps it"


def test_a_show_that_has_gone_stale_lets_the_image_go_back_inside_its_document(board, monkeypatch):
    _img(board, "room.png")
    board.put("notes.md", text="![](room.png)\n")
    board.scan()
    canvas.keep_fresh(LANE, "room", canvas.state())
    canvas.state().lanes[LANE]["room"]["shown_at"] = time.time() - 2 * 86400
    assert board.sent() == ["notes"]


def test_a_document_past_its_age_no_longer_holds_its_images(board):
    """mizar on 1ba5b8e (vela 13:46): a hidden (expired) document still swallowed its fresh images, and the sweep
    that hid it never sent them back. Like the archive, only a document still on the page holds its media."""
    _img(board, "fresh.png")
    board.put("old.md", text="![](fresh.png)\n", age_s=86400 + 60)    # already past the line when it arrives
    board.scan()
    assert board.sent() == ["fresh"]
    board.put("doc.md", text="![](fresh.png)\n")
    board.scan()
    assert board.sent() == ["doc"]
    board.events()
    doc = canvas.state().lanes[LANE]["doc"]
    for k in ("mtime", "updated", "created"):                       # the document is a day old, the image fresh
        doc[k] = time.time() - 86400 - 60
    hidden = canvas.sweep_expired(canvas.state()).get(LANE, [])
    assert "doc" in hidden, hidden
    assert "fresh" in _frames_sent(board), "the sweep that hid its document sends the image back"


def test_canvas_copy_of_an_md_brings_its_pictures_as_media_not_frames(board, monkeypatch):
    """magnus's case end to end: copy a worker's .md with two embedded pictures to his lane."""
    src = "copysrc"
    for n in ("room-1.png", "room-2.png"):
        _img(board, n, lane=src)
    board.put("rooms.md", text="![a](room-1.png)\n![b](room-2.png)\n", lane=src)
    monkeypatch.setattr(canvas, "canvas_root", lambda _s: board.root)
    monkeypatch.setattr(cli, "canvas_root", lambda _s: board.root, raising=False)
    import command_bridge.canvas.server as cs
    monkeypatch.setattr(cs, "canvas_root", lambda _s: board.root)
    out = cli._canvas_copy(types.SimpleNamespace(lane=LANE, from_lane=src, frame="rooms", as_id=None, session="main"))
    assert out["copied"] and sorted(out["media"]) == ["room-1.png", "room-2.png"], out
    board.scan()
    assert board.sent(LANE) == ["rooms"]
    assert board.sent(src) == ["rooms"]                    # and on the source lane too


def test_the_reader_counts_embeds_not_links():
    from command_bridge.canvas import folder as fs
    text = '![a](a.png) [b](b.png) <img src="c.png"> <a href="d.png">d</a> <video poster="e.png">'
    assert fs.embedded_refs(text) == {"a.png", "c.png", "e.png"}


@pytest.fixture(autouse=True)
def _other_lane_clean():
    yield
    for d in (canvas.state().lanes, canvas.state().geometry):
        d.pop("copysrc", None)
