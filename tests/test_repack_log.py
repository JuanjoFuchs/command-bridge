"""The canvas page logs a re-pack that moved frames, so a look that landed and then left his screen can be read.

`canvas_repack` says which lane, why, the frame kept under him, the one last settled on, and whether the tab was hidden;
each look outcome carries `seen_frame`. Pure: the routes called with a stand-in request, and the page's source read. What
the real page sends is in test_repack_holds_his_frame_page.py.
"""
import asyncio
import types

import pytest

from command_bridge import timing
from command_bridge.canvas import aio


class _Req:
    def __init__(self, body):
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}

    async def json(self):
        return self._body


@pytest.fixture
def log(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(aio, "_st", lambda request: types.SimpleNamespace(name="rp"))
    monkeypatch.setattr(aio, "_look_reports", [])
    monkeypatch.setattr(aio, "_repack_reports", [])
    monkeypatch.setattr(aio.canvas, "look_answered", lambda *a, **k: None)
    return lambda stage: [e for e in timing.read("rp") if e.get("stage") == stage]


def test_a_repack_is_stamped_with_what_was_kept_under_him(log):
    body = {"lane": "magnus", "why": "frame", "anchor": "who", "seen_frame": "who", "in_view": "who",
            "moved": 3, "cam_moved": False, "hidden": False}
    r = asyncio.run(aio.handle_repack(_Req(body)))
    assert r.status == 200
    (row,) = log("canvas_repack")
    assert {k: row[k] for k in body} == body


def test_the_repack_route_stamps_only_known_names_and_frame_shaped_ids(log):
    assert asyncio.run(aio.handle_repack(_Req({"why": "because"}))).status == 400
    asyncio.run(aio.handle_repack(_Req({"why": "frame", "lane": "x" * 99, "anchor": "<img src=x>",
                                         "seen_frame": "../../etc", "moved": 1e9, "hidden": "yes"})))
    (row,) = log("canvas_repack")
    assert row["lane"] is None and row["anchor"] is None and row["seen_frame"] is None and row["moved"] is None
    assert "hidden" not in row


def test_a_burst_of_repacks_never_spends_the_look_answers_budget(log):
    """A resize burst is capped on its own; the look answers that keep a live page from reading silent still land."""
    body = {"why": "resize", "lane": "magnus", "moved": 2}
    codes = [asyncio.run(aio.handle_repack(_Req(body))).status for _ in range(aio.LOOK_REPORTS_PER_WINDOW + 5)]
    assert codes.count(200) == aio.LOOK_REPORTS_PER_WINDOW and codes[-1] == 429
    look = {"at": 1700000000.5, "kind": "look", "outcome": "framed", "lane": "magnus", "visible": True}
    assert asyncio.run(aio.handle_look_outcome(_Req(look))).status == 200
    assert aio._look_reports and len(aio._look_reports) == 1


def test_a_look_outcome_carries_the_frame_the_page_last_settled_on(log):
    body = {"at": 1700000000.5, "kind": "look", "outcome": "landed", "lane": "magnus", "visible": False,
            "in_view": True, "seen_frame": "who"}
    asyncio.run(aio.handle_look_outcome(_Req(body)))
    (row,) = log("canvas_look_outcome")
    assert row["seen_frame"] == "who"


def test_the_page_reports_a_repack_that_moved_frames_and_says_why():
    from command_bridge.canvas.page import PAGE
    assert "function layout(why)" in PAGE and 'fetch(withSession("/canvas/repack")' in PAGE
    assert "if (shifted) reportRepack(" in PAGE and "seen_frame: seenFrame" in PAGE
    whys = {w for w in aio.REPACK_WHY if f'layout("{w}")' in PAGE}
    assert whys == aio.REPACK_WHY - {"other"}, "every reason the page names is one the route stamps"
