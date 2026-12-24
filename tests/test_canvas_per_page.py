"""The canvas gate judges a frame by the page his hand was on last (with none touched, by the pages showing it, the
strictest of them), and names the page.

Each page measures a frame for its own screen: his portrait phone and his laptop give the same frame different
text sizes, shapes and (by theme) contrast. The server kept one reading per lane, from whichever open canvas
reported last, so a say's verdict turned on which screen spoke last. Now each page's /placed is kept apart
(`readings[lane][view]`), `/canvas/status` judges each frame by the pages showing its lane on an open canvas
(the voice server's page view reports, through the PAGES_SHOWING app hook), worst of each measure, and the
CLI names the page (`on the portrait 412x780 canvas`) in `canvas_check` and in a refusal.
"""
import asyncio
import json
import pathlib
import queue as _q

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from command_bridge import canvas, cli, config, server
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas_server
from command_bridge.canvas.folder import FolderStore

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
PHONE = {"width": 412, "height": 780}
LAPTOP = {"width": 1280, "height": 720}


def _placed(lane, view, frames, vp):
    body = {"lane": lane, "frames": frames,
            "viewport": {"visible": list(frames), "partial": [], "offscreen": [], "scale": 1.0, **vp}}
    if view is not None:
        body["view"] = view
    return canvas_server.apply("/placed", body)


# --------------------------------------------------------------------------- the page names itself

def _block(src: str, marker: str) -> str:
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def test_the_page_names_its_view_on_every_placed_report():
    assert "body: JSON.stringify({ lane: live, frames, view: pageView()," in _block(PAGE, "function report() {")


# --------------------------------------------------------------------------- page_label, strictest_reading

def test_a_page_is_named_by_its_canvas_shape():
    assert canvas_server.page_label(PHONE) == "portrait 412x780"
    assert canvas_server.page_label(LAPTOP) == "landscape 1280x720"
    assert canvas_server.page_label(None) == "a page"


READINGS = {
    "phone": {"frames": {"f": {"w": 600, "h": 900, "min_font_px": 8.0, "fit_scale": 0.5, "tall_x": 0.8,
                               "contrast": {"ratio": 9.0}}}, "viewport": PHONE},
    "laptop": {"frames": {"f": {"w": 600, "h": 900, "min_font_px": 15.0, "fit_scale": 1.2, "tall_x": 5.0,
                                "image_share": 0.9, "contrast": {"ratio": 1.2, "fg": "#111111"}}},
               "viewport": LAPTOP},
}


def test_both_showing_takes_the_worst_of_each_measure_and_names_its_page():
    got = canvas_server.strictest_reading(READINGS, "f", ["phone", "laptop"])
    assert got is not None
    assert got["min_font_px"] == 8.0 and got["fit_scale"] == 0.5        # the phone's smaller text
    assert got["tall_x"] == 5.0 and got["image_share"] == 0.9           # the laptop's taller shape, its share
    assert got["contrast"]["ratio"] == 1.2                              # the laptop's worse contrast
    assert got["on"] == {"min_font_px": "portrait 412x780", "tall_x": "landscape 1280x720",
                         "contrast": "landscape 1280x720"}


def test_only_the_page_showing_counts():
    got = canvas_server.strictest_reading(READINGS, "f", ["phone"])
    assert got is not None and got["tall_x"] == 0.8 and got["min_font_px"] == 8.0
    assert "image_share" not in got                                    # not carried over from another page
    assert set(got["on"].values()) == {"portrait 412x780"}


def test_the_picture_share_is_the_tall_pages_own():
    # The first page listed has a share; the taller page has none. The gallery rule must not read one page's
    # shape with another page's pictures.
    readings = {"laptop": {"frames": {"f": {"tall_x": 1.0, "image_share": 0.9}}, "viewport": LAPTOP},
                "phone": {"frames": {"f": {"tall_x": 5.0}}, "viewport": PHONE}}
    got = canvas_server.strictest_reading(readings, "f", ["laptop", "phone"])
    assert got is not None and got["tall_x"] == 5.0 and "image_share" not in got


