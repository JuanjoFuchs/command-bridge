"""Live canvas events don't wait for a connecting page's whole replay (canvas/aio.py `handle_events`).

Measured 2026-11-10 on a copy of that day's frames: a page connecting is replayed 149 frames, 1.32 MB, and a
look published just after the replay began went out at event 152 of 153, behind all of it: about 5 s at
2 Mbit/s, so over the phone tunnel a `say --show` on a reconnect could land after the first word. Now waiting
events go out between replayed frames, in their own order, and wait only for a frame they need; a live edit
of a frame not yet replayed replaces its older copy.

The publish happens server-side while the replay is being written (a hook on the 3rd frame's serialisation),
so the interleaving is deterministic rather than a race with the socket.
"""
import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas import watcher as watcher_mod

LANE, N = "rp", 12


@pytest.fixture
def board(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(fs.FolderStore, "start", lambda self, snapshot: None)
    monkeypatch.setattr(watcher_mod.Watcher, "start", lambda self: None)
    monkeypatch.setattr(canvas, "_serving", True)
    canvas._states.pop(canvas.default_session(), None)
    st = canvas.state()
    for i in range(N):
        code, body = canvas.apply("/frame", {"id": "f%02d" % i, "kind": "markdown", "content": "# %d old" % i,
                                             "lane": LANE, "file": "f%02d.md" % i})
        assert code == 200, body
    yield st
    canvas._states.pop(canvas.default_session(), None)


def _during_replay(monkeypatch, at_frame: int, publish):
    """Run `publish()` on the server as it serialises the `at_frame`-th replayed frame."""
    real, seen = aio._sse, {"n": 0}

    def sse(event, payload):
        if event == "frame" and payload.get("lane") == LANE:
            seen["n"] += 1
            if seen["n"] == at_frame:
                publish()
        return real(event, payload)
    monkeypatch.setattr(aio, "_sse", sse)


def _events(timeout: float = 1.5) -> list[tuple[str, dict]]:
    async def go():
        app = web.Application()
        aio.setup(app)
        out = []
        async with TestClient(TestServer(app)) as c:
            resp = await c.get("/events")
            event = None
            try:
                while True:
                    line = (await asyncio.wait_for(resp.content.readline(), timeout)).decode().rstrip("\n")
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: ") and event:
                        out.append((event, json.loads(line[6:])))
            except asyncio.TimeoutError:
                pass
            resp.close()
        return out
    return asyncio.run(go())


def _ids(evs, kind):
    return [i for i, (e, p) in enumerate(evs) if e == kind]


def _frame_at(evs, fid):
    return [i for i, (e, p) in enumerate(evs) if e == "frame" and p.get("id") == fid]


def test_a_look_at_a_frame_already_replayed_goes_out_before_the_rest_of_the_replay(board, monkeypatch):
    _during_replay(monkeypatch, 3, lambda: canvas._publish_look(board, "look", {"id": "f00", "all": False,
                                                                                "lane": LANE}))
    evs = _events()
    looks = [i for i, (e, p) in enumerate(evs) if e == "look" and p.get("id") == "f00" and not p.get("replay")]
    last_frame = max(_ids(evs, "frame"))
    assert looks and looks[0] < last_frame, f"the look waited for the whole replay: {looks} vs frame {last_frame}"


def test_a_look_at_a_frame_not_yet_replayed_waits_for_that_frame(board, monkeypatch):
    late = "f%02d" % (N - 1)
    _during_replay(monkeypatch, 3, lambda: canvas._publish_look(board, "look", {"id": late, "all": False,
                                                                                "lane": LANE}))
    evs = _events()
    looks = [i for i, (e, p) in enumerate(evs) if e == "look" and p.get("id") == late and not p.get("replay")]
    assert looks and looks[0] > _frame_at(evs, late)[0]


def test_live_events_keep_their_own_order(board, monkeypatch):
    late = "f%02d" % (N - 1)

    def publish():
        canvas._publish_look(board, "look", {"id": late, "all": False, "lane": LANE})   # must wait for its frame
        canvas._publish(board, "show", {"lane": LANE, "action": "open", "at": 1.0})     # needs nothing, still after
    _during_replay(monkeypatch, 3, publish)
    evs = _events()
    look = [i for i, (e, p) in enumerate(evs) if e == "look" and p.get("id") == late and not p.get("replay")][0]
    show = _ids(evs, "show")[0]
    assert look < show


def test_a_frame_edited_mid_replay_ends_on_its_newest_version(board, monkeypatch):
    late = "f%02d" % (N - 1)

    def publish():
        frame = dict(board.lanes[LANE][late], content="# newest")
        canvas._publish_frame(board, LANE, frame)
    _during_replay(monkeypatch, 3, publish)
    evs = _events()
    versions = [p.get("content") for e, p in evs if e == "frame" and p.get("id") == late]
    assert versions and versions[-1] == "# newest", versions
