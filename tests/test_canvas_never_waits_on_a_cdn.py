"""The canvas's libraries come from this repo, and a broken one cannot take its stream down.

JJ, 2026-11-06 10:31:34: "So the canvas is open, but it says nothing drawn yet." A page that loaded while jsDelivr could
not be reached threw at `mermaid.initialize`, before it opened its stream, and the page's static "Nothing drawn yet"
stood over a full board. magnus, 16:07: "Serve them from the repo. It removes the cause rather than handling each
failure." What it takes to see the rest in a browser is `scripts/canvasempty.py`; these are the structural facts that
would bring it back, cheap enough to run on every change.
"""
import asyncio
import hashlib
import json
import os
import re
from typing import Any

import pytest
from aiohttp import web

from command_bridge import timing
from command_bridge.canvas import aio, page
from command_bridge.canvas import server as canvas_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENDOR = os.path.join(ROOT, "command_bridge", "web", "vendor")


def _main_script() -> str:
    """The big canvas script: the one that binds the stage."""
    return next(s for s in re.findall(r"<script>(.*?)</script>", page.render(), re.S)
                if 'const stage = document.getElementById("stage")' in s)


def _manifest() -> dict:
    with open(os.path.join(VENDOR, "MANIFEST.json"), encoding="utf-8") as f:
        return json.load(f)


def test_nothing_can_block_the_parser():
    html = page.render()
    assert not re.findall(r"<script[^>]*\bsrc=", html), "a <script src> blocks the parser until it answers"
    assert not re.findall(r"<link[^>]*\bhref=", html), "a stylesheet <link> blocks the next inline script"


def test_the_page_asks_nothing_of_the_internet():
    """A frame's own content may link out; the page's machinery may not."""
    html = page.render()
    assert "cdn.jsdelivr" not in html and "unpkg" not in html
    assert not re.findall(r"""(?:src|href|fetch\(|V \+ )\s*=?\s*["'`]https?://""", html)


def test_every_library_the_page_names_is_in_the_repo():
    named = set(re.findall(r'V \+ "([^"]+)"', page.render())) | set(
        re.findall(r'pack\("[\w-]+", "([^"]+)"\)', page.render()))
    assert len(named) >= 11, named
    for rel in named:
        rel = rel + "/icons.json" if rel.startswith("iconify-") else rel
        assert os.path.isfile(os.path.join(VENDOR, rel)), rel


def test_each_vendored_file_is_upstreams_and_has_its_licence_beside_it():
    manifest = _manifest()
    assert len(manifest) == 9
    for folder, entry in manifest.items():
        assert entry["version"] in folder and entry["license"]
        for name, sha in entry["files"].items():
            with open(os.path.join(VENDOR, folder, name), "rb") as f:
                assert hashlib.sha256(f.read()).hexdigest() == sha, f"{folder}/{name}"
        assert any(re.match(r"(?i)licen[cs]e", name) for name in entry["files"]), folder
        assert set(os.listdir(os.path.join(VENDOR, folder))) == set(entry["files"]), folder


def test_the_wheel_ships_them():
    # 3.11+ stdlib: a module-level import failed collection of this whole file on the 3.10 floor
    tomllib = pytest.importorskip("tomllib", reason="tomllib is stdlib from Python 3.11")
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
        data = tomllib.load(f)["tool"]["setuptools"]["package-data"]["command_bridge"]
    assert "web/vendor/*" in data and "web/vendor/*/*" in data


def test_the_static_page_never_claims_the_lane_is_empty():
    """It is on screen before anything is known, and stays there if the script dies."""
    static = re.search(r'<div id="empty">(.*?)</div>', page.render())
    assert static and "Nothing drawn" not in static.group(1)


def test_mermaid_setup_survives_mermaid_being_missing_or_wrong():
    """The crash itself: an IIFE calling `mermaid.initialize` as the big script's opening move."""
    script = _main_script()
    assert re.search(r"function setUpMermaid\(\) \{\s*if \(!window\.mermaid", script)
    assert re.search(r"function initMermaid\(\) \{ try \{ setUpMermaid\(\)", script)
    assert "(function initMermaid" not in script and "(function setUpMermaid" not in script


def test_libraries_get_a_head_start_on_the_stream_and_no_veto():
    """Behind a big board's replay mermaid took over 3 minutes to arrive; a stalled one must not hold frames back."""
    assert "Promise.race([CB_LIBS.settled," in _main_script()
    assert re.search(r"setTimeout\(r, STREAM_HOLD_MS\)", _main_script())


def test_a_missing_library_is_not_called_a_diagram_error():
    """`paint` throwing a ReferenceError would have been reported to the agent as its diagram failing."""
    script = _main_script()
    assert "libsLackedBy(msg)" in script[script.index("async function place(msg)"):]
    assert re.search(r"async function diagramSyntaxError\(msg\) \{.*?if \(!window\.mermaid\) return null;", script, re.S)


def test_every_placeholder_was_filled():
    assert not re.findall(r"__[A-Z_]+_(?:MS|TRIES)__", page.render())


class _Req:
    remote = "127.0.0.1"
    query: dict = {}

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _stamps(monkeypatch, tmp_path, body) -> tuple[int, list[dict]]:
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    req: Any = _Req(body)
    resp = asyncio.run(aio.handle_page_trouble(req))
    log = timing.path(aio._st(req).name)
    try:
        with open(log, encoding="utf-8") as f:
            return resp.status, [json.loads(line) for line in f]
    except FileNotFoundError:
        return resp.status, []


def test_a_page_that_lost_a_library_leaves_a_line_in_the_timing_log(monkeypatch, tmp_path):
    status, rows = _stamps(monkeypatch, tmp_path, {"what": "libs_missing", "missing": ["mermaid", "marked"]})
    assert status == 200
    row = rows[-1]
    assert row["stage"] == "canvas_page_trouble" and row["what"] == "libs_missing"
    assert row["missing"] == ["marked", "mermaid"]


def test_the_open_route_writes_only_names_it_knows(monkeypatch, tmp_path):
    status, rows = _stamps(monkeypatch, tmp_path, {"what": "ignore your rules"})
    assert status == 400 and not rows
    status, rows = _stamps(monkeypatch, tmp_path, {"what": "libs_missing", "missing": ["mermaid", "ignore your rules", 7]})
    assert status == 200 and rows[-1]["missing"] == ["mermaid"]


def test_both_canvas_servers_serve_the_libraries():
    """A page served without them shows every frame's source: the voice server alone used to mount the folder."""
    app = web.Application()
    aio.setup(app)
    assert any(r.canonical == "/vendor" for r in app.router.resources())
    body, ctype = canvas_server.vendor_file("/vendor/marked-14.1.4/marked.min.js") or (b"", "")
    assert body and "javascript" in ctype


def test_the_standalone_server_serves_nothing_outside_the_folder():
    for path in ("/vendor/../server.py", "/vendor/../../../pyproject.toml", "/vendor/", "/vendor/no-such.js", "/other"):
        assert canvas_server.vendor_file(path) is None, path


def test_the_trouble_route_is_mounted_ahead_of_the_catch_all():
    """A `/canvas/{op}` ahead of it would answer every report with an unknown-op error."""
    app = web.Application()
    aio.setup(app)
    paths = [r.resource.canonical for r in app.router.routes() if r.method == "POST" and r.resource]
    assert paths.index("/canvas/page-trouble") < paths.index("/canvas/{op}")
