"""Every route that tells or changes anything asks for a key, unless a program on this machine asks it directly.

The key is the token, a paired phone's device key, or the cookie a page got when it was opened with the token. A caller
through a front (Tailscale, ngrok) or on the home Wi-Fi is never a direct local one. The routes that answer without a
key are the short list in `REVIEWED` below: a new route that does is red here until it is reviewed and added.

The real app on a loopback port of its own, its startup hooks off, with made-up words in its log and on its canvas.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import re

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import live, pairing, server
from command_bridge.canvas import server as canvas_server
from command_bridge.canvas.folder import FolderStore

TOKEN = "made-up-token"
FRONT = "laptop.tail1234.ts.net"
THROUGH = {"Host": FRONT, "X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}
WORDS = "MADE-UP-WORDS"

REVIEWED = {
    # the bare pages: documents with nothing of his in them, which can do nothing without a key
    ("GET", "/"), ("GET", "/ui"), ("GET", "/canvas"), ("GET", "/pair"), ("GET", "/vendor"),
    ("GET", "/health"),              # "ok", and no more, to anyone who isn't local
    ("GET", "/page/sigs"),           # the signatures of two pages anyone may load
    ("GET", "/tni"),                 # a redirect to /tni/, which asks
    ("POST", "/pair/exchange"),      # its one-time code is the key, with a lockout
}


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", f"https://{FRONT}")
    monkeypatch.setattr(canvas_server, "_states", {})
    (tmp_path / "main.jsonl").write_text(json.dumps(
        {"id": 1, "from": "him", "text": WORDS, "lane": "atlas", "wall": "2026-01-01T00:00:00-05:00"}) + "\n",
        encoding="utf-8")
    server._refusal_last.clear()
    app = server.build_app("main", TOKEN)
    for hooks in (app.on_startup, app.on_shutdown, app.on_cleanup):
        hooks.clear()
    code, _ = canvas_server.apply("/frame", {"lane": "atlas", "id": "f1", "kind": "markdown", "body": WORDS,
                                             "content": WORDS, "title": "t"})
    assert code == 200
    return app


def _go(app, fn, **session):
    async def go():
        async with TestClient(TestServer(app), **session) as c:
            return await fn(c)
    return asyncio.run(go())


async def _ask(c, method, path, headers=None, **kw):
    """(status, the first of the body). A stream is read for a moment, never to an end it doesn't have."""
    if method == "POST" and "json" not in kw:
        kw["json"] = {}
    async with c.request(method, path, headers=headers, allow_redirects=False, **kw) as r:
        got = b""
        try:
            while len(got) < 2_000_000:
                piece = await asyncio.wait_for(r.content.read(65536), 0.4)
                if not piece:
                    break
                got += piece
        except asyncio.TimeoutError:
            pass
        return r.status, got.decode("utf-8", "replace")


def _routes(app):
    out = sorted({(r.method, r.resource.canonical) for r in app.router.routes()
                  if r.resource is not None and r.method != "HEAD"})
    assert len(out) > 60 and ("GET", "/events") in out and ("POST", "/canvas/{op}") in out
    return out


# --- every route --------------------------------------------------------------------------------------------------------

def test_every_route_asks_a_caller_from_elsewhere_for_a_key_but_the_reviewed_ones(app):
    async def fn(c):
        answered, told = set(), []
        for method, path in _routes(app):
            url = "/vendor/MANIFEST.json" if path == "/vendor" else re.sub(r"\{[^}]*\}", "x", path)
            for headers in (THROUGH, {**THROUGH, "Cookie": f"{server.PAGE_COOKIE}=wrong; cb_token={TOKEN}; cb_device=wrong"},
                            {"Host": "127.0.0.1:8765", "X-Forwarded-For": "203.0.113.9"}):     # a front that rewrites it
                status, text = await _ask(c, "POST" if method == "*" else method, url, headers)
                if status != 403 or '"error"' not in text:
                    answered.add((method, path))
                if WORDS in text or TOKEN in text:
                    told.append((method, path))
        return answered, told
    answered, told = _go(app, fn)
    assert answered - REVIEWED == set(), "answers without a key: ask for one, or review it and add it to REVIEWED"
    assert REVIEWED - answered <= {("POST", "/pair/exchange")}, "no longer open: take it off the list"
    assert told == [], "an open route says something of his"


