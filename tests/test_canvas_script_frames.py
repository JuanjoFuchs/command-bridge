"""A frame that needs a <script> to draw is reported as not rendering, so `say` is refused about it.

JJ, 2026-10-15 12:16: "The things have not rendered, I only see the titles and the legends." strip-mock.html
drew its strips with an inline <script>; canvas frames are inserted as HTML and run no scripts, so only
the static titles showed, and `say`'s frame gate (1ad7206) saw a rendered frame and let the explanation
through. Now the frame's own source says it will not draw: `status` carries a `render_error` for it,
with no page needed, and the gate refuses on that like any render failure. An `.anim.html` frame is the
one kind that runs a script (in its sandboxed iframe), so it is exempt.

`status` runs through the real aiohttp handler; the gate is the pure `_frame_gate`.
"""
import asyncio
import json

import pytest
from aiohttp.test_utils import make_mocked_request

from command_bridge import cli, config
from command_bridge.canvas import aio, folder
from command_bridge.canvas import server as canvas

LANE = "_scripts"


@pytest.mark.parametrize("kind, content, flagged", [
    ("html", "<h1>Strips</h1><div id=s></div><script>draw()</script>", True),
    ("html", "<H1>x</H1><SCRIPT src='x.js'></SCRIPT>", True),
    ("svg", "<svg><script>1</script><rect/></svg>", True),
    ("markdown", "# Title\n\n<script>alert(1)</script>\n", True),
    ("html", "<p>a static table, no scripts</p><code>&lt;script&gt;</code>", False),
    ("markdown", "Use a `<script>` tag in the page, not in a frame.", False),
    ("anim", "<script>window.duration=3</script>", False),     # an animation runs its script
    ("mermaid", "flowchart LR\n  script --> page", False),
])
def test_needs_script_reads_the_source(kind, content, flagged):
    err = folder.needs_script(content, kind)
    assert bool(err) is flagged
    if flagged:
        assert "script" in err and "run no scripts" in err


def _status(lane):
    async def go():
        return await aio.handle_canvas_status(make_mocked_request("GET", f"/canvas/status?lane={lane}"))
    return json.loads(asyncio.run(go()).text)


@pytest.fixture
def lane():
    yield LANE
    canvas.state().lanes.pop(LANE, None)


def test_status_reports_a_script_frame_as_a_render_error(lane):
    code, body = canvas.apply("/frame", {"id": "strips", "kind": "html", "lane": lane,
                                         "content": "<h1>Strips</h1><script>draw()</script>"})
    assert code == 200, body
    frames = {f["id"]: f for f in _status(lane)["lanes"][lane]}
    assert "run no scripts" in frames["strips"]["render_error"]


def test_say_is_refused_about_a_script_frame_it_just_showed(lane):
    canvas.apply("/frame", {"id": "strips", "kind": "html", "lane": lane,
                            "content": "<h1>Strips</h1><script>draw()</script>"})
    status = _status(lane)
    status["shown"] = {lane: {"id": "strips", "age_s": 1.0}}
    status["clients"] = 1
    gate = cli._frame_gate(status, lane)
    assert gate and gate["code"] == config.FRAME_REFUSAL_CODE and gate["reason"] == "render_error"
    assert "script" in gate["remedy"] or "script" in gate["error"]
