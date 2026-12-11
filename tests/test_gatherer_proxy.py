"""`GET /fleet/gatherer`: the `sunflower ²` tab's feed, the gatherer's `/entities` through this server.

Real `build_app` on a real socket in front of a stub gatherer on a real socket, as `test_tni_proxy.py` does for
`/tni/`. The gatherer lists file names from private repos and the loopback listener is what every tunnel arrives
on, so the gate is held first: without the token nothing reaches the gatherer at all. The route reads the board's own
document (fleet._gatherer_doc), so the board's real fetch is put back here in place of conftest's stand-in.
"""
import asyncio
import json
import os
import re
import socket
import time
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import config, fleet, gatherer_board, server

TOKEN = "probe-token"
REAL_FETCH = gatherer_board.fetch_entities        # at import, before any test's monkeypatch
RECORDED = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "gatherer-entities.json"),
                          encoding="utf-8"))
TIME_KEYS = ("t", "since", "started", "ended", "last_in_t", "last_out_t")   # every epoch the recording holds


def _as_of(doc: Any, shift: float) -> Any:
    """The recorded document moved `shift` seconds later, every epoch in it. The route reads it on the real
    clock (`page_payload` drops files older than its 24 h window), so the recording as made had
    aged out of its own test and every file vanished (the StopIteration in the full suite)."""
    if isinstance(doc, dict):
        return {k: (v + shift if k in TIME_KEYS and isinstance(v, (int, float)) and v > 1e9 else _as_of(v, shift))
                for k, v in doc.items()}
    if isinstance(doc, list):
        return [_as_of(v, shift) for v in doc]
    return doc


