"""`say` refuses while the frame it is about will not land (JJ, 2026-10-15).

    "I think we should fix the tooling so that your say is refused if your frame doesn't render."
    "And I think part of that check should be the font size. Make sure that it's readable at the
    zoom level."

An agent wrote `scion.mmd`, pointed at it with `point --look`, and talked through it for a minute;
the frame never rendered, so he heard the whole explanation over an empty canvas. The gate covers
only the frame being SHOWN (pointed or looked at; an edit shows nothing since 2026-10-22) — the old too-small
frames elsewhere on the canvas must never block speech.
"""
import asyncio
import json
import queue
import types

import pytest

from command_bridge import cli, config
from command_bridge.canvas import server as canvas

LANE = "_gate"


@pytest.fixture()
def lane(monkeypatch):
    monkeypatch.setattr(canvas, "_live", LANE)
    yield LANE
    for d in (canvas._lanes, canvas._geometry, canvas._shown, canvas._point, canvas._viewport):
        d.pop(LANE, None)


# ---- the server records what is shown and how it rendered ------------------------------------------

def _status(lane_name: str, clients: int = 1) -> dict:
    from aiohttp.test_utils import make_mocked_request

    from command_bridge.canvas import aio
    subs = [queue.Queue() for _ in range(clients)]
    canvas._subscribers.extend(subs)
    try:
        resp = asyncio.run(aio.handle_canvas_status(
            make_mocked_request("GET", "/canvas/status?lane=%s" % lane_name)))
    finally:
        for s in subs:
            canvas._subscribers.remove(s)
    assert isinstance(resp.body, bytes)
    return json.loads(resp.body.decode())


def test_a_write_shows_nothing_and_a_point_marks_the_frame_shown(lane):
    canvas.apply("/frame", {"id": "a", "kind": "mermaid", "content": "graph TD;A-->B", "lane": lane})
    canvas.apply("/frame", {"id": "b", "kind": "markdown", "content": "# b", "lane": lane})
    assert lane not in _status(lane)["shown"]                   # an edit puts nothing in front of him
    canvas.apply("/point", {"selector": "b", "look": True, "lane": lane})
    assert _status(lane)["shown"][lane]["id"] == "b"
    canvas.apply("/remove", {"id": "b", "lane": lane})
    assert lane not in _status(lane)["shown"]                   # a removed frame is shown no more


def test_the_render_report_rides_on_the_frame_and_a_rewrite_resets_it(lane):
    canvas.apply("/frame", {"id": "a", "kind": "mermaid", "content": "graph TD;A-->B", "lane": lane})
    frame = lambda: _status(lane)["lanes"][lane][0]               # noqa: E731
    assert frame().get("render") is None                          # nothing reported yet
    canvas.apply("/rendered", {"lane": lane, "id": "a", "error": None, "pending": True})
    assert frame()["render"] == "pending"                         # parsed, not drawn (lane hidden)
    canvas.apply("/rendered", {"lane": lane, "id": "a", "error": None})
    assert frame()["render"] == "ok"
    canvas.apply("/frame", {"id": "a", "kind": "mermaid", "content": "graph TD;A-->C", "lane": lane})
    assert frame().get("render") is None                          # new content, new verdict needed


# ---- the gate itself (pure) -------------------------------------------------------------------------

def _st(frame: dict, age_s: float = 1.0, clients: int = 1, shown_id: str = "scion") -> dict:
    return {"clients": clients, "shown": {"magnus": {"id": shown_id, "age_s": age_s}},
            "lanes": {"magnus": [frame, {"id": "old", "kind": "svg", "readable": False,
                                         "min_font_px": 3.0}]}}


def refused(status: dict) -> dict:
    out = cli._frame_gate(status, "magnus")
    assert out is not None and not out.get("wait")
    return out


def test_a_render_error_on_the_shown_frame_refuses():
    out = refused(_st({"id": "scion", "kind": "mermaid", "file": "scion.mmd",
                               "render": "error", "render_error": "Parse error on line 1"}))
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "render_error"
    assert "scion.mmd" in out["error"] and "Parse error on line 1" in out["error"]
    assert out["remedy"]


def test_text_too_small_at_the_look_zoom_refuses():
    out = refused(_st({"id": "scion", "kind": "mermaid", "render": "ok", "readable": False,
                       "min_font_px": 4.1}))
    assert out["reason"] == "too_small" and out["min_font_px"] == 4.1
    assert out["needs_px"] == config.CANVAS_READABLE_PX


def test_a_good_shown_frame_passes_even_with_old_small_frames_elsewhere():
    assert cli._frame_gate(_st({"id": "scion", "kind": "mermaid", "render": "ok", "readable": True,
                                "min_font_px": 16.0}), "magnus") is None


def test_an_old_show_does_not_gate():
    assert cli._frame_gate(_st({"id": "scion", "kind": "mermaid", "render_error": "boom"},
                               age_s=config.CANVAS_SAY_GATE_S + 1), "magnus") is None


def test_no_render_report_waits_then_refuses():
    fresh = _st({"id": "scion", "kind": "mermaid"}, age_s=0.2)
    assert cli._frame_gate(fresh, "magnus") == {"wait": True}
    stale = _st({"id": "scion", "kind": "mermaid"}, age_s=config.CANVAS_SAY_RENDER_WAIT_S + 1)
    assert refused(stale)["reason"] == "no_render_report"


def test_a_hidden_canvas_parse_only_verdict_does_not_block_for_long():
    pending = {"id": "scion", "kind": "mermaid", "render": "pending"}
    assert cli._frame_gate(_st(pending, age_s=0.2), "magnus") == {"wait": True}
    assert cli._frame_gate(_st(pending, age_s=config.CANVAS_SAY_RENDER_WAIT_S + 1), "magnus") is None


def test_no_page_connected_only_a_stored_render_error_gates():
    assert cli._frame_gate(_st({"id": "scion", "kind": "mermaid"}, age_s=30, clients=0),
                           "magnus") is None
    assert refused(_st({"id": "scion", "kind": "mermaid", "render_error": "x"},
                       clients=0))["reason"] == "render_error"


def test_a_server_without_shown_tracking_never_gates():
    st = _st({"id": "scion", "kind": "mermaid", "render_error": "x"})
    del st["shown"]
    assert cli._frame_gate(st, "magnus") is None


# ---- cmd_say: nothing is synthesized when refused -------------------------------------------------

def test_say_refuses_before_anything_is_spoken(monkeypatch):
    calls = []

    def fake(session, path, payload=None):
        calls.append(path)
        if path.startswith("/canvas/status"):
            return _st({"id": "scion", "kind": "mermaid", "file": "scion.mmd", "render": "error",
                        "render_error": "Parse error on line 1"})
        return {"queued": True}

    monkeypatch.setattr(cli, "_request", fake)
    out = cli.cmd_say(types.SimpleNamespace(session="dev", lane="magnus", text="here is scion",
                                            voice=None, now=False, intent=False, notify=False,
                                            timings=False, verify=False, show=None))
    assert out["code"] == config.FRAME_REFUSAL_CODE and out.get("spoke") is False
    assert "/say" not in calls
