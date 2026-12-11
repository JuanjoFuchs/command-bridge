"""A frame much taller than the canvas is reported, and refused when it is the one being shown.

A frame he calls too tall is a rule he set. The canvas's shape is only knowable on his page, so it rides spec
019's path: the page measures `tall_x`, how many canvas heights the frame is when its width fills the canvas,
and posts it with the geometry it already sends to /placed. The server relays it, only with a page connected;
the CLI words it as `too_tall` in `canvas_check` and refuses a say that shows it, over `config.CANVAS_TALL_X`
(2.0). A document he scrolls (markdown, text) and a picture are advice only, unless the markdown is mostly
pictures.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import canvas, cli, config

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src: str, marker: str) -> str:
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _tall_x(w, h, cw, ch):
    js = _block(PAGE, "function tallX(") + f"\nconsole.log(JSON.stringify(tallX({w}, {h}, {cw}, {ch})));"
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return json.loads(out)


# --------------------------------------------------------------------------- the page's measure

@needs_node
def test_a_column_on_a_wide_canvas_is_many_canvas_heights():
    assert _tall_x(600, 3000, 1600, 900) == 8.9


@needs_node
def test_a_frame_the_canvas_shape_is_one():
    assert _tall_x(1600, 900, 1600, 900) == 1.0
    assert _tall_x(800, 450, 1600, 900) == 1.0       # the shape, not the size


@needs_node
def test_a_wide_frame_is_under_one_and_nothing_measured_is_null():
    assert _tall_x(1600, 400, 1600, 900) < 1
    assert _tall_x(0, 400, 1600, 900) is None
    assert _tall_x(600, 400, 0, 0) is None


def test_the_page_reports_it_on_the_report_it_already_sends():
    report = _block(PAGE, "function report() {")
    assert "tallX(" in report and "if (tx != null) g.tall_x = tx;" in report
    assert "imageShare(" in report and "if (share != null) g.image_share = share;" in report


def _share(spans, h):
    js = _block(PAGE, "function imageShare(") + f"\nconsole.log(JSON.stringify(imageShare({json.dumps(spans)}, {h})));"
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_image_share_is_the_union_of_picture_spans_over_the_height():
    assert _share([[0, 500]], 1000) == 0.5
    assert _share([[0, 500], [0, 500]], 1000) == 0.5          # side by side: counted once
    assert _share([[0, 400], [300, 700]], 1000) == 0.7        # overlapping rows
    assert _share([[0, 500], [100, 200]], 1000) == 0.5        # a short picture beside a tall one adds nothing
    assert _share([[600, 900], [0, 100]], 1000) == 0.4        # any order
    assert _share([], 1000) == 0.0
    assert _share([[0, 10]], 0) is None


# --------------------------------------------------------------------------- the CLI's check and gate

def _status(frame, clients=1):
    return {"clients": clients, "lanes": {"magnus": [frame]}}


def test_the_threshold_is_the_one_decided():
    assert config.CANVAS_TALL_X == 2.0     # the literal magnus approved, not the constant read back


def test_canvas_check_reports_too_tall():
    frame = {"id": "pics", "kind": "html", "file": "pics.html", "tall_x": 6}
    issues = cli._canvas_issues(_status(frame), "magnus")
    assert issues == [{"id": "pics", "file": "pics.html", "too_tall": {"tall_x": 6, "max_x": 2.0}}]
    problem = cli._canvas_problem(issues[0])
    assert problem.startswith("too_tall: 6 canvas heights, max 2")


def test_under_the_threshold_or_no_page_is_no_claim():
    assert cli._canvas_issues(_status({"id": "a", "kind": "html", "tall_x": 1.9}), "magnus") == []
    assert cli._canvas_issues(_status({"id": "a", "kind": "html", "tall_x": 6}, clients=0), "magnus") == []


@pytest.mark.parametrize("kind", ["markdown", "text", "image"])
def test_a_document_or_a_picture_is_reported_but_never_refused(kind):
    # Text is a document he scrolls, and a tall picture still gets the note (a skipped frame is unmeasured) but
    # is never refused.
    frame = {"id": "doc", "kind": kind, "file": "doc", "tall_x": 5, "updated_s": 99,
             "min_font_px": 14, "readable": True}
    assert cli._canvas_issues(_status(frame), "magnus")[0]["too_tall"]["tall_x"] == 5
    st = {**_status(frame), "shown": {"magnus": {"id": "doc", "age_s": 1}}}
    assert cli._frame_gate(st, "magnus", about="doc") is None


def test_a_markdown_gallery_is_refused_and_a_markdown_document_is_not():
    # The frame he called too tall was markdown, twelve pictures under headings. Mostly pictures
    # (over CANVAS_TALL_IMAGE_SHARE of its height) refuses; a text document with a picture in it stays advice.
    assert config.CANVAS_TALL_IMAGE_SHARE == 0.5

    def gate(share):
        frame = {"id": "md", "kind": "markdown", "file": "md.md", "tall_x": 6, "image_share": share,
                 "updated_s": 99, "min_font_px": 14, "readable": True}
        return cli._frame_gate({**_status(frame), "shown": {"magnus": {"id": "md", "age_s": 1}}}, "magnus",
                               about="md")
    got = gate(0.9)
    assert got and got["reason"] == "too_tall" and got["image_share"] == 0.9
    assert gate(0.3) is None
    assert gate(0.5) is None                                 # "mostly" is more than half


def test_the_page_counts_pictures_still_loading_and_reports_again_when_each_lands():
    report = _block(PAGE, "function report() {")
    assert "if (loading) g.pictures_loading = loading;" in report
    hook = _block(report, "if (!im.dataset.cbshare) {")     # the loading count's own hook, not low_res's
    assert 'im.addEventListener("load", relayoutSoon, { once: true });' in hook
    assert 'im.addEventListener("error", relayoutSoon, { once: true });' in hook


FRESH = {"id": "g", "kind": "markdown", "file": "g.md", "tall_x": 1.2, "updated_s": 0.5,
         "min_font_px": 14, "readable": True}           # a few headings measured, the twelve pictures not yet in
LANDED = {**FRESH, "tall_x": 6.0, "image_share": 0.9}


def _gate_on(frame):
    st = {**_status(frame), "shown": {"magnus": {"id": frame["id"], "age_s": 1}}}
    return cli._frame_gate(st, "magnus", about=frame["id"])


def test_a_gallery_shown_before_its_pictures_land_waits_rather_than_speaks():
    # Without the count, the fresh reading is a short text frame: advice only, so the say went out.
    assert _gate_on(FRESH) is None
    assert _gate_on({**FRESH, "pictures_loading": 12}) == {"wait": True}
    got = _gate_on(LANDED)
    assert got and got["reason"] == "too_tall"


def test_the_say_gate_waits_through_the_loading_and_refuses_once_they_land(monkeypatch):
    import types
    polls = iter([{**FRESH, "pictures_loading": 12}, {**FRESH, "pictures_loading": 3}, LANDED])
    last = {}

    def fake_request(session, path):
        last["frame"] = next(polls, last.get("frame"))
        return {**_status(last["frame"]), "shown": {"magnus": {"id": "g", "age_s": 1}}}
    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    got = cli._frame_refusal(types.SimpleNamespace(lane="magnus", session="main"), about="g")
    assert got and got["reason"] == "too_tall"


@pytest.mark.parametrize("kind", ["html", "svg", "mermaid", "vega", "anim", "live"])
def test_a_drawing_too_tall_is_refused_whatever_its_kind(kind):
    # Refusal stays for every drawing kind. An animation's text is unmeasured, but
    # its shape is its box, so it is judged on that.
    frame = {"id": "d", "kind": kind, "file": "d", "tall_x": 5, "updated_s": 99, "render": "ok",
             "min_font_px": 14, "readable": True}
    st = {**_status(frame), "shown": {"magnus": {"id": "d", "age_s": 1}}}
    got = cli._frame_gate(st, "magnus", about="d")
    assert got and got["reason"] == "too_tall"


def test_a_say_showing_a_too_tall_frame_is_refused():
    frame = {"id": "pics", "kind": "html", "file": "pics.html", "tall_x": 6, "updated_s": 99,
             "min_font_px": 14, "readable": True}
    st = {**_status(frame), "shown": {"magnus": {"id": "pics", "age_s": 1}}}
    got = cli._frame_gate(st, "magnus", about="pics")
    assert got and got["reason"] == "too_tall" and got["spoke"] is False
    assert got["code"] == config.FRAME_REFUSAL_CODE
    assert got["tall_x"] == 6 and got["max_x"] == 2.0
    assert "pics.html" in got["remedy"]


def test_no_page_means_no_refusal():
    frame = {"id": "pics", "kind": "html", "file": "pics.html", "tall_x": 6, "updated_s": 99}
    st = {**_status(frame, clients=0), "shown": {"magnus": {"id": "pics", "age_s": 1}}}
    assert cli._frame_gate(st, "magnus", about="pics") is None


def test_describe_names_it():
    assert "too_tall" in json.dumps(cli.DESCRIBE)
    assert "too_tall" in cli.ERROR_CODES[config.FRAME_REFUSAL_CODE]


def test_the_page_measurement_reaches_the_agent_through_the_real_status_projection(monkeypatch, tmp_path):
    """/placed -> the aio /canvas/status handler -> _canvas_issues, as `say` does (mizar's block C lesson on
    low_res: a field the status projection drops passes every unit test and never reaches an agent). And with
    no page connected the reading is gone: the raw geometry is merged into the frame, so it must be dropped."""
    import asyncio
    import queue as _q

    from aiohttp.test_utils import make_mocked_request

    from command_bridge.canvas import aio
    from command_bridge.canvas import server as canvas_server
    from command_bridge.canvas.folder import FolderStore

    monkeypatch.setattr(canvas_server.state(), "store", FolderStore(tmp_path / "canvas"))
    lane = "_tall_status"
    canvas_server.set_live(lane)
    canvas_server.apply("/frame", {"id": "pics", "kind": "html", "content": "<p>x</p>", "lane": lane})
    canvas_server.apply("/placed", {"lane": lane,
                                    "frames": {"pics": {"x": 0, "y": 0, "w": 600, "h": 3000, "fit_scale": 1.0,
                                                        "min_font_px": 14, "tall_x": 8.9,
                                                        "image_share": 0.8, "pictures_loading": 2}},
                                    "viewport": {"visible": ["pics"], "partial": [], "offscreen": [],
                                                 "scale": 1.0, "width": 1600, "height": 900}})

    def status():
        return json.loads(asyncio.run(aio.handle_canvas_status(
            make_mocked_request("GET", "/canvas/status"))).body.decode())

    sub = _q.Queue()
    canvas_server._subscribers.append(sub)
    try:
        st = status()
        assert st["lanes"][lane][0].get("tall_x") == 8.9, "the page's measurement rides through"
        assert st["lanes"][lane][0].get("image_share") == 0.8
        assert st["lanes"][lane][0].get("pictures_loading") == 2
        issues = cli._canvas_issues(st, lane)
        assert issues and issues[0]["too_tall"]["tall_x"] == 8.9, "and `say` reports it"
        # The standalone server's /status projects through _frame_view, which merges the raw geometry: with no
        # page measuring, the reading must not survive there either.
        assert canvas_server._frame_view(lane, "pics", measured=True).get("tall_x") == 8.9
        stale = canvas_server._frame_view(lane, "pics", measured=False)
        assert "tall_x" not in stale and "image_share" not in stale and "pictures_loading" not in stale
    finally:
        canvas_server._subscribers.remove(sub)
        st = status()                                  # no page: no claim, a stale reading is a lie
        canvas_server._viewport.pop(lane, None)
        canvas_server._geometry.pop(lane, None)
        canvas_server._lanes.pop(lane, None)
    assert st["lanes"][lane][0].get("tall_x") is None and not cli._canvas_issues(st, lane)
    assert st["lanes"][lane][0].get("image_share") is None
