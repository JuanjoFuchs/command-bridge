"""Every `say` reports the frames on the caller's lane that will not land (JJ, 2026-10-06).

    "I thought we already included some tooling within the canvas commands … that logic helped check
    the font size and the readability … How will the agents get that feedback now?"

Spec 022 moved drawing to files; the page kept measuring each frame's smallest text, but only the
retired `set` read it back, so an agent never learned its board rendered at 8 px.
"""
import types

from command_bridge import cli


def _status(frames, clients=1):
    return {"clients": clients, "lanes": {"magnus": frames, "atlas": [
        {"id": "other", "readable": False, "min_font_px": 3.0}]}}


def test_a_too_small_frame_on_my_lane_is_reported():
    issues = cli._canvas_issues(_status([
        {"id": "team-week", "file": "team-week.html", "readable": False, "min_font_px": 8.7},
        {"id": "todo", "readable": True, "min_font_px": 18.9}]), "magnus")
    assert issues == [{"id": "team-week", "file": "team-week.html",
                       "too_small": {"min_font_px": 8.7, "needs_px": cli.config.CANVAS_READABLE_PX}}]


def test_another_lanes_frames_are_not_mine():
    assert cli._canvas_issues(_status([]), "magnus") == []


def test_no_page_means_nothing_was_measured():
    assert cli._canvas_issues(_status([{"id": "x", "readable": False, "min_font_px": 2}], clients=0),
                              "magnus") == []


def test_a_render_error_is_reported_even_with_no_page_open():
    """atlas, 2026-10-06: a parse error stays true whether or not his page is open."""
    issues = cli._canvas_issues(_status([{"id": "map", "render_error": "Parse error on line 2"}],
                                        clients=0), "magnus")
    assert issues == [{"id": "map", "render_error": "Parse error on line 2"}]


def test_a_render_failure_is_reported_too():
    issues = cli._canvas_issues(_status([{"id": "d", "render_error": "mermaid: parse error"}]), "magnus")
    assert issues[0]["render_error"] == "mermaid: parse error"


def test_say_reports_the_frame_as_id_and_problem(monkeypatch):
    """Spec 061 FR5: `{id, problem}`, no advice prose, and `next` stays the bare command."""
    monkeypatch.setattr(cli, "_request", lambda s, path, p=None: _status(
        [{"id": "team-week", "file": "team-week.html", "readable": False, "min_font_px": 8.7}]))
    out = cli._attach_canvas_check(types.SimpleNamespace(session="dev", lane="magnus"),
                                   {"queued": True, "next": "command-bridge watch --since 5"})
    assert out["canvas_check"] == [{"id": "team-week", "problem": "too_small: 8.7px, needs "
                                    f"{cli.config.CANVAS_READABLE_PX:g}px"}]
    assert out["next"] == "command-bridge watch --since 5"


def test_a_wall_of_text_is_named_with_its_word_count_not_the_advice(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda s, path, p=None: _status(
        [{"id": "notes", "file": "notes.md", "wall_of_text": "this frame is 242 words of mostly "
          "prose — the canvas is for SHOWING, not text. If the idea is spatial …"}]))
    out = cli._attach_canvas_check(types.SimpleNamespace(session="dev", lane="magnus"), {})
    assert out["canvas_check"] == [{"id": "notes", "problem": "wall_of_text: 242 words"}]


def test_the_same_frame_is_reported_once_per_change_to_its_file(monkeypatch, tmp_path):
    """AC5. Two `say`s in a row with no frame edited between them: the second carries no
    `canvas_check`. The audit found one frame flagged 259 times in one session. Editing the file
    is news again; so is a fixed frame breaking again."""
    from command_bridge.canvas import server as canvas_server
    lane_dir = tmp_path / "dev.canvas" / "magnus"
    lane_dir.mkdir(parents=True)
    page = lane_dir / "team-week.html"
    page.write_text("<p>x</p>", encoding="utf-8")
    monkeypatch.setattr(canvas_server, "canvas_root", lambda session: tmp_path / f"{session}.canvas")
    frames = [{"id": "team-week", "file": "team-week.html", "readable": False, "min_font_px": 8.7}]
    monkeypatch.setattr(cli, "_request", lambda s, path, p=None: _status(frames))
    args = types.SimpleNamespace(session="dev", lane="magnus")

    first = cli._attach_canvas_check(args, {})
    second = cli._attach_canvas_check(args, {})
    assert "canvas_check" in first and "canvas_check" not in second

    page.write_text("<p>x, edited and still too small</p>", encoding="utf-8")
    assert "canvas_check" in cli._attach_canvas_check(args, {}), "an edit is news again"

    frames[0] = {"id": "team-week", "file": "team-week.html", "readable": True, "min_font_px": 20}
    assert "canvas_check" not in cli._attach_canvas_check(args, {}), "fixed"
    frames[0] = {"id": "team-week", "file": "team-week.html", "readable": False, "min_font_px": 8.7}
    assert "canvas_check" in cli._attach_canvas_check(args, {}), "broken again is news again"


def test_a_clean_canvas_adds_nothing(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda s, path, p=None: _status(
        [{"id": "todo", "readable": True, "min_font_px": 18.9}]))
    out = cli._attach_canvas_check(types.SimpleNamespace(session="dev", lane="magnus"), {"queued": True})
    assert "canvas_check" not in out
