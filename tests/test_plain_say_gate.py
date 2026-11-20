"""A plain `say` is gated only on a frame he actually has on screen.

magnus, 2026-11-07: a plain say at 09:41:53 ("Overnight: the canvas stays open while you talk…") was refused
`frame_not_landing` on `roster`, "3.4 px on his screen", 322 s after his `say --show roster` at 09:36:31. The
gate's window is 180 s. The server's timing log has the rest: that clip was queued with no page connected
(`undelivered_queued ... why: no_client`, 09:36:40), and flushed at 09:39:09.236 when his page connected, and
`_send_clip` marks the clip's frame shown on the way out. So the gate measured 164 s, from the flush, and
refused a say that was not about the roster over a frame nothing said he was still looking at.

The canvas now stays open until he closes it, and every say carries `canvas_view`, what his page reports it
shows. So when a page can say, the gate asks it: the shown frame refuses a plain say only while it is the one
in focus on his canvas. With no page able to say (none open, a hidden tab), the gate is what it was.

The seam is `cmd_say`; only the HTTP hop to the server is stood in for. The replay reads the shown record
through the real canvas status handler, after the real flush path marked it.
"""
from __future__ import annotations

import time
import types
from typing import Any

from command_bridge import cli, config, server
from command_bridge.canvas import server as canvas
from tests.test_frame_expiry import (  # noqa: F401  (pytest finds the fixture by name)
    LANE,
    board,
    status,
)

SMALL = {"id": "roster", "kind": "markdown", "file": "roster.md", "readable": False, "min_font_px": 3.4}
BROKEN = {"id": "roster", "kind": "mermaid", "file": "roster.mmd", "render": "error",
          "render_error": "Parse error on line 1"}


def _status(frame: dict, age_s: float, clients: int = 1) -> dict:
    return {"clients": clients, "shown": {"magnus": {"id": frame["id"], "age_s": age_s}},
            "lanes": {"magnus": [frame]}}


def say(monkeypatch, canvas_status, views, lane: str = "magnus", show: str | None = None) -> tuple[dict, list]:
    """`cmd_say` with the server's answers stood in for. `views`: what /page/view answers, in turn (the last
    one repeats). `canvas_status`: a dict, or a callable for the real handler."""
    calls: list[tuple[str, Any]] = []
    seen = list(views)

    def fake(session, path, payload=None):
        calls.append((path, payload))
        if path.startswith("/canvas/status"):
            return canvas_status() if callable(canvas_status) else canvas_status
        if path == "/page/view":
            return {"view": seen.pop(0) if len(seen) > 1 else seen[0]}
        if path == "/say":
            return {"queued": True, "async": True, "delivered": True}
        return {}

    monkeypatch.setattr(cli, "_request", fake)
    out = cli.cmd_say(types.SimpleNamespace(session="dev", lane=lane, text="overnight, six items", voice=None,
                                            now=True, intent=False, notify=False, timings=False, verify=False,
                                            show=show))
    return out, calls


def spoke(calls) -> bool:
    return any(p == "/say" for p, _ in calls)


ON_ROSTER = {"open": True, "lane": "magnus", "frame": "roster"}


# ---- 1. the 09:41 sequence, replayed ---------------------------------------------------------------

def test_the_0941_sequence_speaks(board, monkeypatch):  # noqa: F811
    """`say --show roster` at 09:36:31 with no page, the clip flushed at 09:39:09 when his page connected,
    a plain say at 09:41:53. Whether `roster` was in focus at 09:41:53 was never recorded; the say that
    came 12 s later moved him to `overnight-1107`. Here his page reports no one frame in focus."""
    board.put("roster.md", lane=LANE)
    board.restart()
    st = canvas.state()
    st.geometry.setdefault(LANE, {})["roster"] = {"min_font_px": 3.4, "fit_scale": 0.2}
    now = time.time()
    canvas._mark_shown(LANE, "roster", st)                       # the say --show, 09:36:31 (no page)
    st.shown[LANE]["t"] = now - 322.2
    voice: Any = types.SimpleNamespace(session=st.name)          # all the flush reads of the voice state
    server._keep_clip_frame_fresh(voice, LANE, "roster")         # the flush, 09:39:09
    st.shown[LANE]["t"] = now - 164.2                            # 09:39:09.236, seen from 09:41:53.4
    shown = status(LANE)["shown"][LANE]
    assert shown["id"] == "roster" and shown["age_s"] < config.CANVAS_SAY_GATE_S, \
        "the flush is what put roster inside the window: the replay must reproduce that"
    out, calls = say(monkeypatch, lambda: status(LANE), [{"open": True, "lane": LANE, "frame": None}], lane=LANE)
    assert spoke(calls), out
    assert out.get("code") != config.FRAME_REFUSAL_CODE


# ---- 2. what his page shows decides ----------------------------------------------------------------

def test_a_too_small_frame_he_is_looking_at_and_was_just_shown_refuses(monkeypatch):
    out, calls = say(monkeypatch, _status(SMALL, age_s=20), [ON_ROSTER])
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "too_small", out
    assert not spoke(calls)


def test_canvas_closed_speaks(monkeypatch):
    out, calls = say(monkeypatch, _status(SMALL, age_s=20), [{"open": False, "lane": "magnus", "frame": None}])
    assert spoke(calls), out


def test_a_render_error_he_cannot_see_does_not_refuse_with_the_canvas_closed(monkeypatch):
    out, calls = say(monkeypatch, _status(BROKEN, age_s=20), [{"open": False, "lane": "magnus", "frame": None}])
    assert spoke(calls), out


def test_he_panned_to_another_frame_speaks(monkeypatch):
    out, calls = say(monkeypatch, _status(SMALL, age_s=20), [{"open": True, "lane": "magnus", "frame": "plan"}])
    assert spoke(calls), out


def test_he_is_on_another_lane_speaks(monkeypatch):
    out, calls = say(monkeypatch, _status(SMALL, age_s=20), [{"open": True, "lane": "lyra", "frame": "roster"}])
    assert spoke(calls), out


def test_right_after_a_show_the_gate_waits_for_his_page_to_land_on_it(monkeypatch):
    """`say --show roster` was just accepted and the camera is on its way: his page still reports the frame
    it is leaving. The next report lands on roster, and that is what the gate judges."""
    leaving = {"open": True, "lane": "magnus", "frame": "plan"}
    out, calls = say(monkeypatch, _status(SMALL, age_s=0.3), [leaving, leaving, ON_ROSTER])
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "too_small", out
    assert not spoke(calls)


def test_the_window_still_bounds_a_frame_he_is_looking_at(monkeypatch):
    out, calls = say(monkeypatch, _status(SMALL, age_s=config.CANVAS_SAY_GATE_S + 1), [ON_ROSTER])
    assert spoke(calls), out


# ---- 3. no page can say: as before -------------------------------------------------------------------

def test_no_page_connected_a_size_never_gates(monkeypatch):
    out, calls = say(monkeypatch, _status(SMALL, age_s=20, clients=0), [None])
    assert spoke(calls), out


def test_no_page_connected_a_stored_render_error_still_refuses(monkeypatch):
    out, calls = say(monkeypatch, _status(BROKEN, age_s=20, clients=0), [None])
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "render_error", out
    assert not spoke(calls)


def test_a_page_that_cannot_say_what_it_shows_keeps_the_age_rule(monkeypatch):
    """A page is connected but reports nothing (a hidden tab, a page that predates `/page/view`)."""
    out, calls = say(monkeypatch, _status(SMALL, age_s=20), [None])
    assert out["code"] == config.FRAME_REFUSAL_CODE, out
    assert not spoke(calls)
