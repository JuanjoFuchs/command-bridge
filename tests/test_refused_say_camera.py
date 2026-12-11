"""A `say --show` that isn't spoken leaves his board as he left it.

The verifier, on main: on the live lane the CLI's look went ahead of `/say`, so a say that was then refused
still opened a closed canvas and took the camera off the frame he was on (100% in view to 0%), with nothing
said, including while he was speaking mid-sentence. The rule: only an agent's own moves
pull the camera off a pending ruling, and a refused clip is not a move.

The seam is `cmd_say`, with its look and its `/say` reaching the real handlers (`cli_say` cuts only the HTTP
hop), and what his page is sent is read off the canvas's real event stream. A real page is
`scripts/saymargin.py`, which measures the same thing on a real server. No server is started here.
"""
from __future__ import annotations

import asyncio
import json
import time
import types
from typing import Any

import pytest

from command_bridge import cli, config, server
from command_bridge.canvas import server as canvas
from tests.test_frame_expiry import (  # noqa: F401  (pytest finds the fixtures by name)
    BG,
    LANE,
    _Req,
    board,
    status,
    unread_turn,
    voice,
)

TEXT = "on screen, the plan"


def cli_say(state, monkeypatch, lane: str | None, show: str, text: str = TEXT, **kw: Any) -> dict:
    def route(session, path, payload=None):
        if path.startswith("/canvas/status"):
            return status(lane or LANE)
        if path.startswith("/canvas/"):
            return canvas.apply(path[len("/canvas"):], payload or {})[1]
        assert path == "/say", path
        resp: Any = asyncio.run(server.handle_say(_Req(state, payload)))     # type: ignore[arg-type]
        return json.loads(resp.text or "{}")
    monkeypatch.setattr(cli, "_request", route)
    args = types.SimpleNamespace(session=state.session, text=text, voice=None, now=False, lane=lane,
                                 timings=False, show=show, verify=False, **kw)
    return cli.cmd_say(args)


def camera_events(board) -> list[str]:          # noqa: F811
    return [e for e, _ in board.events() if e in ("look", "point", "zoom", "cue", "frame")]


def drawn(board, *names: str, lane: str = LANE) -> None:       # noqa: F811
    for name in names:
        board.put(name, lane=lane)
    board.restart()
    board.events()


def assert_board_as_he_left_it(board, lane: str, before: Any = None) -> None:     # noqa: F811
    assert camera_events(board) == [], "his page was told to move"
    assert canvas.state().shown.get(lane) == before, "a refused say put nothing in front of him"
    assert lane not in canvas.state().look_held, "nothing parked for his switch-back either"


# ---- 1. refused for an unread turn ---------------------------------------------------------------

@pytest.mark.parametrize("lane", [LANE, BG], ids=["live", "off_lane"])
def test_refused_for_an_unread_turn_nothing_moves(board, voice, monkeypatch, lane):    # noqa: F811
    state, sock = voice
    drawn(board, "plan.md", lane=lane)
    unread_turn(state, lane)
    out = cli_say(state, monkeypatch, lane, "plan")
    assert out["code"] == config.UNREAD_REFUSAL_CODE, out
    assert_board_as_he_left_it(board, lane)
    assert [p for p in sock.seq if p.get("show")] == []


@pytest.mark.parametrize("lane", [LANE, BG], ids=["live", "off_lane"])
def test_the_agent_can_say_it_again_after_reading_the_turn(board, voice, monkeypatch, lane):  # noqa: F811
    state, sock = voice
    drawn(board, "plan.md", lane=lane)
    unread_turn(state, lane)
    assert cli_say(state, monkeypatch, lane, "plan")["code"] == config.UNREAD_REFUSAL_CODE
    out = cli_say(state, monkeypatch, lane, "plan")
    assert not out.get("error"), out
    assert canvas.state().shown[lane]["id"] == "plan"
    if lane == LANE:
        assert [p["show"] for p in sock.seq if p.get("show")] == ["plan"]
    else:
        assert [c["header"]["show"] for c in state.lane_held[lane]] == ["plan"]


# ---- 2. refused while he is speaking --------------------------------------------------------------

def test_refused_while_he_speaks_nothing_moves(board, voice, monkeypatch):      # noqa: F811
    state, _ = voice
    drawn(board, "plan.md")
    monkeypatch.setattr(state, "talking", lambda amplitude=True: True)
    out = cli_say(state, monkeypatch, LANE, "plan")
    assert out["code"] == config.SPEAKING_REFUSAL_CODE, out
    assert_board_as_he_left_it(board, LANE)