def test_pictures_still_loading_on_any_page_showing_keep_the_verdict_coming():
    readings = {"laptop": {"frames": {"f": {"tall_x": 1.0}}, "viewport": LAPTOP},
                "phone": {"frames": {"f": {"tall_x": 1.1, "pictures_loading": 4}}, "viewport": PHONE}}
    got = canvas_server.strictest_reading(readings, "f", ["laptop", "phone"])
    assert got is not None and got["pictures_loading"] == 4
    assert "pictures_loading" not in (canvas_server.strictest_reading(readings, "f", ["laptop"]) or {})


def test_no_page_showing_or_none_measured_is_no_reading():
    assert canvas_server.strictest_reading(READINGS, "f", []) is None
    assert canvas_server.strictest_reading(READINGS, "f", ["tablet"]) is None
    assert canvas_server.strictest_reading(READINGS, "other", ["phone", "laptop"]) is None


# --------------------------------------------------------------------------- which pages show a lane

def test_pages_showing_a_lane_are_visible_open_on_it_fresh_and_not_gone():
    now = 1000.0
    views = {
        "phone": {"visible": True, "open": True, "lane": "magnus", "at": now - 5},
        "laptop": {"visible": True, "open": True, "lane": "magnus", "at": now - 5},
        "closed": {"visible": True, "open": False, "lane": "magnus", "at": now - 5},
        "hidden": {"visible": False, "open": True, "lane": "magnus", "at": now - 5},
        "elsewhere": {"visible": True, "open": True, "lane": "vela", "at": now - 5},
        "gone": {"visible": True, "open": True, "lane": "magnus", "at": now - 5, "gone": True},
        "stale": {"visible": True, "open": True, "lane": "magnus", "at": now - config.PAGE_VIEW_STALE_S - 1},
    }
    assert sorted(server.pages_showing(views, "magnus", now)) == ["laptop", "phone"]


NOW = 1000.0
IDLE = {"visible": True, "open": True, "lane": "magnus", "at": NOW - 5, "touched": 0}


@pytest.mark.parametrize("phone", [
    {"visible": True, "open": True, "lane": "magnus", "at": NOW - 5},
    {"visible": False, "open": True, "lane": "magnus", "at": NOW - 5},                        # he put it down a moment
    {"visible": False, "open": True, "lane": "magnus", "at": NOW - 5, "gone": True},          # and its stream ended
    {"visible": False, "open": True, "lane": "magnus", "at": NOW - config.PAGE_VIEW_STALE_S - 60},
    {"visible": True, "open": False, "lane": "vela", "at": NOW - 5},                          # the show will open it
])
def test_the_page_his_hand_was_on_last_judges_whatever_it_shows_now(phone):
    views = {"laptop": IDLE, "phone": {**phone, "touched": NOW - 40}}
    assert server.pages_showing(views, "magnus", NOW) == ["phone"]


def test_a_later_touch_elsewhere_moves_it():
    views = {"phone": {**IDLE, "touched": NOW - 40}, "laptop": {**IDLE, "touched": NOW - 3}}
    assert server.pages_showing(views, "magnus", NOW) == ["laptop"]


@pytest.mark.parametrize("phone, laptop, want", [
    ({"gone": True}, {"since": NOW - 20}, ["laptop"]),                     # the app closed, then the laptop page opened
    ({"gone": True}, {"since": NOW - 900}, ["phone"]),                     # put down a moment: the laptop was there before
    ({"visible": False}, {"since": NOW - 20}, ["phone"]),                  # hidden, not gone: still his
    ({"gone": True}, {"since": NOW - 20, "visible": False}, ["phone"]),    # a page he can't see is no move
    ({"gone": True}, {"since": NOW - 20, "gone": True}, ["phone"]),
    ({"gone": True}, {"since": NOW - 20, "at": NOW - config.PAGE_VIEW_STALE_S - 1}, ["phone"]),
])
def test_a_page_opened_after_the_touched_one_is_gone_ends_its_say(phone, laptop, want):
    views = {"phone": {**IDLE, "since": NOW - 500, "touched": NOW - 40, **phone}, "laptop": {**IDLE, **laptop}}
    assert server.pages_showing(views, "magnus", NOW) == want


def test_the_app_closed_and_opened_again_judges_under_its_new_id_before_any_touch():
    old = {**IDLE, "load": "l1", "since": NOW - 500, "touched": NOW - 40}
    views = {"app-1": old, "laptop": {**IDLE, "since": NOW - 900, "lane": "vela"}}
    server.page_view_gone(views, "app-1", "l1")
    assert server.pages_showing(views, "magnus", NOW) == ["app-1"], "closed, and nothing opened since"
    views["app-2"] = {**IDLE, "since": NOW - 10}
    assert server.pages_showing(views, "magnus", NOW) == ["app-2"]


