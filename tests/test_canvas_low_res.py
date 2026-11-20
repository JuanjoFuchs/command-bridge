"""A picture on the canvas warns when it has too few pixels to zoom into.

JJ, 2026-11-13 12:03 (via magnus): *"the goal of having a canvas is to be able to zoom in, and there's no
point on zooming in into a pixelated picture ... So we need to include high resolution ones."*

The on-screen size is only knowable on the page, so it rides spec 019's path: the page measures each
frame's worst <img> (an image frame renders as one too) against the pixels it needs at the zoom `look`
lands on, times 2 (zoomed in) times the screen's devicePixelRatio, and posts it with the geometry it
already sends to /placed. The server stores that verbatim; the CLI's `canvas_check`, which rides every
`say`, reports it as `low_res`. A warning, never a refusal (vela, 2026-11-13 12:05).
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import canvas, cli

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


def _image_need(imgs, fit, dpr):
    consts = next(ln for ln in PAGE.splitlines() if "const LOW_RES_ZOOM" in ln)
    js = (consts + "\n" + _block(PAGE, "function imageNeed(") +
          f"\nconsole.log(JSON.stringify(imageNeed({json.dumps(imgs)}, {fit}, {dpr})));")
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


# --------------------------------------------------------------------------- the page's measure

@needs_node
def test_a_picture_with_too_few_pixels_for_a_2x_zoom_is_named():
    # 600 canvas px wide, `look` lands at 1.5, his screen at dpr 1: on screen 900, zoomed 2x 1800.
    got = _image_need([{"src": "/canvas/file/magnus/card.png?h=ab12", "nw": 800, "nh": 600,
                        "cw": 600, "ch": 450}], 1.5, 1)
    assert got == {"src": "card.png", "natural": [800, 600], "needs": [1800, 1350]}


@needs_node
def test_enough_pixels_is_no_warning_and_dpr_counts():
    big = [{"src": "a.png", "nw": 3600, "nh": 2700, "cw": 600, "ch": 450}]
    assert _image_need(big, 1.5, 1) is None
    assert _image_need(big, 1.5, 2) is None          # exactly enough (needs 3600x2700) is enough
    assert _image_need(big, 1.5, 2.5) is not None    # a sharper screen needs more


@needs_node
def test_the_worst_picture_in_a_frame_is_the_one_named():
    # mizar: `meh` comes BEFORE `worst`, so this pins the worst, not the first short one.
    imgs = [{"src": "fine.png", "nw": 4000, "nh": 3000, "cw": 400, "ch": 300},
            {"src": "meh.png", "nw": 700, "nh": 500, "cw": 400, "ch": 300},     # short too: 0.83 of 800x600
            {"src": "worst.jpg", "nw": 300, "nh": 200, "cw": 400, "ch": 300}]   # 0.33
    assert _image_need(imgs, 1, 1)["src"] == "worst.jpg"


@needs_node
def test_vector_and_unloaded_pictures_are_skipped():
    imgs = [{"src": "diagram.svg", "nw": 100, "nh": 100, "cw": 600, "ch": 600},
            {"src": "data:image/svg+xml;base64,AAAA", "nw": 50, "nh": 50, "cw": 600, "ch": 600},
            {"src": "loading.png", "nw": 0, "nh": 0, "cw": 600, "ch": 600}]
    assert _image_need(imgs, 1, 1) is None


def test_the_page_measures_it_on_the_report_it_already_sends():
    report = _block(PAGE, "function report() {")
    assert "imageNeed(" in report and "g.image_px" in report
    assert "devicePixelRatio" in report


def test_a_picture_that_loads_after_the_report_is_measured_when_it_lands():
    # mizar's risk on b28a383: an <img> with a fixed width/height in an html frame keeps its box when it
    # loads, so nothing re-lays-out and nothing re-reports; it was never measured. The report hooks it once.
    report = _block(PAGE, "function report() {")
    assert 'addEventListener("load", relayoutSoon, { once: true })' in report
    assert "dataset.cbresw" in report      # hooked once per picture, not on every report


# --------------------------------------------------------------------------- the CLI's warning

def _status(frame, clients=1):
    return {"clients": clients, "lanes": {"magnus": [frame]}}


LOW = {"src": "card.png", "natural": [800, 600], "needs": [1800, 1350]}


def test_canvas_check_reports_low_res_with_the_remedy():
    issues = cli._canvas_issues(_status({"id": "cards", "kind": "html", "file": "cards.html",
                                         "image_px": LOW}), "magnus")
    assert issues == [{"id": "cards", "file": "cards.html", "low_res": LOW}]
    problem = cli._canvas_problem(issues[0])
    assert problem.startswith("low_res: card.png 800x600, needs 1800x1350 at 2x zoom")
    assert "full-resolution" in problem


def test_an_image_frame_is_checked_too_and_no_page_means_no_claim():
    # magnus 15:32:47 (2026-11-13): image frames count; which frames get REPORTED is the scope rule in
    # tests/test_low_res_noise.py (the shown or on-screen frame only).
    frame = {"id": "photo", "kind": "image", "file": "photo.jpg", "image_px": LOW}
    assert cli._canvas_issues(_status(frame), "magnus")[0]["low_res"] == LOW
    assert cli._canvas_issues(_status(frame, clients=0), "magnus") == []


def test_low_res_never_refuses_a_say():
    frame = {"id": "photo", "kind": "image", "file": "photo.jpg", "image_px": LOW, "updated_s": 99}
    st = {**_status(frame), "shown": {"magnus": {"id": "photo", "age_s": 1}}}
    assert cli._frame_gate(st, "magnus", about="photo") is None


def test_describe_names_the_problem():
    assert "low_res" in json.dumps(cli.DESCRIBE)


def test_the_page_measurement_reaches_the_agent_through_the_real_status_projection():
    """mizar's block C FAIL (2026-11-13): the page computed image_px and /placed stored it, but /canvas/status
    projected only min_font_px / readable / fit_scale, so every frame read image_px None and `say` never
    returned low_res. The unit tests passed because they handed _canvas_issues a dict that already had it.
    This one goes /placed -> the aio /canvas/status handler -> _canvas_issues, as `say` does."""
    import asyncio
    import queue as _q

    from aiohttp.test_utils import make_mocked_request

    from command_bridge.canvas import aio
    from command_bridge.canvas import server as canvas_server

    canvas = canvas_server
    lane = "_lowres_status"
    need = {"src": "photo.png", "nw": 400, "nh": 300, "need_w": 1200, "need_h": 900}
    canvas.set_live(lane)
    canvas.apply("/frame", {"id": "photo", "kind": "html", "content": "<img src='photo.png'>", "lane": lane})
    canvas.apply("/placed", {"lane": lane,
                             "frames": {"photo": {"x": 0, "y": 0, "w": 600, "h": 450, "fit_scale": 1.0,
                                                  "image_px": need}},
                             "viewport": {"visible": ["photo"], "partial": [], "offscreen": [],
                                          "scale": 1.0, "width": 1600, "height": 900}})

    def status():
        return json.loads(asyncio.run(aio.handle_canvas_status(
            make_mocked_request("GET", "/canvas/status"))).body.decode())

    sub = _q.Queue()
    canvas._subscribers.append(sub)
    try:
        st = status()
        assert st["lanes"][lane][0].get("image_px") == need, "the page's measurement rides through"
        issues = cli._canvas_issues(st, lane)
        assert issues and issues[0]["low_res"] == need, "and `say` reports it"
    finally:
        canvas._subscribers.remove(sub)
    st = status()                                      # no page: no claim, a stale reading is a lie
    assert st["lanes"][lane][0].get("image_px") is None and not cli._canvas_issues(st, lane)
    canvas._viewport.pop(lane, None)
    canvas._geometry.pop(lane, None)
    canvas._lanes.pop(lane, None)
