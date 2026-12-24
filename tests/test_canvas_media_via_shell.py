"""A frame's video or audio plays through the shell, which holds the speaker grant, not through the canvas, which is refused.

His page said `sound: refused, SecurityError` for a frame's video: the canvas document, two iframes below the shell and
denied the microphone, is refused a named speaker by the browser, so its media played on the system default. A browser
check (one Chromium, three nested same-origin pages) showed the top document's AudioContext takes a grandchild's media
element, carries its signal, and plays on a named output, where the grandchild's own setSinkId is refused. So the
canvas hands each element to the shell (window.cbRouteFrameMedia), which plays it through a context of its own on his
pick, kept across orb on and off. In node with stand-ins: the shell's makeFrameMedia and the canvas's routeMedia, each
as its file has it; no browser, no server.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL = (ROOT / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
PAGE = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src: str, marker: str) -> str:
    """The function at `marker`, from its BODY's brace (after the parameter list, which may hold a `{ ... } = {}`)."""
    start = src.index(marker)
    depth, i = 0, src.index(") {", start) + 2
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _node(js: str):
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


# A stand-in AudioContext that records what it is asked, and media elements with a src and listeners.
STUBS = """
const made = [], applied = [];
class AC { constructor() { this.sources = []; this.state = 'suspended'; this.resumed = 0; made.push(this);
                           this.destination = { name: 'out' }; }
  createMediaElementSource(el) { if (el.taken) { const e = new Error('taken'); e.name = 'InvalidStateError'; throw e; }
    el.taken = true; const ctx = this; const node = { connect(d) { ctx.sources.push([el.name, d.name]); } }; return node; }
  resume() { this.resumed++; this.state = 'running'; return Promise.resolve(); } }
const el = (name, src, crossOrigin) => ({ name, src, currentSrc: src, crossOrigin: crossOrigin || null,
  baseURI: 'http://127.0.0.1:8765/canvas', listeners: {}, addEventListener(t, f) { this.listeners[t] = f; } });
"""


def _frame_media(script: str):
    js = (STUBS + _block(SHELL, "function makeFrameMedia(") + "\n"
          "const fm = makeFrameMedia({ AC, origin: 'http://127.0.0.1:8765', apply: (r) => applied.push(r) });\n"
          + script)
    return _node(js)


@needs_node
def test_the_first_frame_element_makes_one_context_put_on_his_pick_and_plays_through_it():
    got = _frame_media("""
const a = el('a', '/canvas/lane/clip.mp4'), b = el('b', 'http://127.0.0.1:8765/x.webm');
const r1 = fm.route(a), r2 = fm.route(b);
console.log(JSON.stringify({ r1, r2, contexts: made.length, applied, sources: made[0].sources,
                             resumed: made[0].resumed, same: fm.context() === made[0] }));
""")
    assert got["r1"] == {"ok": True} and got["r2"] == {"ok": True}
    assert got["contexts"] == 1 and got["same"]                     # one context for every frame element
    assert got["applied"] == ["frame media"]                        # put on his pick once, through applySink
    assert got["sources"] == [["a", "out"], ["b", "out"]]
    assert got["resumed"] == 1                                      # woken on its first element


@needs_node
def test_the_same_element_is_taken_once():
    got = _frame_media("""
const a = el('a', '/v.mp4'); const r1 = fm.route(a), r2 = fm.route(a);
console.log(JSON.stringify({ r1, r2, sources: made[0].sources.length }));
""")
    assert got == {"r1": {"ok": True}, "r2": {"ok": True, "again": True}, "sources": 1}


@needs_node
def test_a_cross_origin_file_is_never_taken_so_it_never_goes_silent():
    got = _frame_media("""
const out = [fm.route(el('x', 'https://cdn.example/v.mp4')), fm.route(el('y', 'https://cdn.example/v.mp4', 'anonymous')),
             fm.route(el('z', 'blob:http://127.0.0.1:8765/1')), fm.route(el('w', 'data:audio/wav;base64,AA'))];
console.log(JSON.stringify({ out, taken: made.length ? made[0].sources.map((s) => s[0]) : [] }));
""")
    assert got["out"][0] == {"ok": False, "why": "CrossOrigin"}
    assert got["out"][1:] == [{"ok": True}] * 3                    # CORS-enabled, blob and data files are fine
    assert got["taken"] == ["y", "z", "w"]


