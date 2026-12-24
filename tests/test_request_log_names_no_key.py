"""What the server writes down never holds a key: its request log, and its start line in the system's journal."""
import asyncio
import inspect
import logging
import os

import pytest
from aiohttp import ClientSession, web

from command_bridge import requestlog, server

KEY = "made-up-key-0123"


@pytest.mark.parametrize("text,want", [
    (f"GET /ws?token={KEY} HTTP/1.1", "GET /ws?token=… HTTP/1.1"),
    (f"/a?session=main&token={KEY}&lane=vela", "/a?session=main&token=…&lane=vela"),
    (f"/a?token={KEY}&token={KEY}", "/a?token=…&token=…"),
    (f"/a?TOKEN={KEY}", "/a?TOKEN=…"),
    (f"/a?new_name={KEY}", "/a?new_name=…"),
    (f"/a?session=/b%3Ftoken%3D{KEY}", "/a?session=…"),
    (f"/a%3Ftoken%3D{KEY} HTTP", "/a%3Ftoken%3D… HTTP"),
    (f"/a%253Ftoken%253D{KEY} HTTP", "/a%253Ftoken%253D… HTTP"),
    (f"/a?x=1;token={KEY}", "/a?x=…;token=…"),
    ("/health", "/health"),
])
def test_only_values_known_to_be_harmless_are_shown(text, want):
    assert requestlog.clean(text) == want


def test_a_real_request_is_logged_without_its_key(caplog):
    async def go():
        app = web.Application()
        app.router.add_get("/ws", lambda _r: web.Response(text="ok"))
        runner = web.AppRunner(app, access_log=requestlog.access_log())
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        async with ClientSession() as http:
            url = f"http://127.0.0.1:{port}/ws?token={KEY}&session=main"
            async with http.get(url, headers={"Referer": url}) as r:
                assert r.status == 200
        await runner.cleanup()
    with caplog.at_level(logging.INFO, logger="aiohttp.access"):
        asyncio.run(go())
    (rec,) = [r for r in caplog.records if r.name == "aiohttp.access"]
    assert rec.getMessage().count("/ws?token=…&session=main") == 2, "the address asked for, and the one it came from"
    assert KEY not in repr(vars(rec)), "nor in the parts beside the line"


@pytest.mark.parametrize("way", ["plain", "home wi-fi"])
def test_both_ways_the_server_listens_use_that_log(monkeypatch, way):
    log, used = logging.getLogger("aiohttp.access"), []
    monkeypatch.setattr(log, "filters", [])                # (one logger for the process: nothing left from another test)

    class Stop(Exception):
        pass

    def listen(*_a, access_log=None, **_k):
        used.append((access_log, list(log.filters)))
        raise Stop
    monkeypatch.setattr(server.web, "run_app" if way == "plain" else "AppRunner", listen)
    with pytest.raises(Stop):
        if way == "plain":
            server._run_plain(web.Application(), "127.0.0.1", 0, None)
        else:
            asyncio.run(server._serve_split(web.Application(), "127.0.0.1", "127.0.0.1", 0, None))
    assert used == [(log, [requestlog._CLEAN])]


@pytest.mark.parametrize("journal", [True, False])
def test_the_start_line_holds_the_key_only_where_nothing_keeps_it(journal):
    lines = requestlog.start_lines("127.0.0.1", 8811, KEY, journal)
    assert len(lines) == 2 and "http://127.0.0.1:8811/" in lines[0]
    assert (KEY in " ".join(lines)) != journal
    assert ("command-bridge status" in lines[1]) == journal


@pytest.mark.parametrize("named,want", [("this file", True), ("another", False), (None, False)])
def test_the_journal_is_known_by_the_stream_itself(monkeypatch, tmp_path, named, want):
    """A program the service started inherits the name; only the stream that is the journal's counts."""
    with open(tmp_path / "out", "w", encoding="utf-8") as out:
        at = os.fstat(out.fileno())
        monkeypatch.delenv("JOURNAL_STREAM", raising=False)
        if named:
            monkeypatch.setenv("JOURNAL_STREAM", f"{at.st_dev}:{at.st_ino + (named == 'another')}")
        assert requestlog.in_journal(out) is want


def test_serve_prints_the_lines_made_for_where_it_prints():
    """`run` is a whole server; read here for the one thing: the address it prints comes from `start_lines`."""
    source = inspect.getsource(server.run)
    assert "requestlog.start_lines(host, port, token, requestlog.in_journal())" in source
    assert "?token={token}" not in source
