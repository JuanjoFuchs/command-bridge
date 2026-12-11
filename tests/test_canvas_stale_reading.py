"""A page's reading of a frame counts only for the version of the frame it measured.

A frame trimmed to fit was refused by `say --show` as 2.1 canvas heights tall: the shape of the version before the
trim. Nothing had measured the new one yet, and the server kept each page's last reading with no tie to the version
it was taken of, so once the say gate's render wait was over it judged the new file by the old file's shape.

Now a reading taken before the frame's last write is no reading: the status leaves that frame unmeasured, which the
gate already treats as a verdict still coming (it waits its render window, then speaks, and `canvas_check` reports
what the page finds later). A reading taken after the write is judged as before.
"""
import asyncio
import json
import pathlib
import queue as _q
import time

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from command_bridge import cli
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas_server
from command_bridge.canvas.folder import FolderStore

LAPTOP = {"width": 1616, "height": 817}
TALL = {"w": 1050, "h": 1120, "min_font_px": 14, "fit_scale": 1, "tall_x": 2.1}
FIXED = {"w": 1050, "h": 870, "min_font_px": 14, "fit_scale": 1, "tall_x": 1.6}
STILL_TALL = {"w": 1050, "h": 1180, "min_font_px": 14, "fit_scale": 1, "tall_x": 2.2}


def _placed(lane, view, frames):
    body = {"lane": lane, "frames": frames, "view": view,
            "viewport": {"visible": list(frames), "partial": [], "offscreen": [], "scale": 1.0, **LAPTOP}}
    return canvas_server.apply("/placed", body)


def _write(lane, content):
    canvas_server.apply("/frame", {"id": "f", "kind": "html", "content": content, "lane": lane})


def _status(app):
    req = make_mocked_request("GET", "/canvas/status", app=app)
    return json.loads(asyncio.run(aio.handle_canvas_status(req)).body.decode())


def _gate(frame, lane, updated_s):
    st = {"clients": 1, "lanes": {lane: [{**frame, "updated_s": updated_s}]}, "shown": {lane: {"id": "f", "age_s": 1}}}
    return cli._frame_gate(st, lane, about="f")


def _tick():
    time.sleep(0.05)          # the server stamps both the write and the reading with time.time(): keep them ordered


def _run(monkeypatch, tmp_path, lane, showing):
    monkeypatch.setattr(canvas_server.state(), "store", FolderStore(tmp_path / "canvas"))
    canvas_server.set_live(lane)
    app = web.Application()
    app[aio.PAGES_SHOWING] = lambda request, ln: showing if ln == lane else []
    sub = _q.Queue()
    canvas_server._subscribers.append(sub)
    try:
        _write(lane, "<p>the long version</p>")
        _tick()
        _placed(lane, "laptop", {"f": TALL})
        frame = _status(app)["lanes"][lane][0]
        assert frame["tall_x"] == 2.1                                  # measured on this version: judged
        assert _gate(frame, lane, updated_s=99)["reason"] == "too_tall"

        _tick()
        _write(lane, "<p>the trimmed version</p>")                     # rewritten; no page has measured it yet
        frame = _status(app)["lanes"][lane][0]
        assert "tall_x" not in frame, "the old version's shape was judged as the new one's"
        assert frame.get("min_font_px") is None
        assert _gate(frame, lane, updated_s=0.5) == {"wait": True}     # a fresh show waits for the page
        assert _gate(frame, lane, updated_s=10) is None                # then speaks, as with a closed canvas

        _tick()
        _placed(lane, "laptop", {"f": FIXED})                          # the page measures the new version
        frame = _status(app)["lanes"][lane][0]
        assert frame["tall_x"] == 1.6
        assert _gate(frame, lane, updated_s=10) is None

        _tick()
        _write(lane, "<p>longer again</p>")
        _tick()
        _placed(lane, "laptop", {"f": STILL_TALL})                     # a reading after the write still refuses
        frame = _status(app)["lanes"][lane][0]
        assert _gate(frame, lane, updated_s=10)["reason"] == "too_tall"
    finally:
        canvas_server._subscribers.remove(sub)
        st = canvas_server.state()
        for d in (st.viewport, st.geometry, st.readings, st.lanes, getattr(st, "geometry_at", {})):
            d.pop(lane, None)


def _ver(lane):
    return canvas_server.frame_ver(canvas_server.state().lanes[lane]["f"])