@needs_node
def test_a_browser_refusal_comes_back_by_its_name_and_no_context_means_not_supported():
    got = _frame_media("""
const a = el('a', '/v.mp4'); a.taken = true;                     // already taken by another source node
const none = makeFrameMedia({ AC: null, origin: 'x', apply() {} });
console.log(JSON.stringify({ r: fm.route(a), none: none.route(el('b', '/v.mp4')) }));
""")
    assert got == {"r": {"ok": False, "why": "InvalidStateError"}, "none": {"ok": False, "why": "NotSupportedError"}}


def test_his_pick_moves_the_frame_media_context_inside_applysink_and_orb_off_never_closes_it():
    apply = _block(SHELL, "async function applySink(")
    assert "frameMedia.context()" in apply and "mctx.setSinkId(sinkWanted)" in apply
    assert "await sinkByLabel()" in apply.split("frameMedia.context()", 1)[1]   # a re-salted id, orb off too
    # the clip half ends early with `break clip`, never `return`, so the frame half always runs
    clip = apply.split("frameMedia.context()", 1)[0]
    assert "break clip" in clip and not re.search(r"\breturn\b", clip)
    stop = _block(SHELL, "async function stop(")
    assert "frameMedia" not in stop and "mctx" not in stop
    assert "window.cbRouteFrameMedia = frameMedia.route;" in SHELL


ROUTE_STUBS = """
const told = []; let topRoute = null;
const window = { get top() { return topRoute ? { cbRouteFrameMedia: topRoute } : window; } };
const mediaSink = { applied: 0, refused: 0, why: "", via: "" };
const SINK_ERRORS = ["AbortError", "InvalidStateError", "NotFoundError", "NotAllowedError", "SecurityError",
                     "NotSupportedError", "TypeError", "CrossOrigin"];
const sinkCalls = [];
function tellSound() { told.push(1); } function sinkPick() { return "picked"; } const plainSink = (v) => v || "";
function retryOnHisNextGesture() {}
const media = () => ({ dataset: {}, sinkId: "", setSinkId(id) { sinkCalls.push(id); return Promise.resolve(); } });
"""


def _route(script: str):
    js = (ROUTE_STUBS + _block(PAGE, "function shellRoute(") + "\n" + _block(PAGE, "function routeMedia(") + "\n"
          + script)
    return _node(js)


@needs_node
def test_with_a_shell_the_canvas_hands_the_element_up_and_never_calls_setsinkid():
    got = _route("""
const handed = []; topRoute = (m) => { handed.push(m); return { ok: true }; };
const m = media(); m.dataset.cbsink = "refused"; m.dataset.cbsinkerr = "SecurityError";
routeMedia(m);
console.log(JSON.stringify({ handed: handed.length, sinkCalls, via: mediaSink.via, cbsink: m.dataset.cbsink || null,
                             told: told.length }));
""")
    assert got == {"handed": 1, "sinkCalls": [], "via": "shell", "cbsink": None, "told": 1}


@needs_node
def test_a_file_the_shell_refuses_is_said_with_its_word():
    got = _route("""
topRoute = () => ({ ok: false, why: "CrossOrigin" }); const m = media(); routeMedia(m);
console.log(JSON.stringify({ sinkCalls, via: mediaSink.via, cbsink: m.dataset.cbsink, err: m.dataset.cbsinkerr }));
""")
    assert got == {"sinkCalls": [], "via": "default", "cbsink": "refused", "err": "CrossOrigin"}


@needs_node
def test_without_a_shell_the_canvas_routes_itself_as_before():
    got = _route("""
topRoute = null; const m = media(); routeMedia(m);
setTimeout(() => console.log(JSON.stringify({ sinkCalls, via: mediaSink.via })), 0);
""")
    assert got == {"sinkCalls": ["picked"], "via": "sinkid"}


def test_the_server_carries_the_new_refusal_word():
    from command_bridge import server
    assert "CrossOrigin" in server.PAGE_SINK_ERRORS
