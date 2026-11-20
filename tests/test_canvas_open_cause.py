"""Every time the canvas opens, the timing log says why.

JJ 2026-11-19 12:06:47: "I saw that you were showing me this frame, but you didn't speak. Why?" magnus 12:06:53: "it
should not have opened." The server had sent no look between 12:00:27 and 12:06:53, and nothing recorded what opened
his canvas, so the cause could not be read back (vela 13:38: yes to stamping every open with its cause). Each place
the page opens it names a cause; the page's view report carries it; the server stamps `canvas_opened` (and his
closes, `canvas_closed`). Light: the server's stamp helper and the page's call sites, no server, no browser.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")


def test_the_server_stamps_an_open_with_its_cause_and_his_close(monkeypatch):
    from command_bridge import server
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **f: got.append((stage, f)))
    server._canvas_view_stamps("main", "page-1", {"opened": "replay", "lane": "magnus", "frame": None})
    server._canvas_view_stamps("main", "page-1", {"closed": True, "lane": "magnus"})
    server._canvas_view_stamps("main", "page-1", {"opened": "made-up", "lane": "magnus"})
    server._canvas_view_stamps("main", "page-1", {"lane": "magnus", "open": True})
    assert got == [("canvas_opened", {"lane": "magnus", "why": "replay", "page": "page-1"}),
                   ("canvas_closed", {"lane": "magnus", "why": "his", "page": "page-1"}),
                   ("canvas_opened", {"lane": "magnus", "why": "unknown", "page": "page-1"})]


def test_every_place_the_page_opens_the_canvas_names_why():
    calls = re.findall(r"openCanvas\(([^)]*)\)", INDEX)
    sites = [c for c in calls if not c.startswith("name, byAgent")]          # the definition itself
    assert sites, "no openCanvas calls found"
    for c in sites:
        assert re.search(r',\s*"(look|clip|clip_marks|agent|tap|key)"|,\s*why\b|,\s*d\.replay', c), c


def test_open_reports_its_cause_and_the_restore_after_a_reload_does_too():
    start = INDEX.index("function openCanvas(")
    fn = INDEX[start:INDEX.index("\n  }\n", start)]
    assert "reportCanvasOpened(name, why" in fn
    key = INDEX.index("const CANVAS_OPEN_KEY")
    restore = INDEX[key:INDEX.index("} catch (_) {}", key)]
    assert 'reportCanvasOpened(was, "restore")' in restore


def test_a_replayed_look_is_named_a_replay():
    listener = INDEX[INDEX.index('window.addEventListener("cb-canvas-event"'):]
    listener = listener[:listener.index("\n  });")]
    assert 'autoCanvasOnLook(d.lane, d.replay ? "replay" : "look")' in listener


def test_his_key_and_his_tap_are_told_apart():
    assert 'toggleCanvasFor(liveLane, "key")' in INDEX