def test_a_named_page_with_no_reading_leaves_the_frame_unmeasured():
    tall = {"f": {"tall_x": 5.0}}
    readings = {"laptop": {"at": 5.0, "frames": tall, "viewport": LAPTOP}}
    assert canvas_server.current_reading(readings, tall, 5.0, "f", ["phone"], None) is None
    got = canvas_server.current_reading(readings, tall, 5.0, "f", [], None)
    assert got and got["tall_x"] == 5.0, "with no page named, the last open canvas's reading, as before"


def test_a_frame_too_tall_only_on_an_untouched_page_does_not_stop_a_say(monkeypatch, tmp_path):
    """His phone, hand on it last, has gone hidden; a page nobody touched is open on the lane, where the frame is tall."""
    lane = "_perpage_touched"
    _setup(monkeypatch, tmp_path, lane)
    views = {"laptop": {**IDLE, "lane": lane}, "phone": {**IDLE, "lane": lane, "visible": False, "touched": NOW - 40}}
    app = web.Application()
    app[aio.PAGES_SHOWING] = lambda request, ln: server.pages_showing(views, ln, NOW)
    sub = _q.Queue()
    canvas_server._subscribers.append(sub)

    def gate():
        frame = {**_status(app)["lanes"][lane][0], "updated_s": 99}
        return cli._frame_gate({"clients": 1, "lanes": {lane: [frame]}, "shown": {}}, lane, about="f")
    try:
        ok = {"w": 600, "h": 900, "min_font_px": 15, "fit_scale": 1}
        _placed(lane, "laptop", {"f": {**ok, "tall_x": 5.0}}, LAPTOP)
        assert gate() is None, "his phone has not measured it: no page of his says it is tall"
        _placed(lane, "phone", {"f": {**ok, "tall_x": 0.8}}, PHONE)
        _placed(lane, "laptop", {"f": {**ok, "tall_x": 5.0}}, LAPTOP)           # the untouched page reports last
        assert gate() is None
        _placed(lane, "phone", {"f": {**ok, "tall_x": 8.0}}, PHONE)
        got = gate()
        assert got and got["reason"] == "too_tall" and got["on"] == "portrait 412x780"
    finally:
        canvas_server._subscribers.remove(sub)
        _cleanup(lane)


def test_the_voice_server_hands_the_canvas_its_pages():
    app = web.Application()
    server.watch_page_streams(app)
    assert callable(app[aio.PAGES_SHOWING])


# --------------------------------------------------------------------------- /placed, /relayout and status

def _status(app=None):
    req = make_mocked_request("GET", "/canvas/status", app=app) if app is not None else \
        make_mocked_request("GET", "/canvas/status")
    return json.loads(asyncio.run(aio.handle_canvas_status(req)).body.decode())


def _setup(monkeypatch, tmp_path, lane):
    monkeypatch.setattr(canvas_server.state(), "store", FolderStore(tmp_path / "canvas"))
    canvas_server.set_live(lane)
    canvas_server.apply("/frame", {"id": "f", "kind": "html", "content": "<p>x</p>", "lane": lane})


def _cleanup(lane):
    st = canvas_server.state()
    for d in (st.viewport, st.geometry, st.readings, st.lanes):
        d.pop(lane, None)


def test_each_page_keeps_its_own_reading_and_a_bare_tab_keeps_none(monkeypatch, tmp_path):
    lane = "_perpage_store"
    _setup(monkeypatch, tmp_path, lane)
    try:
        _placed(lane, "phone", {"f": {"w": 600, "h": 900, "tall_x": 0.8}}, PHONE)
        _placed(lane, "laptop", {"f": {"w": 600, "h": 900, "tall_x": 5.0}}, LAPTOP)
        _placed(lane, None, {"f": {"w": 600, "h": 900, "tall_x": 9.9}}, LAPTOP)     # shot, spectate: never his
        r = canvas_server.state().readings[lane]
        assert set(r) == {"phone", "laptop"}
        assert r["phone"]["frames"]["f"]["tall_x"] == 0.8 and r["laptop"]["viewport"]["width"] == 1280
        assert canvas_server.state().geometry[lane]["f"]["tall_x"] == 9.9    # layout still takes the last word
        canvas_server.apply("/relayout", {"lane": lane})
        assert lane not in canvas_server.state().readings                    # a re-pack forgets every reading
    finally:
        _cleanup(lane)


