"""An ANIMATION frame plays live on the canvas (JJ).

    "I don't think we should render to MP4 to render in the canvas. How does a Remotion animation
    play? It's just JavaScript, right? And HTML?"

An agent writes `<id>.anim.html` into its lane folder: one self-contained HTML file that sets
`window.duration` (seconds) and defines `window.seek(t)`, drawing every pixel as a pure function of
`t` (the convention most agent-made animations and HyperFrames use, and the one that also renders to
MP4 by stepping `seek(i / fps)`). The page plays it in a sandboxed iframe, looping, and restarts it
at 0 on `point <id> --look`.

Two halves. The server's, pure: the file is its own frame kind, and the say gate neither waits for nor
refuses on a legibility reading it cannot take. The page's, in a real Chromium against the real canvas
page and SSE route (in-process, ephemeral port): it plays, loops, restarts on `point --look`, runs
sandboxed, and a file that cannot play reports a `render_error`. The time is read off the animation's
OWN rendered text, never from the page's code.
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import urllib.request

import pytest

from command_bridge import browser_low, cli
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

# ---- the server half (pure) -----------------------------------------------------------------------

def test_an_anim_html_file_is_an_animation_frame_whose_id_is_the_stem():
    assert fs.kind_of("intro.anim.html") == ("anim", "intro")
    assert fs.kind_of("board.html") == ("html", "board")          # a plain html frame stays html


def _shown(frame: dict, age_s: float = 0.2) -> dict:
    return {"clients": 1, "shown": {"magnus": {"id": frame["id"], "age_s": age_s}},
            "lanes": {"magnus": [frame]}}


def test_a_just_shown_animation_never_holds_say_for_a_reading():
    # Its text lives in a sandboxed iframe the page cannot measure: a fresh show must not wait for a
    # reading that never comes.
    assert cli._frame_gate(_shown({"id": "intro", "kind": "anim"}), "magnus") is None


def test_a_reading_off_an_animation_never_refuses_say_or_nags():
    small = {"id": "intro", "kind": "anim", "readable": False, "min_font_px": 4.0}
    assert cli._frame_gate(_shown(small), "magnus") is None
    assert cli._canvas_issues(_shown(small), "magnus") == []


def test_an_animation_that_failed_to_load_still_refuses_say():
    out = cli._frame_gate(_shown({"id": "intro", "kind": "anim", "file": "intro.anim.html",
                                  "render_error": "intro.anim.html does not define window.seek(t)"}),
                          "magnus")
    assert out is not None and out["reason"] == "render_error"


# ---- the page half (real browser) -----------------------------------------------------------------

LANE = "_anim"
DURATION = 4.0
ANIM = """<!doctype html>
<html><head><style>
  html, body { margin: 0; height: 100%%; background: #10233a; color: white; font: 64px sans-serif; }
  #t { position: absolute; top: 40%%; }
</style></head>
<body><div id="t">t 0.00</div>
<script>
  window.duration = %s;
  window.seek = (t) => {
    const el = document.getElementById("t");
    el.textContent = "t " + t.toFixed(2);
    el.style.left = (40 + t * 150) + "px";
  };
  let reach = "blocked";
  try { reach = parent.document ? "reached" : "blocked"; } catch (_) {}
  document.body.dataset.reach = reach;
</script></body></html>
""" % DURATION
NO_SEEK = "<!doctype html><html><body><p>no seek here</p><script>window.duration = 3;</script></body></html>"


@pytest.fixture(scope="module")
def base_url():
    from aiohttp import web
    loop = asyncio.new_event_loop()
    started = threading.Event()
    box = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        box["port"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{box['port']}"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


@pytest.fixture
def board(base_url):
    yield from _board(base_url, "intro", ANIM)


def _board(base_url, fid, content):
    pw = pytest.importorskip("playwright.sync_api")
    # The live lane is the shared canvas's and later files read it: put back what was there, whatever happens here
    # (mizar, vela; the same leak as test_canvas_look_served's, main-reds a69f5b9).
    live_before = canvas.state().live
    canvas.set_live(LANE)
    try:
        yield from _board_page(pw, base_url, fid, content)
    finally:
        canvas.state().lanes.pop(LANE, None)
        canvas.set_live(live_before)


def _board_page(pw, base_url, fid, content):
    canvas.apply("/frame", {"id": fid, "kind": "anim", "content": content, "lane": LANE,
                            "file": fid + ".anim.html"})
    with pw.sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(base_url + "/canvas")
        page.wait_for_function("() => document.querySelector('[data-frame=\"%s\"] iframe.anim')" % fid,
                               timeout=20000)
        page.wait_for_timeout(1000)

        def anim_frame():
            return next((f for f in page.frames if f.parent_frame == page.main_frame
                         and f.url.startswith("about:srcdoc")), None)

        def t_now() -> float | None:
            f = anim_frame()
            m = re.search(r"t (\d+\.\d+)", (f.evaluate("() => document.body.innerText") if f else "") or "")
            return float(m.group(1)) if m else None

        def status() -> dict:
            with urllib.request.urlopen(base_url + "/canvas/status?lane=" + LANE, timeout=10) as r:
                return json.loads(r.read())

        yield type("Board", (), {"page": page, "anim_frame": staticmethod(anim_frame),
                                 "t": staticmethod(t_now), "status": staticmethod(status)})
        browser.close()


def test_the_board_puts_the_shared_live_lane_back_even_when_it_skips(monkeypatch, tmp_path):
    """mizar (vela): this file left the shared canvas live on `_anim`, so a later file's check of the
    live lane went red behind it, as test_canvas_look_served did (main-reds a69f5b9). No browser: a playwright whose
    launch fails makes the board skip right after it switched lanes, the path that leaked."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    from playwright.sync_api import Error as PlaywrightError

    class _Chromium:
        def launch(self, **_kw):
            # (Playwright's own error, what a missing browser raises: no_chromium skips on that alone, so a stand-in
            # RuntimeError now fails the test, as any other error around a launch should)
            raise PlaywrightError("Executable doesn't exist")

    class _PW:
        chromium = _Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    fake = type("pw", (), {"sync_playwright": staticmethod(lambda: _PW())})
    monkeypatch.setattr(pytest, "importorskip", lambda name: fake)
    before = canvas.state().live
    gen = _board("http://127.0.0.1:1", "leak-check", "<p>x</p>")
    with pytest.raises(pytest.skip.Exception):
        next(gen)
    assert canvas.state().live == before, canvas.state().live
    assert LANE not in canvas.state().lanes


def test_it_plays_on_its_own(board):
    a = board.t()
    board.page.wait_for_timeout(1000)
    b = board.t()
    assert a is not None and b is not None and (b - a) % DURATION >= 0.5, f"t {a} -> {b} over 1s"


def test_it_loops_over_its_declared_duration(board):
    seen = []
    for _ in range(int(DURATION * 10) + 10):
        seen.append(board.t() or 0.0)
        board.page.wait_for_timeout(100)
    assert max(seen) <= DURATION, f"ran past its duration: {max(seen)}"
    assert any(y < x for x, y in zip(seen, seen[1:], strict=False)), "never wrapped back to the start"


def test_point_look_restarts_it_from_zero(board):
    for _ in range(80):                         # wait until it is well into the loop
        if (board.t() or 0) > 2.5:
            break
        board.page.wait_for_timeout(50)
    before = board.t()
    canvas.apply("/point", {"selector": "intro", "look": True, "lane": LANE})
    board.page.wait_for_timeout(250)
    after = board.t()
    assert before is not None and before > 2.5, f"precondition: not into the loop yet ({before})"
    assert after is not None and after < 0.6, f"t {before} -> {after} 0.25s after point --look"


def test_it_runs_sandboxed_out_of_reach_of_the_canvas_page(board):
    f = board.anim_frame()
    assert f is not None and f.evaluate("() => document.body.dataset.reach") == "blocked"
    assert board.page.evaluate("() => document.querySelector('iframe.anim').getAttribute('sandbox')") \
        == "allow-scripts"


def test_the_say_gate_passes_a_shown_animation(board):
    canvas.apply("/point", {"selector": "intro", "look": True, "lane": LANE})
    board.page.wait_for_timeout(500)
    st = board.status()
    frame = next(f for f in st["lanes"][LANE] if f["id"] == "intro")
    assert frame["kind"] == "anim" and not frame.get("render_error"), frame
    assert cli._frame_gate(st, LANE) is None


def test_a_file_with_no_seek_shows_and_reports_the_error(board):
    canvas.apply("/frame", {"id": "broken", "kind": "anim", "content": NO_SEEK, "lane": LANE,
                            "file": "broken.anim.html"})
    board.page.wait_for_timeout(2000)
    frame = next(f for f in board.status()["lanes"][LANE] if f["id"] == "broken")
    assert "window.seek" in (frame.get("render_error") or ""), frame
    card = board.page.evaluate("() => document.querySelector('[data-frame=\"broken\"] .body').innerText")
    assert "window.seek" in card


# ---- narration sync: named beats (JJ) --------------------------------------------
#
#     "is it possible to point into it? Or to sync your voice to the animation? So that you can explain
#     it to me while it's playing and be synced with it?"
#
# The file names its beats (`window.beats = {name: seconds}`); a `[point:<frame>:<beat>]` mark in a say
# seeks there on the word that carries it and plays only to the next beat, then holds (agent-paced).

PACED = ANIM.replace("window.duration = %s;" % DURATION,
                     "window.duration = %s; window.beats = {queue: 3.0, asr: 3.5};" % DURATION)


@pytest.fixture
def paced(base_url):
    yield from _board(base_url, "flow", PACED)


def test_a_beat_mark_in_a_clip_lands_the_animation_on_its_beat_as_the_word_is_spoken(paced):
    canvas.apply("/point", {"selector": "flow", "look": True, "lane": LANE})   # loop restarts at 0
    # A measured clip whose third word, at 1.0 s, carries the beat mark.
    words = [{"word": "Here", "t": 0.0}, {"word": "it", "t": 0.4}, {"word": "queues", "t": 1.0},
             {"word": "up", "t": 1.3}]
    canvas.apply("/cue", {"text": "Here it [point:flow:queue] queues up", "words": words, "lane": LANE})
    paced.page.wait_for_timeout(500)
    early = paced.t()
    paced.page.wait_for_timeout(700)                 # ~0.2 s after the word
    landed = paced.t()
    assert early is not None and early < 1.0, f"moved before the word was spoken: t={early}"
    # Still looping it would read ~1.2 here; landed, it reads just past the beat.
    assert landed is not None and 3.0 <= landed <= 3.5, f"t={landed} 0.2s after the word; beat is 3.0"


def test_a_narrated_beat_plays_to_the_next_beat_and_holds_there(paced):
    canvas.apply("/point", {"selector": "flow:queue", "lane": LANE})
    paced.page.wait_for_timeout(1500)                # past the 0.5 s segment queue -> asr
    a = paced.t()
    paced.page.wait_for_timeout(600)
    b = paced.t()
    # The next beat sits inside the duration (4.0), so playing on to the end would not hold here.
    assert a == b == 3.5, f"t {a} -> {b}: should hold on the next beat (3.5)"
    card = paced.page.evaluate("() => document.querySelector('[data-frame=\"flow\"]').hasAttribute('data-cb-pointed')")
    assert card, "the frame is not highlighted"


def test_point_look_at_the_frame_resumes_the_loop_after_a_beat(paced):
    canvas.apply("/point", {"selector": "flow:asr", "lane": LANE})
    paced.page.wait_for_timeout(300)
    canvas.apply("/point", {"selector": "flow", "look": True, "lane": LANE})
    paced.page.wait_for_timeout(300)
    a = paced.t()
    paced.page.wait_for_timeout(500)
    b = paced.t()
    assert a is not None and b is not None and a < 1.0 and b > a, f"t {a} -> {b}: not looping from 0"


_RASTER_CATEGORIES = ["disabled-by-default-devtools.timeline", "devtools.timeline", "cc",
                      "disabled-by-default-cc.debug"]


def _repaints_while_playing(page, ms: int = 1500, then=None) -> dict:
    """Count the compositor's RASTER TASKS per layer over `ms` of play, split into the animation's own
    document and every other layer (the camera layer, the card). Read from a Chrome trace and DevTools'
    LayerTree, not the page's code. `then`, if given, runs as the count starts.

    RASTER TASKS, NOT LayerTree.layerPainted (2026-11-12). This machine's Chromium (Playwright 1.62,
    headless shell 1234) stopped emitting layerPainted for any layer, so these tests skipped from 11-10.
    A trace's `RasterTask` events still name their layer (`args.tileData.layerId`), with the same ids
    LayerTree reports, and raster work per layer is how a96d8ec measured the bug on the phone in the
    first place. Measured on the test animation over 1.5 s around point --look: the camera layer ran 24
    raster tasks as shipped and 1670 with the pulse planted back, the animation's own layer ~126-193."""
    cdp = page.context.new_cdp_session(page)
    layers, events, done = {}, [], {"v": False}
    cdp.on("LayerTree.layerTreeDidChange",
           lambda ev: layers.update({str(layer["layerId"]): layer for layer in ev.get("layers") or []}))
    cdp.on("Tracing.dataCollected", lambda ev: events.extend(ev.get("value") or []))
    cdp.on("Tracing.tracingComplete", lambda ev: done.update(v=True))
    cdp.send("LayerTree.enable")
    page.wait_for_timeout(300)
    cdp.send("Tracing.start", {"traceConfig": {"includedCategories": _RASTER_CATEGORIES},
                               "transferMode": "ReportEvents"})
    if then:
        then()
    page.wait_for_timeout(ms)
    cdp.send("Tracing.end")
    for _ in range(100):
        if done["v"]:
            break
        page.wait_for_timeout(100)
    rastered: dict[str, int] = {}
    for ev in events:
        if ev.get("name") != "RasterTask":
            continue
        lid = ((ev.get("args") or {}).get("tileData") or {}).get("layerId")
        if lid is not None:
            rastered[str(lid)] = rastered.get(str(lid), 0) + 1
    out = {"anim": 0, "other": {}}
    for lid, n in rastered.items():
        try:
            why = cdp.send("LayerTree.compositingReasons", {"layerId": lid}).get("compositingReasonIds", [])
        except Exception:  # noqa: BLE001 — a layer gone by now
            why = []
        if "IFrame" in why:
            out["anim"] += n
        else:
            layer = layers.get(lid, {})
            out["other"][f"{lid} {int(layer.get('width', 0))}x{int(layer.get('height', 0))} {why}"] = n
    cdp.detach()
    if not rastered:
        # NO LAYER-TAGGED RASTER WORK AT ALL is not "the board stayed still": it is a browser whose trace
        # doesn't say which layer it rastered. Say so and skip, rather than pass on nothing measured.
        pytest.skip("this browser's trace names no layer on its raster tasks, so repaints can't be counted")
    return out


def test_a_pointed_animation_redraws_only_itself_not_the_board_around_it(board):
    # JJ, on his phone: "whenever this thing is playing on the canvas, it's like the
    # whole thing is re-rendering, and there's this awful flickering." The card `point --look` lights
    # carried an OUTLINE, painted over the in-process iframe's layer, and that made every frame of the
    # animation repaint (and re-raster) the whole card and the whole camera layer, not just the
    # animation: ~30 tiles of each per frame, which a phone's GPU cannot keep up with.
    canvas.apply("/point", {"selector": "intro", "look": True, "lane": LANE})
    board.page.wait_for_timeout(2600)                # past the pointer's two pulses
    assert board.page.evaluate(
        "() => document.querySelector('[data-frame=\"intro\"]').hasAttribute('data-cb-pointed')")
    seen = _repaints_while_playing(board.page)
    # Raster tasks over 1.5 s, measured 3 times on 2026-11-12: the animation 154-156, everything else 0.
    # 30 leaves room for a loaded machine; the outline bug rastered the camera layer on every frame.
    assert seen["anim"] >= 30, f"precondition: the animation is not playing ({seen})"
    assert sum(seen["other"].values()) <= 30, f"the board re-rasters with every frame: {seen}"


def test_pointing_at_an_animation_does_not_repaint_the_board_while_the_pointer_lands(board):
    # JJ, after the ring fix: "whenever an agent points to the graph right now, I see
    # some flickering within the animation for the first few seconds, and then it calms down." The
    # pointer's arrival PULSE (two 1.1 s box-shadow beats on the card) repainted, and re-rasterised, the
    # whole camera layer every frame for its 2.2 s — the first few seconds he saw.
    seen = _repaints_while_playing(
        board.page, then=lambda: canvas.apply("/point", {"selector": "intro", "look": True, "lane": LANE}))
    assert board.page.evaluate(
        "() => document.querySelector('[data-frame=\"intro\"]').hasAttribute('data-cb-pointed')")
    # Raster tasks over 1.5 s, measured 3 times on 2026-11-12: everything but the animation 27 (the camera
    # move's 24 plus an overlap layer's 3); with the pulse planted back the camera layer alone ran 1670.
    assert seen["anim"] >= 30, f"precondition: the animation is not playing ({seen})"
    assert sum(seen["other"].values()) <= 150, f"the board re-rasters while the pointer lands: {seen}"


def test_a_beat_outside_the_duration_reports_the_error(board):
    bad = PACED.replace("asr: 3.5", "asr: 9.0")
    canvas.apply("/frame", {"id": "badbeat", "kind": "anim", "content": bad, "lane": LANE,
                            "file": "badbeat.anim.html"})
    board.page.wait_for_timeout(2000)
    frame = next(f for f in board.status()["lanes"][LANE] if f["id"] == "badbeat")
    assert "beats" in (frame.get("render_error") or "") and "asr" in frame["render_error"], frame
