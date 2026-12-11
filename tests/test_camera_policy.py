"""No page but the shell can open his camera or his mic (vela 2026-11-18 14:23: "it's a camera in his home").

Once he allows the camera for this origin (the app, or his phone browser), any SAME-ORIGIN document could call
getUserMedia: a canvas frame, an .anim.html that runs script, the UI. Two locks: (1) every response except the shell
document carries `Permissions-Policy: camera=(), microphone=()`, and every iframe we create says `allow` without the
camera or the mic; (2) the app grants the camera only while the shell has said a camera_still is in flight (Kotlin,
JVM-tested in the Android tree). The real-browser proof (an .anim.html's getUserMedia refused) runs in the slot.

An in-process aiohttp app with the real hook and stand-in routes. No server, no browser.
"""
from __future__ import annotations

import asyncio
import inspect
import pathlib
import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import server

WEB = pathlib.Path(server.__file__).parent


def _get(path):
    async def go():
        app = web.Application()
        app.on_response_prepare.append(server._permissions_policy)

        async def ok(_request):
            return web.Response(text="<!doctype html>", content_type="text/html")
        for p in ("/", "/ui", "/canvas", "/canvas/frame/x.anim.html", "/meeting", "/tni/x", "/pair"):
            app.router.add_get(p, ok)
        async with TestClient(TestServer(app)) as c:
            r = await c.get(path)
            return r.headers.get("Permissions-Policy")
    return asyncio.run(go())


@pytest.mark.parametrize("path", ["/ui", "/canvas", "/canvas/frame/x.anim.html", "/meeting", "/tni/x", "/pair"])
def test_every_page_but_the_shell_is_refused_the_camera_and_the_mic(path):
    pol = _get(path) or ""
    assert "camera=()" in pol and "microphone=()" in pol, (path, pol)


def test_the_shell_keeps_them_it_takes_the_mic_and_the_photo():
    pol = _get("/") or ""
    assert "camera=()" not in pol and "microphone=()" not in pol, pol


def test_the_real_app_installs_the_policy():
    assert "app.on_response_prepare.append(_permissions_policy)" in inspect.getsource(server.build_app)


def _iframes():
    found = []
    for f in (WEB / "web" / "shell.html", WEB / "web" / "index.html", WEB / "canvas" / "page.py", WEB / "meeting.py"):
        src = f.read_text(encoding="utf-8")
        # a tag with attributes (a bare `<iframe>` in a comment is prose); meeting.py's spans two string pieces
        flat = src.replace("'\n        '", "")
        found += [(f.name, m.group(0).replace("\\'", "'")) for m in re.finditer(r"<iframe\s[^>]*>", flat)]
        for m in re.finditer(r"(\w+)\s*=\s*document\.createElement\(\"iframe\"\)", src):
            tail = src[m.end():m.end() + 1500]
            found += [(f.name, f"{m.group(1)}.allow=" + ("yes" if re.search(rf"{m.group(1)}\.allow\s*=", tail)
                                                        else "MISSING"))]
    return found


def test_no_iframe_we_make_delegates_the_camera_or_the_mic():
    found = _iframes()
    assert len(found) >= 5, found
    for name, tag in found:
        if tag.startswith("<iframe"):
            assert "allow=" in tag and "camera 'none'" in tag and "microphone 'none'" in tag, (name, tag)
        else:
            assert tag.endswith("yes"), (name, tag)
    for f in (WEB / "web" / "index.html", WEB / "canvas" / "page.py"):
        src = f.read_text(encoding="utf-8")
        for m in re.finditer(r"\.allow\s*=\s*([^;\n]+)", src):
            assert "camera 'none'" in m.group(1) or "NO_MEDIA" in m.group(1), (f.name, m.group(0))


def test_the_shell_tells_the_app_when_a_photo_is_wanted_and_done():
    shell = (WEB / "web" / "shell.html").read_text(encoding="utf-8")
    body = shell[shell.index("async function takeCameraStill"):]
    body = body[:body.index("\n  }\n")]
    assert body.index('nativeCall("cameraWanted"') < body.index("getUserMedia"), "the app opens the gate first"
    assert 'nativeCall("cameraDone"' in body[body.index("finally"):], "and it closes on every way out"