def test_the_refusal_says_what_to_do_and_changes_nothing(app, tmp_path):
    async def fn(c):
        before = (tmp_path / "main.jsonl").read_text(encoding="utf-8")
        got = [await _ask(c, "POST", p, THROUGH, json={"lane": "atlas", "id": "f2", "kind": "markdown", "body": "x",
                                                      "content": "x", "svg": "<svg/>", "strokes": []})
               for p in ("/draw", "/canvas/frame", "/canvas/clear", "/switch", "/reload")]
        return got, before == (tmp_path / "main.jsonl").read_text(encoding="utf-8")
    got, same = _go(app, fn)
    for status, text in got:
        body = json.loads(text)
        assert (status, body["code"]) == (403, "key_required") and "?token=" in body["remedy"]
    assert same and set(canvas_server.state().lanes["atlas"]) == {"f1"}


# --- each of his ways in still works ------------------------------------------------------------------------------------

READS = ["/meeting", "/events", "/canvas/status", "/canvas/last-look"]
PAGE_READS = ["/meeting", "/events", "/canvas/last-look"]        # what a page asks for with no token in it


def test_a_program_or_page_on_this_laptop_needs_no_key(app):
    async def fn(c):
        return {p: await _ask(c, "GET", p) for p in READS}, await _ask(c, "POST", "/switch", json={"lane": "atlas"})
    reads, switch = _go(app, fn)
    assert {s for s, _ in reads.values()} == {200} and switch[0] == 200
    assert WORDS in reads["/meeting"][1] and WORDS in reads["/events"][1]


@pytest.mark.parametrize("how", ["header", "cookie"])
def test_the_paired_phone_app_by_its_device_key(app, monkeypatch, how):
    """The app's own calls carry the key in a header, its web page in a cookie, on every request (app 0.9.6 on)."""
    monkeypatch.setattr(pairing, "device_ok", lambda session, key: key == "phone-key")
    key = {pairing.DEVICE_HEADER: "phone-key"} if how == "header" else {"Cookie": f"{pairing.DEVICE_COOKIE}=phone-key"}
    ours = {**THROUGH, **key, "Origin": f"https://{FRONT}"}

    async def fn(c):
        reads = [(await _ask(c, "GET", p, {**THROUGH, **key}))[0] for p in READS]
        draw = await _ask(c, "POST", "/draw", ours, json={"lane": "atlas", "svg": "<svg/>", "strokes": []})
        switch = await _ask(c, "POST", "/switch", ours, json={"lane": "atlas"})
        async with c.ws_connect("/ws", headers={**THROUGH, **key}) as ws:
            first = await asyncio.wait_for(ws.receive_json(), 5)
        return reads, draw[0], switch[0], first["type"]
    assert _go(app, fn) == ([200] * 4, 200, 200, "ready")


def _cookie(headers) -> str:
    """The key cookie a response sets, its whole line, or ''."""
    return next((v for v in headers.getall("Set-Cookie", []) if v.startswith(server.PAGE_COOKIE + "=")), "")


@pytest.mark.parametrize("path", ["/", "/ui", "/canvas", "/meeting", "/pair", "/events"])
def test_a_page_opened_through_a_front_with_the_token_gets_the_cookie_that_carries_the_rest(app, path):
    async def fn(c):
        async with c.get(f"{path}?token={TOKEN}", headers=THROUGH) as r:
            line = _cookie(r.headers)
        jar = {**THROUGH, "Cookie": line.split(";")[0], "Origin": f"https://{FRONT}"}
        reads = [(await _ask(c, "GET", p, jar))[0] for p in PAGE_READS]
        return line, reads, (await _ask(c, "POST", "/switch", jar, json={"lane": "atlas"}))[0]
    line, reads, switch = _go(app, fn)
    low = line.lower()
    assert "httponly" in low and "samesite=strict" in low and "secure" in low and "path=/" in low
    assert reads == [200] * 3 and switch == 200