def test_a_look_he_already_has_is_still_his_after_a_refusal(board, voice, monkeypatch):   # noqa: F811
    """He is on `here`, ruling on it; the agent's say about `there` is refused. The gate's memory of what
    he was shown stays on `here` too."""
    state, _ = voice
    drawn(board, "here.md", "there.md")
    canvas.apply("/point", {"selector": "here", "look": True, "lane": LANE})
    board.events()
    before = dict(canvas.state().shown[LANE])
    monkeypatch.setattr(state, "talking", lambda amplitude=True: True)
    out = cli_say(state, monkeypatch, LANE, "there")
    assert out["code"] == config.SPEAKING_REFUSAL_CODE, out
    assert_board_as_he_left_it(board, LANE, before=before)


def test_off_lane_while_he_speaks_to_another_the_clip_is_held_and_nothing_moves(board, voice, monkeypatch):  # noqa: F811
    state, _ = voice
    drawn(board, "plan.md", lane=BG)
    monkeypatch.setattr(state, "talking", lambda amplitude=True: True)
    out = cli_say(state, monkeypatch, BG, "plan")
    assert out.get("held_off_lane") is True, out
    assert "look" not in [e for e, _ in board.events()]


# ---- 3. every other refusal `say` has ---------------------------------------------------------------

def bad_mermaid(board, lane: str = LANE) -> None:      # noqa: F811
    drawn(board, "bad.mmd", lane=lane)
    canvas.apply("/rendered", {"id": "bad", "error": "Parse error on line 1", "lane": lane})
    board.events()


@pytest.mark.parametrize("lane", [LANE, BG], ids=["live", "off_lane"])
def test_frame_not_landing_render_error_nothing_moves_and_it_names_that_frame(board, voice, monkeypatch, lane):  # noqa: F811
    state, _ = voice
    bad_mermaid(board, lane)
    out = cli_say(state, monkeypatch, lane, "bad")
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["frame"] == "bad", out
    assert out["reason"] == "render_error"
    assert_board_as_he_left_it(board, lane)


def page_reports(frames: dict) -> None:
    """What a page's /placed leaves on the server: its reading, and when it arrived. A reading counts for a frame only
    if it arrived after the frame's last write (canvas.current_reading)."""
    canvas.state().geometry[LANE] = frames
    canvas.state().geometry_at[LANE] = time.time()


def test_frame_not_landing_too_small_is_judged_without_showing_it(board, voice, monkeypatch):     # noqa: F811
    """The page measures every frame on the lane it has on screen, so a frame the camera has not gone to
    still has its reading."""
    state, _ = voice
    drawn(board, "tiny.md")
    page_reports({"tiny": {"min_font_px": 4.1, "fit_scale": 0.3}})
    out = cli_say(state, monkeypatch, LANE, "tiny")
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "too_small", out
    assert_board_as_he_left_it(board, LANE)


def test_after_a_repair_the_retry_goes_out_and_shows_it(board, voice, monkeypatch):     # noqa: F811
    state, sock = voice
    bad_mermaid(board)
    assert cli_say(state, monkeypatch, LANE, "bad")["code"] == config.FRAME_REFUSAL_CODE
    canvas.apply("/rendered", {"id": "bad", "error": None, "lane": LANE})
    out = cli_say(state, monkeypatch, LANE, "bad")
    assert not out.get("error"), out
    assert canvas.state().shown[LANE]["id"] == "bad"
    assert [p["show"] for p in sock.seq if p.get("show")] == ["bad"]
    assert "look" in [e for e, _ in board.events()]


