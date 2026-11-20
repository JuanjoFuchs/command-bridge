"""`/canvas/batch` runs off the event loop, like every other canvas op (mizar, vela 2026-11-18 13:58).

`_apply` ran `canvas.run_batch` on the loop thread. A batch writes frames, and since look-cb-attrs a write waits out a
held file for up to 0.84 s, so one batch against a file the watcher or the archive was reading stalled every other
request and socket on the server for that long, per file. A stand-in run_batch records the thread it ran on.
"""
from __future__ import annotations

import asyncio
import threading

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas


def test_a_batch_runs_on_a_worker_thread_not_the_loop(monkeypatch):
    seen: dict = {}

    def fake_batch(payload, name):
        seen["thread"] = threading.get_ident()
        return [{"ok": True, "n": len(payload)}]
    monkeypatch.setattr(canvas, "run_batch", fake_batch)

    async def go():
        seen["loop"] = threading.get_ident()
        app = web.Application()
        aio.setup(app)
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/canvas/batch", json=[{"op": "point"}])
            return r.status, await r.json()
    status, body = asyncio.run(go())
    assert status == 200 and body["results"] == [{"ok": True, "n": 1}], body
    assert seen["thread"] != seen["loop"], "run_batch ran on the event loop thread"