def test_status_judges_by_the_pages_showing_and_the_cli_names_the_page(monkeypatch, tmp_path):
    lane = "_perpage_status"
    _setup(monkeypatch, tmp_path, lane)
    showing = {"now": ["phone", "laptop"]}
    app = web.Application()
    app[aio.PAGES_SHOWING] = lambda request, ln: showing["now"] if ln == lane else []
    sub = _q.Queue()
    canvas_server._subscribers.append(sub)
    try:
        # The phone reports LAST and is fine; the laptop reported first and is too tall.
        _placed(lane, "laptop", {"f": {"w": 600, "h": 900, "min_font_px": 15, "fit_scale": 1, "tall_x": 5.0}}, LAPTOP)
        _placed(lane, "phone", {"f": {"w": 600, "h": 900, "min_font_px": 12, "fit_scale": 1, "tall_x": 0.8}}, PHONE)
        frame = _status(app)["lanes"][lane][0]
        assert frame["tall_x"] == 5.0 and frame["on"]["tall_x"] == "landscape 1280x720"
        issues = cli._canvas_issues({"clients": 1, "lanes": {lane: [frame]}}, lane)
        assert issues[0]["too_tall"]["on"] == "landscape 1280x720"
        assert "on the landscape 1280x720 canvas" in cli._canvas_problem(issues[0])
        st = {"clients": 1, "lanes": {lane: [{**frame, "updated_s": 99}]}, "shown": {lane: {"id": "f", "age_s": 1}}}
        got = cli._frame_gate(st, lane, about="f")
        assert got and got["reason"] == "too_tall" and got["on"] == "landscape 1280x720"
        assert "landscape 1280x720" in got["error"]

        # Only the phone showing now (his laptop canvas closed): the laptop's tall reading no longer counts.
        showing["now"] = ["phone"]
        frame = _status(app)["lanes"][lane][0]
        assert frame["tall_x"] == 0.8
        st = {"clients": 1, "lanes": {lane: [{**frame, "updated_s": 99}]}, "shown": {lane: {"id": "f", "age_s": 1}}}
        assert cli._frame_gate(st, lane, about="f") is None

        # No page showing it: the last open canvas's reading, as before (the phone's, which spoke last).
        showing["now"] = []
        frame = _status(app)["lanes"][lane][0]
        assert frame["tall_x"] == 0.8 and "on" not in frame
        # No hook at all (the standalone canvas server): the same.
        assert _status()["lanes"][lane][0]["tall_x"] == 0.8
    finally:
        canvas_server._subscribers.remove(sub)
        _cleanup(lane)


def test_too_small_names_the_page_too():
    frame = {"id": "f", "kind": "html", "file": "f.html", "min_font_px": 6, "readable": False, "updated_s": 99,
             "on": {"min_font_px": "portrait 412x780"}}
    st = {"clients": 1, "lanes": {"magnus": [frame]}, "shown": {"magnus": {"id": "f", "age_s": 1}}}
    issues = cli._canvas_issues(st, "magnus")
    assert issues[0]["too_small"]["on"] == "portrait 412x780"
    assert cli._canvas_problem(issues[0]).endswith("on the portrait 412x780 canvas")
    got = cli._frame_gate(st, "magnus", about="f")
    assert got and got["reason"] == "too_small" and got["on"] == "portrait 412x780"
    assert "6px on the portrait 412x780 canvas at the zoom" in got["error"] and " on on " not in got["error"]


def test_low_contrast_names_the_page():
    frame = {"id": "f", "kind": "html", "contrast": {"ratio": 1.1, "fg": "#111111", "bg": "#1e1c1a"},
             "on": {"contrast": "landscape 1280x720"}}
    issues = cli._canvas_issues({"clients": 1, "lanes": {"magnus": [frame]}}, "magnus")
    assert issues[0]["low_contrast"]["on"] == "landscape 1280x720"
    assert "on the landscape 1280x720 canvas" in cli._canvas_problem(issues[0])


def test_describe_says_so():
    assert "on the" in json.dumps(cli.DESCRIBE) and "pages showing" in json.dumps(cli.DESCRIBE)
