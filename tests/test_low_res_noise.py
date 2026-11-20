"""The low-res warning speaks only about what he is looking at, and only once per edit.

magnus, 2026-11-13 15:14 (via vela): the low-res warning went live and was too noisy. One `say --show`
returned 68 canvas_check lines, 62 of them low_res, all for frames he was not looking at. The fix:

1. warn only for the frame this say shows (--show) or the frame open on his screen, never the whole lane;
2. report each frame once per edit, like canvas_check's other problems (spec 061).

A standalone image frame warns too, under the same scope (magnus 15:32:47, reversing 15:14's "never for an
image frame": "JJ's 12:03 case was exactly that, so the tool must catch it").

The fixture is that say's real canvas status, rebuilt from its output and the lane's canvas folder, with
every frame and picture name replaced by a neutral one (`board-01` is the frame the say showed).
"""
import json
import pathlib
import types

import pytest

from command_bridge import cli

REAL = json.loads((pathlib.Path(__file__).parent / "fixtures" / "canvas_status_lowres_2026-11-13.json")
                  .read_text(encoding="utf-8"))
LOW = {"src": "card.png", "natural": [800, 600], "needs": [1800, 1350]}


@pytest.fixture
def canvas_at(monkeypatch, tmp_path):
    """Point the CLI at a canvas status and a page view; return a setter for both."""
    from command_bridge.canvas import server as canvas_server
    monkeypatch.setattr(canvas_server, "canvas_root", lambda session: tmp_path / f"{session}.canvas")
    now = {"status": None, "view": None}

    def request(session, path, payload=None):
        if path.startswith("/page/view"):
            return {"view": now["view"]}
        return now["status"]

    monkeypatch.setattr(cli, "_request", request)

    def set_(status, view=None):
        now["status"], now["view"] = status, view
    return set_


def _say(show=None):
    return cli._attach_canvas_check(types.SimpleNamespace(session="dev", lane="magnus", show=show),
                                    {"queued": True})


def _problems(out):
    return {c["id"]: c["problem"] for c in out.get("canvas_check") or []}


def test_the_real_say_carries_no_low_res_line(canvas_at):
    """Today's case: 62 low_res lines on a say about board-01, which itself had none."""
    canvas_at(REAL, {"open": True, "lane": "magnus", "frame": "board-01"})
    got = _problems(_say(show="board-01"))
    low = [i for i, p in got.items() if "low_res" in p]
    assert low == [], f"{len(low)} low_res lines for frames he was not looking at: {low[:5]}"
    # the lane's other problems are canvas_check's as before (reported once, here the first time)
    assert set(got) == {"page-01", "page-03", "page-04", "page-05", "page-09", "page-10"}


def test_a_shown_image_frame_from_the_real_case_warns(canvas_at):
    """The other side of the same board: show one of its 1080x1350 photos, and that photo is named."""
    canvas_at(REAL, None)
    got = _problems(_say(show="photo-20"))
    assert [i for i, p in got.items() if "low_res" in p] == ["photo-20"]


def test_a_standalone_image_frame_warns_when_shown(canvas_at):
    """magnus 15:32:47: "Warn on a shown image frame too: JJ's 12:03 case was exactly that"."""
    photo = {"id": "photo", "kind": "image", "file": "photo.jpg", "image_px": LOW}
    canvas_at({"clients": 1, "lanes": {"magnus": [photo]}},
              {"open": True, "lane": "magnus", "frame": "photo"})
    assert _problems(_say())["photo"].startswith("low_res: card.png 800x600")


def test_an_image_frame_he_is_not_looking_at_does_not_warn(canvas_at):
    photo = {"id": "photo", "kind": "image", "file": "photo.jpg", "image_px": LOW}
    other = {"id": "todo", "kind": "md", "file": "todo.md"}
    canvas_at({"clients": 1, "lanes": {"magnus": [photo, other]}},
              {"open": True, "lane": "magnus", "frame": "todo"})
    assert "canvas_check" not in _say(show="todo")


def test_a_stretched_picture_in_the_shown_frame_still_warns(canvas_at):
    page = {"id": "cards", "kind": "html", "file": "cards.html", "image_px": LOW}
    canvas_at({"clients": 1, "lanes": {"magnus": [page]}}, None)
    assert _problems(_say(show="cards"))["cards"].startswith("low_res: card.png 800x600")


def test_the_frame_open_on_his_screen_warns_on_a_plain_say(canvas_at):
    page = {"id": "cards", "kind": "md", "file": "cards.md", "image_px": LOW}
    canvas_at({"clients": 1, "lanes": {"magnus": [page]}}, {"open": True, "lane": "magnus", "frame": "cards"})
    assert "cards" in _problems(_say())


def test_a_frame_he_is_not_looking_at_does_not_warn(canvas_at):
    page = {"id": "cards", "kind": "md", "file": "cards.md", "image_px": LOW}
    other = {"id": "todo", "kind": "md", "file": "todo.md"}
    lanes = {"magnus": [page, other]}
    canvas_at({"clients": 1, "lanes": lanes}, {"open": True, "lane": "magnus", "frame": "todo"})
    assert "canvas_check" not in _say()
    canvas_at({"clients": 1, "lanes": lanes}, {"open": False, "lane": "magnus", "frame": None})
    assert "canvas_check" not in _say(), "a closed canvas shows him nothing"
    canvas_at({"clients": 1, "lanes": lanes}, {"open": True, "lane": "atlas", "frame": "cards"})
    assert "canvas_check" not in _say(), "nor does another lane's canvas"


def test_a_low_res_frame_coming_back_into_view_unedited_is_not_news(canvas_at):
    page = {"id": "cards", "kind": "html", "file": "cards.html", "image_px": LOW}
    other = {"id": "todo", "kind": "md", "file": "todo.md"}
    lanes = {"magnus": [page, other]}
    canvas_at({"clients": 1, "lanes": lanes}, None)
    assert "cards" in _problems(_say(show="cards"))
    canvas_at({"clients": 1, "lanes": lanes}, {"open": True, "lane": "magnus", "frame": "todo"})
    assert "canvas_check" not in _say(show="todo")
    canvas_at({"clients": 1, "lanes": lanes}, None)
    assert "canvas_check" not in _say(show="cards"), "same file, same problem: said once already"


def test_closing_the_canvas_does_not_make_every_problem_news_again(canvas_at):
    """The memo read a say with no page measuring as "every measured problem fixed", so the next say with
    the canvas open reported them all again: 15:14:46 and 15:15:11 ran with his canvas closed, and the say at
    15:17:10 returned 67 lines, most for files untouched since 13:08."""
    small = {"id": "team-week", "kind": "html", "file": "team-week.html", "readable": False, "min_font_px": 8.7}
    canvas_at({"clients": 1, "lanes": {"magnus": [small]}}, None)
    assert "team-week" in _problems(_say())
    canvas_at({"clients": 0, "lanes": {"magnus": [dict(small, readable=None, min_font_px=None)]}}, None)
    assert "canvas_check" not in _say()
    canvas_at({"clients": 1, "lanes": {"magnus": [small]}}, None)
    assert "canvas_check" not in _say(), "nothing was edited while the canvas was closed"
