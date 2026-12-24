"""An animated or live frame that names a file by its address on the server is warned about, and never refused.

A picture goes inside the frame, or beside a live frame's page. `status` says so on the frame and `say` in its
`canvas_check`; an ordinary frame, whose pictures the page itself loads, is left alone.
"""
import asyncio
import json
import types

import pytest
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import cli, server
from command_bridge.canvas import folder
from command_bridge.canvas import server as canvas_server

ADDRESS = '<img src="/canvas/file/atlas/p.png">'


@pytest.mark.parametrize("kind, content, warned", [
    ("anim", ADDRESS, True), ("anim", '<img src="data:image/png;base64,AA">', False),
    ("html", ADDRESS, False), ("markdown", "![x](/canvas/file/atlas/p.png)", False),
    ("live", json.dumps({"src": "/canvas/live/atlas/b/index.html", "data": {}}), False),
    ("live", json.dumps({"src": "/canvas/live/atlas/b/index.html", "data": {"pic": "/canvas/file/atlas/p.png"}}), True)])
def test_only_a_sandboxed_frame_that_names_the_servers_address(kind, content, warned):
    assert bool(folder.server_picture(content, kind)) is warned


def test_a_live_frames_own_files_are_read_and_read_again_when_they_change(tmp_path):
    page = tmp_path / "board.live" / "index.html"
    page.parent.mkdir()
    page.write_text('<img src="p.png">')
    assert folder.server_picture("{}", "live", page.parent) is None
    page.write_text(ADDRESS)
    assert "frame's folder" in str(folder.server_picture("{}", "live", page.parent))


def test_status_and_say_carry_it_and_the_say_still_speaks(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(canvas_server, "_states", {})
    app = server.build_app("main", "t" * 32)
    for hooks in (app.on_startup, app.on_shutdown, app.on_cleanup):
        hooks.clear()
    canvas_server.state("main").store = folder.FolderStore(tmp_path / "canvas")
    lane = canvas_server.state("main").store.lane_dir("atlas")
    (lane / "board.live").mkdir(parents=True)
    (lane / "board.live" / "index.html").write_text(ADDRESS)
    for fid, kind, file, content in (("a", "anim", "a.anim.html", ADDRESS), ("board", "live", "board.live", "{}")):
        canvas_server.state("main").lanes.setdefault("atlas", {})[fid] = {
            "id": fid, "kind": kind, "file": file, "content": content, "title": ""}

    async def go():
        async with TestClient(TestServer(app)) as c:
            return await (await c.get("/canvas/status")).json()
    status = asyncio.run(go())
    monkeypatch.setattr(cli, "_request", lambda s, path, p=None: status)
    out = cli._attach_canvas_check(types.SimpleNamespace(session="main", lane="atlas"), {})
    assert {c["id"] for c in out["canvas_check"]} == {"a", "board"}
    assert all(c["problem"].startswith("server_picture: ") for c in out["canvas_check"])
    status["shown"] = {"atlas": {"id": "a", "age_s": 1}}
    assert cli._frame_gate(status, "atlas") is None