def test_it_is_judged_on_the_frame_it_names_not_the_one_shown_last(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    bad_mermaid(board)
    board.put("good.md")
    board.scan()
    canvas.apply("/point", {"selector": "bad", "look": True, "lane": LANE})
    board.events()
    out = cli_say(state, monkeypatch, LANE, "good")
    assert not out.get("error"), out


def test_a_refused_frame_does_not_gate_the_next_plain_say(board, voice, monkeypatch):     # noqa: F811
    """It never reached his screen, so a say that doesn't name it isn't about it."""
    state, _ = voice
    bad_mermaid(board)
    assert cli_say(state, monkeypatch, LANE, "bad")["code"] == config.FRAME_REFUSAL_CODE
    args = types.SimpleNamespace(session=state.session, text="something else", voice=None, now=False,
                                 lane=LANE, timings=False, show=None, verify=False)
    out = cli.cmd_say(args)
    assert not out.get("error"), out


def test_nothing_is_waited_for_on_a_frame_no_page_can_measure(board, voice, monkeypatch):     # noqa: F811
    """A closed canvas measures nothing. The show used to open it and get a reading; with no show, waiting
    for one would cost every first show of a frame the whole render wait, for a reading that isn't coming."""
    state, _ = voice
    # This measures the RENDER wait. The say's other wait, for the pages' answers to its look (`landed`), is its own
    # (tests/test_show_landed.py): this file's stand-in socket is no page and never answers a look, so it is set aside.
    monkeypatch.setattr(config, "LOOK_ANSWER_GRACE_S", 0.0)
    board.put("plan.md", age_s=600)
    board.restart()
    board.events()
    canvas.state().lanes[LANE]["plan"]["updated"] = time.time() - 600
    t0 = time.monotonic()
    out = cli_say(state, monkeypatch, LANE, "plan")
    assert not out.get("error"), out
    assert time.monotonic() - t0 < config.CANVAS_SAY_RENDER_WAIT_S / 2


def test_a_frame_written_a_moment_ago_still_gets_the_page_a_moment(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    bad = "graph LR; a-->b"
    board.put("just.mmd", text=bad)
    board.restart()
    board.events()
    canvas.state().lanes[LANE]["just"]["updated"] = time.time()
    verdict = [{"id": "just", "error": "Parse error on line 1", "lane": LANE}]
    real_sleep = time.sleep

    def page_reports(s):     # the page's verdict lands while the gate is polling
        if verdict:
            canvas.apply("/rendered", verdict.pop())
        real_sleep(s)
    monkeypatch.setattr(cli.time, "sleep", page_reports)
    out = cli_say(state, monkeypatch, LANE, "just")
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "render_error", out
    assert_board_as_he_left_it(board, LANE)


def page_reports_while_polled(monkeypatch, report) -> None:
    """The page's verdict lands while the gate is polling, not before."""
    real_sleep = time.sleep
    pending = [report]

    def sleep(s):
        if pending:
            pending.pop()()
        real_sleep(s)
    monkeypatch.setattr(cli.time, "sleep", sleep)


def test_a_measurement_due_just_after_an_edit_is_waited_for_on_the_real_status(board, voice, monkeypatch):     # noqa: F811
    """Written a moment ago, on the file's own time as the status reports it: the page's reading is on its
    way, and it says too small. Nothing here sets `updated` by hand."""
    state, _ = voice
    drawn(board, "tiny.md")
    page_reports_while_polled(monkeypatch, lambda: page_reports({"tiny": {"min_font_px": 4.1, "fit_scale": 0.3}}))
    out = cli_say(state, monkeypatch, LANE, "tiny")
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "too_small", out
    assert_board_as_he_left_it(board, LANE)


def test_a_diagram_with_no_report_yet_is_waited_for_even_long_after_its_edit(board, voice, monkeypatch):     # noqa: F811
    """The page parses every diagram it holds, so no report at all means one is still coming, however old
    the file is (a page just connected, a restart)."""
    state, _ = voice
    board.put("old.mmd", age_s=600, text="graph LR; a-->b")
    board.restart()
    board.events()
    page_reports_while_polled(monkeypatch, lambda: canvas.apply(
        "/rendered", {"id": "old", "error": "Parse error on line 1", "lane": LANE}))
    out = cli_say(state, monkeypatch, LANE, "old")
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["reason"] == "render_error", out


def test_a_diagram_that_never_reports_does_not_stop_the_say(board, voice, monkeypatch):     # noqa: F811
    state, sock = voice
    board.put("old.mmd", age_s=600, text="graph LR; a-->b")
    board.restart()
    board.events()
    monkeypatch.setattr(config, "CANVAS_SAY_RENDER_WAIT_S", 0.3)
    out = cli_say(state, monkeypatch, LANE, "old")
    assert not out.get("error"), out
    assert [p["show"] for p in sock.seq if p.get("show")] == ["old"]


def test_unknown_frame_nothing_moves(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    out = cli_say(state, monkeypatch, LANE, "never")
    assert out["code"] == "no_such_frame", out
    assert_board_as_he_left_it(board, LANE)


def test_malformed_replaces_nothing_moves(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    drawn(board, "plan.md")
    out = cli_say(state, monkeypatch, LANE, "plan", replaces="all,clip-1")
    assert out["code"] == "bad_request", out
    assert_board_as_he_left_it(board, LANE)


def test_duplicate_held_nothing_moves(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    drawn(board, "plan.md")
    state.lane_held[LANE] = [{"header": {"id": "clip-held", "text": TEXT}, "pcm": b"", "at": time.time()}]
    out = cli_say(state, monkeypatch, LANE, "plan")
    assert out["code"] == "duplicate_held", out
    assert_board_as_he_left_it(board, LANE)


def test_no_lane_nothing_moves(board, voice, monkeypatch):     # noqa: F811
    """No `--lane` in a room of several: the look lands on the default canvas lane if that is the live one."""
    state, _ = voice
    monkeypatch.setattr(canvas, "_live", canvas.DEFAULT_LANE)
    canvas.apply("/frame", {"id": "plan", "kind": "markdown", "content": "# plan", "lane": canvas.DEFAULT_LANE})
    board.events()
    before = canvas.state().shown.get(canvas.DEFAULT_LANE)
    out = cli_say(state, monkeypatch, None, "plan")
    assert out["code"] == "no_lane", out
    assert camera_events(board) == []
    assert canvas.state().shown.get(canvas.DEFAULT_LANE) == before
    canvas.state().lanes[canvas.DEFAULT_LANE].pop("plan", None)


def test_liaison_worker_nothing_moves(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    drawn(board, "plan.md")
    state.liaisons = {BG: []}
    canvas.set_liaisons(state.liaisons)
    try:
        out = cli_say(state, monkeypatch, LANE, "plan")
    finally:
        canvas.set_liaisons(None)
    assert out["code"] == "liaison_mode", out
    assert_board_as_he_left_it(board, LANE)


def test_failed_brief_nothing_moves(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    drawn(board, "plan.md")
    monkeypatch.setattr(cli, "_session_state", lambda s: {
        "brief_failed": {LANE: {"t": time.time(), "to": "x", "at": "now", "text": "t", "error": "e"}}})
    out = cli_say(state, monkeypatch, LANE, "plan")
    assert out["code"] == "brief_failed", out
    assert_board_as_he_left_it(board, LANE)


# ---- 4/5. what an accepted say does, and what isn't touched ----------------------------------------

def test_an_accepted_say_looks_before_synthesis_and_carries_the_frame(board, voice, monkeypatch):     # noqa: F811
    """The look leads the synthesis, which is the margin he gets on a clip that takes time to make."""
    state, sock = voice
    drawn(board, "plan.md")
    at_synth: list[list[str]] = []

    def synth(*a, **k):
        at_synth.append([e for e, _ in list(board.q.queue)])
        return b"\x00\x00" * 400, 22050
    monkeypatch.setattr(server.tts, "synthesize", synth)
    out = cli_say(state, monkeypatch, LANE, "plan")
    assert not out.get("error"), out
    assert at_synth and "look" in at_synth[0]
    assert [p["show"] for p in sock.seq if p.get("show")] == ["plan"]
    assert canvas.state().shown[LANE]["id"] == "plan"


def test_the_look_goes_once(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    drawn(board, "plan.md")
    cli_say(state, monkeypatch, LANE, "plan")
    assert [p["id"] for e, p in board.events() if e == "look"] == ["plan"]


def test_off_lane_an_accepted_say_moves_nothing_until_he_comes_back(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    drawn(board, "plan.md", lane=BG)
    out = cli_say(state, monkeypatch, BG, "plan")
    assert out.get("held_off_lane") is True, out
    assert "look" not in [e for e, _ in board.events()]
    assert BG not in canvas.state().look_held


def test_point_look_still_moves_at_once_and_marks_shown(board):     # noqa: F811
    drawn(board, "plan.md")
    code, body = canvas.apply("/point", {"selector": "plan", "look": True, "lane": LANE})
    assert code == 200, body
    assert [(e, p["look"]) for e, p in board.events() if e == "point"] == [("point", True)]
    assert canvas.state().shown[LANE]["id"] == "plan"


def test_a_plain_look_still_moves_at_once(board):     # noqa: F811
    drawn(board, "plan.md")
    canvas.apply("/look", {"id": "plan", "lane": LANE})
    assert [e for e, _ in board.events() if e == "look"] == ["look"]


def test_a_plain_say_shows_nothing(board, voice, monkeypatch):     # noqa: F811
    state, sock = voice
    drawn(board, "plan.md")
    monkeypatch.setattr(cli, "_request", lambda s, path, payload=None: (
        status(LANE) if path.startswith("/canvas/status")
        else json.loads(asyncio.run(server.handle_say(_Req(state, payload))).text or "{}")))    # type: ignore[arg-type]
    out = cli.cmd_say(types.SimpleNamespace(session=state.session, text="just talking", voice=None, now=False,
                                            lane=LANE, timings=False, show=None, verify=False))
    assert not out.get("error"), out
    assert camera_events(board) == []
    assert LANE not in canvas.state().shown
    assert not [p for p in sock.seq if p.get("show")]


def test_a_plain_say_is_still_gated_on_the_frame_last_shown(board, voice, monkeypatch):     # noqa: F811
    state, _ = voice
    bad_mermaid(board)
    canvas.apply("/point", {"selector": "bad", "look": True, "lane": LANE})
    monkeypatch.setattr(cli, "_request", lambda s, path, payload=None: status(LANE))
    out = cli.cmd_say(types.SimpleNamespace(session=state.session, text="about it", voice=None, now=False,
                                            lane=LANE, timings=False, show=None, verify=False))
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["frame"] == "bad", out