def test_a_tab_already_open_gets_the_cookie_as_its_voice_socket_reconnects(app):
    async def fn(c):
        async with c.ws_connect(f"/ws?token={TOKEN}", headers={**THROUGH, "Origin": f"https://{FRONT}"}) as ws:
            line = _cookie(ws._response.headers)
        return (await _ask(c, "GET", "/events", {**THROUGH, "Cookie": line.split(";")[0]}))[0]
    assert _go(app, fn) == 200


def test_the_cookie_is_not_the_token_and_opens_the_pages_own_calls_only(app):
    """It opens what an open page asks for, and nothing that speaks, listens, briefs, pairs or stops."""
    async def fn(c):
        jar = {**THROUGH, "Cookie": f"{server.PAGE_COOKIE}={app['page_key']}"}
        opened = set()
        for method, path in _routes(app):
            url = re.sub(r"\{[^}]*\}", "x", path)
            status, _ = await _ask(c, "POST" if method == "*" else method, url, jar)
            if status != 403:
                opened.add((method, path))
        rest = [(await _ask(c, "POST", f"/canvas/{op}", jar))[0] for op in ("frame", "clear", "remove", "batch", "look")]
        try:
            async with c.ws_connect("/ws", headers=jar):
                ws = 101
        except aiohttp.WSServerHandshakeError as exc:
            ws = exc.status
        return opened, rest, ws
    opened, rest, ws = _go(app, fn)
    assert app["page_key"] != TOKEN and TOKEN not in app["page_key"] and len(app["page_key"]) >= 32
    assert opened - REVIEWED == {
        ("GET", "/events"), ("GET", "/meeting"), ("GET", "/canvas/last-look"), ("GET", "/canvas/file/{lane}/{name}"),
        ("GET", "/canvas/live/{lane}/{frame}/{path}"), ("POST", "/switch"), ("POST", "/draw"), ("POST", "/placed"),
        ("POST", "/rendered"), ("POST", "/inspected"), ("POST", "/page/seen"), ("POST", "/canvas/repack"),
        ("POST", "/canvas/look-outcome"), ("POST", "/canvas/page-trouble")}
    assert rest == [403] * 5 and ws == 403


def test_the_cookie_dies_with_the_server(app):
    old = app["page_key"]
    again = server.build_app("main", TOKEN)
    for hooks in (again.on_startup, again.on_shutdown, again.on_cleanup):
        hooks.clear()
    assert _go(again, lambda c: _ask(c, "GET", "/events", {**THROUGH, "Cookie": f"{server.PAGE_COOKIE}={old}"}))[0] == 403


def test_a_wrong_token_gets_no_cookie_and_a_local_page_needs_none(app):
    async def fn(c):
        got = []
        for url, headers in ((f"/?token={TOKEN}x", THROUGH), ("/", THROUGH), (f"/?token={TOKEN}", {})):
            async with c.get(url, headers=headers) as r:
                got.append(_cookie(r.headers))
        return got
    assert _go(app, fn) == ["", "", ""]


def test_over_plain_http_the_cookie_is_not_marked_secure(app):
    """A browser never sends a Secure cookie back over http, which would shut that page out."""
    async def fn(c):
        async with c.get(f"/?token={TOKEN}", headers={"Host": FRONT, "X-Forwarded-For": "203.0.113.9"}) as r:
            return _cookie(r.headers).lower()
    line = _go(app, fn)
    assert line and "secure" not in line


