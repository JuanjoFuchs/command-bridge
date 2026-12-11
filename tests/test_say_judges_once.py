"""The first say after a frame is shown judges it; every later plain say speaks.

A plain say was refused `frame_not_landing` over a frame already open on his canvas (2.6 canvas heights; another at
2.1 once he moved from his phone to the laptop), though the `say --show` that opened it a minute before had passed:
an answer to his question waited behind a frame he was already reading. The lead's ruling: the FIRST say after a
frame is shown judges it, whichever form opened it (`say --show`, or `point --look` then a plain say). Once a say
on the lane has spoken with that frame shown, it is judged for that showing, and a later plain say speaks for every
reason alike. A change after that (his page changing size, an edit to the file) is only a `canvas_check` warning on
the result. A NEW showing (another `--show` or `point --look` of it, or a different frame) is judged afresh.

The server keeps `judged` on the lane's shown record; a say that spoke after its gate looked at the frame marks it.
"""
from __future__ import annotations

import json
import types

from command_bridge import config
from command_bridge.canvas import server as canvas
from tests.test_frame_expiry import (  # noqa: F401  (pytest finds the fixture by name)
    LANE,
    board,
    status,
)
from tests.test_plain_say_gate import ON_ROSTER, say, spoke

OK = {"id": "roster", "kind": "html", "file": "roster.html", "readable": True, "min_font_px": 16}
TALL = {**OK, "tall_x": 2.6}
SMALL = {**OK, "readable": False, "min_font_px": 3.4}


def _status(frame: dict, age_s: float, judged: bool = False) -> dict:
    shown = {"id": frame["id"], "age_s": age_s, **({"judged": True} if judged else {})}
    return {"clients": 1, "shown": {"magnus": shown}, "lanes": {"magnus": [frame]}}


def judged_calls(calls) -> list:
    return [p for path, p in calls if path == "/canvas/judged"]


# ---- the gate ---------------------------------------------------------------------------------------------------------

def test_a_plain_say_on_a_judged_showing_speaks_whatever_the_frame_now_measures(monkeypatch):
    for frame in (TALL, SMALL, {**OK, "render": "error", "render_error": "Parse error"}):
        out, calls = say(monkeypatch, _status(frame, age_s=60, judged=True), [ON_ROSTER])
        assert spoke(calls), (frame, out)


def test_after_his_page_changed_size_a_plain_say_speaks_and_the_result_names_the_frame(monkeypatch):
    """Judged on his phone; he moved to the laptop and the frame now measures 2.1 heights there."""
    out, calls = say(monkeypatch, _status({**OK, "tall_x": 2.1}, age_s=60, judged=True), [ON_ROSTER])
    assert spoke(calls), out
    assert "too_tall" in json.dumps(out), "canvas_check on the result says so, for the agent to read"


def test_the_first_plain_say_after_point_look_judges_the_frame_and_refuses_a_tall_one(monkeypatch):
    out, calls = say(monkeypatch, _status(TALL, age_s=5), [ON_ROSTER])
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "too_tall", out
    assert not spoke(calls) and judged_calls(calls) == [], "a refused say judges nothing"


def test_a_say_that_spoke_after_its_gate_looked_at_the_frame_marks_it_judged(monkeypatch):
    out, calls = say(monkeypatch, _status(OK, age_s=5), [ON_ROSTER])
    assert spoke(calls), out
    assert judged_calls(calls) == [{"id": "roster", "lane": "magnus"}]


def test_a_say_whose_gate_did_not_look_judges_nothing(monkeypatch):
    """He is on another frame: the gate never looked at roster, so roster is not judged by this say."""
    out, calls = say(monkeypatch, _status(OK, age_s=5), [{"open": True, "lane": "magnus", "frame": "plan"}])
    assert spoke(calls) and judged_calls(calls) == [], out


def test_say_show_judges_its_frame_afresh_even_after_a_judged_showing(monkeypatch):
    from command_bridge import cli
    # the look that validates --show's frame, answered as the server does for a frame that is there
    monkeypatch.setattr(cli, "_show_frame", lambda args: {"ok": True, "id": "roster", "lane": "magnus"})
    out, calls = say(monkeypatch, _status(TALL, age_s=60, judged=True), [ON_ROSTER], show="roster")
    assert out.get("code") == config.FRAME_REFUSAL_CODE and out["reason"] == "too_tall", out
    assert not spoke(calls)


# ---- the server's record --------------------------------------------------------------------------------------------

def test_judged_holds_for_the_showing_and_a_new_showing_clears_it(board):  # noqa: F811
    board.put("roster.md", lane=LANE)
    board.put("plan.md", lane=LANE)
    board.restart()
    st = canvas.state()
    canvas._mark_shown(LANE, "roster", st, new_showing=True)
    assert "judged" not in status(LANE)["shown"][LANE]
    canvas.apply("/judged", {"id": "roster", "lane": LANE})
    assert status(LANE)["shown"][LANE]["judged"] is True
    # the same frame marked again without a camera move (a held clip about it playing) keeps it
    voice = types.SimpleNamespace(session=st.name)
    from command_bridge import server
    server._keep_clip_frame_fresh(voice, LANE, "roster")
    assert status(LANE)["shown"][LANE].get("judged") is True
    # a camera move to it again is a new showing
    canvas._mark_shown(LANE, "roster", st, new_showing=True)
    assert "judged" not in status(LANE)["shown"][LANE]
    canvas.apply("/judged", {"id": "roster", "lane": LANE})
    # another frame shown clears it, however it was marked
    canvas._mark_shown(LANE, "plan", st)
    assert "judged" not in status(LANE)["shown"][LANE]
    # a judged mark for a frame no longer shown changes nothing
    canvas.apply("/judged", {"id": "roster", "lane": LANE})
    assert "judged" not in status(LANE)["shown"][LANE]