DOC = _as_of(RECORDED, time.time() - RECORDED["t"])   # a document the gatherer just made


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run(body, monkeypatch, tmp_path, upstream_handler=None):
    """`body(client, seen)` against the real app; `upstream_handler` None = the gatherer is down."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_REGISTRY", str(tmp_path / "panes"))
    monkeypatch.setattr(gatherer_board, "fetch_entities", REAL_FETCH)
    seen: list = []

    async def entities(request):
        seen.append({"path": request.raw_path, "headers": dict(request.headers)})
        return web.json_response(DOC)

    async def go():
        upstream = None
        if upstream_handler is not None:
            up = web.Application()
            up.router.add_route("*", "/{tail:.*}", upstream_handler if callable(upstream_handler) else entities)
            upstream = TestServer(up)
            await upstream.start_server()
            monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", str(upstream.make_url("/")))
        else:
            monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", f"http://127.0.0.1:{_closed_port()}")
        client = TestClient(TestServer(server.build_app("t", token=TOKEN)), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await client.start_server()
        try:
            await body(client, seen)
        finally:
            await client.close()
            if upstream:
                await upstream.close()

    asyncio.run(go())


def test_without_the_token_nothing_reaches_the_gatherer(monkeypatch, tmp_path):
    async def body(client, seen):
        for path in ("/fleet/gatherer", "/fleet/gatherer?token=wrong"):
            r = await client.get(path)
            assert r.status == 403 and (await r.json())["code"] == "gatherer_auth"
        assert seen == []
    _run(body, monkeypatch, tmp_path, upstream_handler=True)


def test_the_colony_cookie_does_not_open_it(monkeypatch, tmp_path):
    """`cb_tni` is read only under /tni/; it must not stand in for the token here."""
    async def body(client, seen):
        client.session.cookie_jar.update_cookies({server.TNI_TOKEN_COOKIE: TOKEN})
        assert (await client.get("/fleet/gatherer")).status == 403
        assert seen == []
    _run(body, monkeypatch, tmp_path, upstream_handler=True)


def test_with_the_token_the_page_gets_lanes_and_the_token_stays_here(monkeypatch, tmp_path):
    async def body(client, seen):
        r = await client.get(f"/fleet/gatherer?token={TOKEN}&session=main")
        assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
        p = await r.json()
        assert p["source"] == "gatherer" and p["gatherer"]["seq"] == DOC["seq"]
        assert set(p["lanes"]) == {"vela", "magnus"}            # no registry here: the log's names stand in
        f = next(iter(p["lanes"]["vela"]["files"].values()))
        assert {"repo", "in_repo", "dirty"} <= set(f)           # git annotated, as the sunflower's are
        # fixed targets, nothing of the query: `/entities`, and `/events` for the lines between agents (the follower),
        # whose only query is the replay's `since`, a number the server computes
        paths = [s["path"] for s in seen]
        assert "/entities" in paths
        assert all(p in ("/entities", "/events") or re.fullmatch(r"/events\?since=\d+", p) for p in paths), paths
        assert TOKEN not in json.dumps(seen)
        r = await client.get("/fleet/gatherer", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status == 200
    _run(body, monkeypatch, tmp_path, upstream_handler=True)


def test_down_a_quick_503_with_the_remedy(monkeypatch, tmp_path):
    async def body(client, seen):
        t0 = time.monotonic()
        r = await client.get(f"/fleet/gatherer?token={TOKEN}")
        assert r.status == 503 and time.monotonic() - t0 < config.TNI_CONNECT_TIMEOUT_S + 1.0
        p = await r.json()
        assert p["code"] == "gatherer_down" and p["remedy"]
        assert p["error"] == "isn't answering"                  # plain words on the page, not aiohttp's socket text
    _run(body, monkeypatch, tmp_path)


def test_a_hung_gatherer_cannot_hold_the_server(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "GATHERER_TIMEOUT_S", 0.5)

    async def hang(request):
        await asyncio.sleep(3)
        return web.json_response(DOC)

    async def body(client, seen):
        slow = asyncio.create_task(client.get(f"/fleet/gatherer?token={TOKEN}"))
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        assert (await client.get("/health")).status == 200
        assert time.monotonic() - t0 < 0.3
        assert (await slow).status == 503
    _run(body, monkeypatch, tmp_path, upstream_handler=hang)


def test_an_error_answer_is_not_drawn(monkeypatch, tmp_path):
    async def broken(request):
        return web.Response(status=500, text="boom")

    async def body(client, seen):
        r = await client.get(f"/fleet/gatherer?token={TOKEN}")
        assert r.status == 503 and (await r.json())["code"] == "gatherer_down"
    _run(body, monkeypatch, tmp_path, upstream_handler=broken)


def test_the_tab_reads_the_boards_document_and_never_fetches_its_own(monkeypatch, tmp_path):
    """Polled every 2 s, the tab used to fetch and parse the whole document on each poll, beside the board's push doing
    the same. Now three quick polls cost the board's one fetch, and none of the route's own."""
    fetched: list = []

    def counting(timeout=None, held=None):
        fetched.append(1)
        return REAL_FETCH(timeout=timeout, held=held)

    async def body(client, seen):
        monkeypatch.setattr(gatherer_board, "fetch_entities", counting)
        for _ in range(3):
            r = await client.get(f"/fleet/gatherer?token={TOKEN}")
            assert r.status == 200 and (await r.json())["gatherer"]["seq"] == DOC["seq"]
        end = time.monotonic() + 3
        while fleet._GDOC["inflight"] and time.monotonic() < end:
            await asyncio.sleep(0.05)
        assert len(fetched) == 1, fetched
        # the board's fetches, by the name it sends (the message follower asks for the document once, on its own)
        board = [s for s in seen if s["path"] == "/entities"
                 and s["headers"].get("User-Agent") == gatherer_board.BOARD_FETCH_AGENT]
        assert len(board) == 1, "one board fetch reached the gatherer"
        assert [s["path"] for s in seen].count("/entities") <= 2, "and no fetch of the route's own beside the follower's"
    _run(body, monkeypatch, tmp_path, upstream_handler=True)


def test_the_setting_is_registered_with_a_default(monkeypatch):
    assert "COMMAND_BRIDGE_GATHERER_URL" in {s["key"] for s in config.SETTINGS}
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", "http://127.0.0.1:9/")
    assert config.gatherer_url() == "http://127.0.0.1:9"