def test_a_request_with_the_cookie_still_answers_to_the_origin_rule(app):
    async def fn(c):
        jar = {**THROUGH, "Cookie": f"{server.PAGE_COOKIE}={app['page_key']}", "Origin": "https://other.example"}
        post = await _ask(c, "POST", "/switch", jar, json={"lane": "atlas"})
        try:
            async with c.ws_connect("/ws", headers=jar):
                ws = 101
        except aiohttp.WSServerHandshakeError as exc:
            ws = exc.status
        return post[0], json.loads(post[1])["code"], ws
    assert _go(app, fn) == (403, "bad_origin", 403)


def test_a_live_frames_own_files_open_by_the_key_in_their_path(app, tmp_path):
    """Its sandboxed page can send no cookie, through a front as on the home Wi-Fi."""
    key = live.frame_key(TOKEN, "main", "atlas", "chart")

    async def fn(c):
        good = await _ask(c, "GET", f"/canvas/live/atlas/chart/~{key}/layout.js", THROUGH)
        bad = await _ask(c, "GET", f"/canvas/live/atlas/chart/~{'0' * len(key)}/layout.js", THROUGH)
        other = await _ask(c, "GET", f"/canvas/live/atlas/other/~{key}/layout.js", THROUGH)
        return [("key_required" in t, s) for s, t in (good, bad, other)]
    good, bad, other = _go(app, fn)
    assert good == (False, 404), "past the gate: there is no such file here"
    assert bad == other == (True, 403)


def test_a_picture_in_a_frame_opens_by_what_the_page_already_carries(app, tmp_path):
    """An ordinary frame is part of the page, so its pictures and videos are asked for with the page's cookie, or with
    the phone page's own. A live frame loads the files beside it, by the key in their path."""
    canvas_server.state("main").store = FolderStore(tmp_path / "canvas")
    folder = canvas_server.state("main").store.lane_dir("atlas")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "p.png").write_bytes(b"picture")
    code, _ = app["state"].pairing.mint()
    device = app["state"].pairing.exchange(code, "pixel")[1]["device_key"]

    async def fn(c):
        out = []
        for cookie in (f"{server.PAGE_COOKIE}={app['page_key']}", f"{pairing.DEVICE_COOKIE}={device}", "x=y"):
            out.append((await _ask(c, "GET", "/canvas/file/atlas/p.png", {**THROUGH, "Cookie": cookie}))[0])
        ranged = {**THROUGH, "Cookie": f"{server.PAGE_COOKIE}={app['page_key']}", "Range": "bytes=0-2"}
        return out, (await _ask(c, "GET", "/canvas/file/atlas/p.png", ranged))
    assert _go(app, fn) == ([200, 200, 403], (206, "pic"))


def test_an_animated_frame_needs_no_key_of_its_own():
    """It goes into the page whole (srcdoc), pictures inlined, and its libraries are open."""
    page = canvas_server.render()
    assert "frame.srcdoc" in page
    assert server._keyless("GET", "/vendor/x/y.js") and not server._keyless("GET", "/vendor/../events")


def test_the_colony_tab_asks_for_itself(app):
    async def fn(c):
        return [await _ask(c, "GET", "/tni/", h) for h in (THROUGH, None)]
    assert [(s, json.loads(t)["code"]) for s, t in _go(app, fn)] == [(403, "tni_auth")] * 2


def test_a_refusal_is_in_the_log(app, monkeypatch):
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda *a, **k: stamps.append((a[1], k)))
    _go(app, lambda c: _ask(c, "GET", "/events", THROUGH))
    stage, kw = next(s for s in stamps if s[0] == "key_refused")
    assert kw["path"] == "/events" and TOKEN not in json.dumps(kw)


# --- the pages come back ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("page", ["shell.html", "index.html"])
def test_a_page_whose_feed_was_refused_asks_again(page):
    """A browser never retries an EventSource that was refused: readyState is CLOSED for good. The page does."""
    text = (pathlib.Path(server.__file__).parent / "web" / page).read_text(encoding="utf-8")
    assert re.search(r"readyState === 2\b[^\n]*setTimeout", text), page