def _run_versions(monkeypatch, tmp_path, lane, showing):
    """Arrival time is not version: a report that reaches the server after the write can still carry the layout of the
    version before (sent in flight, or for a scroll before the page re-laid out). The page names the version it laid
    out, and only a reading of the current version counts."""
    monkeypatch.setattr(canvas_server.state(), "store", FolderStore(tmp_path / "canvas"))
    canvas_server.set_live(lane)
    app = web.Application()
    app[aio.PAGES_SHOWING] = lambda request, ln: showing if ln == lane else []
    sub = _q.Queue()
    canvas_server._subscribers.append(sub)
    try:
        _write(lane, "<p>the long version</p>")
        old = _ver(lane)
        _placed(lane, "laptop", {"f": {**TALL, "ver": old}})
        assert _status(app)["lanes"][lane][0]["tall_x"] == 2.1

        _write(lane, "<p>the trimmed version</p>")
        new = _ver(lane)
        assert new != old
        events = []
        while not sub.empty():
            events.append(sub.get_nowait())
        assert any(new in json.dumps(e, default=str) for e in events), "the page is never told the version it draws"
        _tick()
        _placed(lane, "laptop", {"f": {**TALL, "ver": old}})            # after the write, of the version before
        frame = _status(app)["lanes"][lane][0]
        assert "tall_x" not in frame, "a late report of the old layout was judged as the new version"

        _placed(lane, "laptop", {"f": {**FIXED, "ver": new}})
        assert _status(app)["lanes"][lane][0]["tall_x"] == 1.6

        canvas_server.apply("/frame", {"id": "f", "kind": "html", "content": "<p>the trimmed version</p>",
                                       "lane": lane})                    # the same bytes again: the same version
        assert _ver(lane) == new and _status(app)["lanes"][lane][0]["tall_x"] == 1.6
    finally:
        canvas_server._subscribers.remove(sub)
        st = canvas_server.state()
        for d in (st.viewport, st.geometry, st.readings, st.lanes, getattr(st, "geometry_at", {})):
            d.pop(lane, None)


def test_a_late_report_of_the_old_version_is_no_reading_on_a_page_showing_the_lane(monkeypatch, tmp_path):
    _run_versions(monkeypatch, tmp_path, "_ver_showing", ["laptop"])


def test_a_late_report_of_the_old_version_is_no_reading_on_the_fallback(monkeypatch, tmp_path):
    _run_versions(monkeypatch, tmp_path, "_ver_fallback", [])


def test_a_frames_status_drops_the_measures_of_a_late_report_of_the_old_version(monkeypatch, tmp_path):
    """The lane's frame view (`status`) must not read "readable" off the layout before a trim, even when that old
    layout's report arrived after the write: where the frame sits may stay, its verdict on this version may not."""
    lane = "_ver_view"
    monkeypatch.setattr(canvas_server.state(), "store", FolderStore(tmp_path / "canvas"))
    canvas_server.set_live(lane)
    try:
        _write(lane, "<p>the long version</p>")
        old = _ver(lane)
        _placed(lane, "laptop", {"f": {**TALL, "ver": old}})
        assert canvas_server._frame_view(lane, "f")["tall_x"] == 2.1

        _write(lane, "<p>the trimmed version</p>")
        _tick()
        _placed(lane, "laptop", {"f": {**TALL, "ver": old}})            # after the write, of the version before
        view = canvas_server._frame_view(lane, "f")
        judged = {k: view[k] for k in canvas_server.MEASURES if view.get(k) is not None}
        assert not judged, f"status judged the new version by the old layout: {judged}"
        assert view.get("readable") is None
        assert view["h"] == TALL["h"]                                   # where it sits is still reported

        _placed(lane, "laptop", {"f": {**FIXED, "ver": _ver(lane)}})
        assert canvas_server._frame_view(lane, "f")["tall_x"] == 1.6
    finally:
        st = canvas_server.state()
        for d in (st.viewport, st.geometry, st.readings, st.lanes, getattr(st, "geometry_at", {})):
            d.pop(lane, None)


def test_a_page_connecting_after_the_write_is_told_each_frames_version(monkeypatch, tmp_path):
    """A page that connects (or reloads) after a write gets its frames from the `/events` replay. Without the version
    there, it never names one in /placed, and every reloaded page falls back to the arrival rule this fix replaces."""
    lane = "_ver_replay"
    monkeypatch.setattr(canvas_server.state(), "store", FolderStore(tmp_path / "canvas"))
    try:
        _write(lane, "<p>the trimmed version</p>")
        backlog, _, _ = canvas_server.replay()
        frames = [f for ln, f in backlog if ln == lane]
        assert [f.get("ver") for f in frames] == [_ver(lane)], "a replayed frame carries no version"
    finally:
        canvas_server.state().lanes.pop(lane, None)


def test_the_page_records_the_version_only_once_drawn_and_echoes_it():
    page = (pathlib.Path(canvas_server.__file__).with_name("page.py")).read_text(encoding="utf-8")
    assert "c.ver = msg.ver" in page and "if (c.ver) g.ver = c.ver;" in page
    drawn = page.index('c.el.dataset.painted = "1";')
    assert page.index("c.ver = msg.ver") > drawn, "the version is claimed before the frame is drawn"


def test_a_reading_from_before_the_rewrite_is_no_reading_on_a_page_showing_the_lane(monkeypatch, tmp_path):
    _run(monkeypatch, tmp_path, "_stale_showing", ["laptop"])


def test_the_last_open_canvas_fallback_is_held_to_the_same_rule(monkeypatch, tmp_path):
    _run(monkeypatch, tmp_path, "_stale_fallback", [])
