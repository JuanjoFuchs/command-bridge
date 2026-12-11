"""The canvas plays video and audio: a frame's <video>/<audio> files are served from its lane folder.

JJ: "let's add to the backlog the ability to play videos. We used to have that."
dexter's `reel-music.html` frame had three <video> players and none loaded: `GET /canvas/file/<lane>/<name>`
served only image types, so an .mp4 404'd; a relative src resolved against the page, not the lane
folder; and a frame copied to another lane pointed at files left behind in the source lane.

The route and the browser run against a real aiohttp app with the real canvas routes on a free port
(as test_canvas_skyline.py does), the page in real Chromium. The copy runs through `cli.main`.
"""
from __future__ import annotations

import asyncio
import io
import json
import struct
import threading
import urllib.request
import wave

import pytest

from command_bridge import browser_low, cli, config
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from command_bridge.canvas.server import canvas_root
from tests.no_chromium import no_chromium

LANE = "_media"


def _wav(seconds: float = 0.5) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", (i % 40) * 500 - 10000) for i in range(int(8000 * seconds))))
    return buf.getvalue()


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
def lane_dir(monkeypatch, tmp_path):
    from command_bridge.canvas import folder as fs
    monkeypatch.setattr(canvas.state(), "store", fs.FolderStore(tmp_path / "canvas"))  # a real, enabled store
    d = canvas.state().store.lane_dir(LANE)
    d.mkdir(parents=True, exist_ok=True)
    yield d
    canvas.state().lanes.pop(LANE, None)


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, r.headers, r.read()


def test_a_video_in_the_lane_folder_is_served_with_its_type_and_ranges(base_url, lane_dir):
    data = b"\x00\x00\x00\x18ftypmp42" + bytes(2000)
    (lane_dir / "clip.mp4").write_bytes(data)
    status, headers, body = _get(f"{base_url}/canvas/file/{LANE}/clip.mp4")
    assert status == 200 and headers["Content-Type"] == "video/mp4" and body == data
    status, headers, body = _get(f"{base_url}/canvas/file/{LANE}/clip.mp4", {"Range": "bytes=0-99"})
    assert status == 206 and len(body) == 100   # seeking needs ranges


@pytest.mark.parametrize("name, ctype", [("a.webm", "video/webm"), ("a.mp3", "audio/mpeg"),
                                         ("a.wav", "audio/wav"), ("a.m4a", "audio/mp4")])
def test_the_common_media_types_are_served(base_url, lane_dir, name, ctype):
    (lane_dir / name).write_bytes(b"x" * 64)
    status, headers, _ = _get(f"{base_url}/canvas/file/{LANE}/{name}")
    assert status == 200 and headers["Content-Type"] == ctype


def test_a_content_addressed_image_is_cached_and_a_bare_name_is_not(base_url, lane_dir):
    """An image frame's URL carries `?v=<content hash>` (folder.read_frame), so its bytes never change
    under that URL: the browser may keep them, and a canvas reload stops pulling dexter's 25 MB PNGs
    again. A bare name (an html frame's `<img src="x.png">`) can be overwritten in place, so it stays
    `no-store`."""
    (lane_dir / "pic.png").write_bytes(b"\x89PNG" + bytes(64))
    _, hashed, _ = _get(f"{base_url}/canvas/file/{LANE}/pic.png?v=0123456789")
    assert "immutable" in hashed["Cache-Control"] and "max-age=" in hashed["Cache-Control"], hashed["Cache-Control"]
    _, bare, _ = _get(f"{base_url}/canvas/file/{LANE}/pic.png")
    assert bare["Cache-Control"] == "no-store"


def _two_lanes_with_pictures(lane_dir):
    """Each lane: an image frame (`<name>.png`) and a markdown frame drawing ANOTHER picture (`<name>-2.png`), so
    both kinds of picture are on the page. Not the same file: since 1ba5b8e (magnus) an image a
    document embeds shows only inside it, never as a frame of its own, so one file in both drew one picture and this
    test, still counting two, timed out on main from then on (procyon)."""
    other = canvas.state().store.lane_dir(LANE + "b")
    other.mkdir(parents=True, exist_ok=True)
    for d, name in ((lane_dir, "shown"), (other, "hidden")):
        (d / f"{name}.png").write_bytes(_PNG)
        (d / f"{name}-2.png").write_bytes(_PNG)
    canvas.set_live(LANE)
    for lane, name in ((LANE, "shown"), (LANE + "b", "hidden")):
        code, body = canvas.apply("/frame", {"id": name, "kind": "image", "lane": lane,
                                             "file": f"{name}.png",   # as the watcher sends it
                                             "content": f"/canvas/file/{lane}/{name}.png?v=1"})
        assert code == 200, body
        code, body = canvas.apply("/frame", {"id": name + "-md", "kind": "markdown", "lane": lane,
                                             "content": f"![x]({name}-2.png)"})
        assert code == 200, body


# a 1x1 PNG, so a loaded <img> has a natural size
_PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                     "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def test_a_hidden_lanes_pictures_load_only_when_its_lane_opens(base_url, lane_dir):
    """JJ: "Now your canvas is empty." Every lane's <img> downloaded on page load,
    hidden or not, so the shown lane's pictures queued behind dexter's and `shot` timed out. Now the
    shown lane loads, a hidden one asks for nothing, and opening it loads it."""
    pw = pytest.importorskip("playwright.sync_api")
    _two_lanes_with_pictures(lane_dir)
    try:
        with pw.sync_playwright() as p:
            try:
                b = browser_low.launch(p)
            except Exception as exc:  # noqa: BLE001
                no_chromium(exc)
            pg = b.new_page()
            asked: list[str] = []
            pg.on("request", lambda r: asked.append(r.url.split("?")[0].rsplit("/", 2)[-2] + "/" +
                                                    r.url.split("?")[0].rsplit("/", 1)[-1])
                  if "/canvas/file/" in r.url else None)
            pg.goto(base_url + "/canvas")
            loaded = ("(lane) => [...document.querySelectorAll('.canvas[data-lane=\"' + lane + '\"] img')]"
                      ".filter(i => i.complete && i.naturalWidth > 0).length")
            pg.wait_for_function(f"() => ({loaded})({json.dumps(LANE)}) === 2", timeout=20000)
            pg.wait_for_timeout(500)
            before = list(asked)
            pg.click(f"button.lane:has-text('{LANE}b')")
            pg.wait_for_function(f"() => ({loaded})({json.dumps(LANE + 'b')}) === 2", timeout=10000)
            b.close()
    finally:
        canvas.state().lanes.pop(LANE + "b", None)
        canvas.set_live(LANE)
    assert sorted(set(before)) == [f"{LANE}/shown-2.png", f"{LANE}/shown.png"], before
    assert f"{LANE}b/hidden.png" in asked and f"{LANE}b/hidden-2.png" in asked


def test_one_file_as_an_image_frame_and_an_embed_draws_exactly_one_picture(base_url, lane_dir):
    """THE RULE OF 1ba5b8e ITSELF (magnus): an image a document on the same lane embeds is
    its media, shown inside it, never also a frame of its own. The old shape of the hidden-lane test (one file both an
    image frame and a markdown frame's ![]) is this rule's case: one picture, inside the document (vela: "a test
    that pins the 1ba5b8e rule itself")."""
    pw = pytest.importorskip("playwright.sync_api")
    (lane_dir / "both.png").write_bytes(_PNG)
    canvas.set_live(LANE)
    code, body = canvas.apply("/frame", {"id": "both", "kind": "image", "lane": LANE, "file": "both.png",
                                         "content": f"/canvas/file/{LANE}/both.png?v=1"})
    assert code == 200, body
    code, body = canvas.apply("/frame", {"id": "both-md", "kind": "markdown", "lane": LANE,
                                         "content": "![x](both.png)"})
    assert code == 200, body
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        pg = b.new_page()
        pg.goto(base_url + "/canvas")
        pg.wait_for_function("() => [...document.querySelectorAll('.canvas[data-lane=\"_media\"] img')]"
                             ".some(i => i.complete && i.naturalWidth > 0)", timeout=20000)
        pg.wait_for_timeout(500)
        got = pg.evaluate("""() => [...document.querySelectorAll('.canvas[data-lane="_media"] img')].map(i => ({
            frame: i.closest('[data-frame]') && i.closest('[data-frame]').dataset.frame, w: i.naturalWidth }))""")
        b.close()
    assert got == [{"frame": "both-md", "w": 1}], got


def _wide_png(w: int, h: int) -> bytes:
    import zlib
    raw = b"".join(b"\x00" + bytes([40, 120, 200]) * w for _ in range(h))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_a_look_right_after_a_switch_frames_the_card_once_its_picture_lands(base_url, lane_dir):
    """The verifier of 6860b61, 2026-11-04: `switch dexter` then at once `point d05 --look` left an empty
    screen (JJ's "your canvas is empty"). The look framed d05 while its picture, held until the lane
    opened, was still loading; the picture landed, the card grew and moved, and nothing framed it again.
    The picture is held back here until well after the look has settled."""
    pw = pytest.importorskip("playwright.sync_api")
    import time as _time
    other = LANE + "c"
    d = canvas.state().store.lane_dir(other)
    d.mkdir(parents=True, exist_ok=True)
    (d / "d05.png").write_bytes(_wide_png(3000, 400))
    for i in range(4):
        code, body = canvas.apply("/frame", {"id": f"note{i}", "kind": "markdown", "lane": other,
                                             "content": f"# note {i}\n\n" + "some words here. " * 20})
        assert code == 200, body
    code, body = canvas.apply("/frame", {"id": "d05", "kind": "image", "lane": other, "file": "d05.png",
                                         "content": f"/canvas/file/{other}/d05.png?v=1"})
    assert code == 200, body
    canvas.set_live(LANE)
    try:
        with pw.sync_playwright() as p:
            try:
                b = browser_low.launch(p)
            except Exception as exc:  # noqa: BLE001
                no_chromium(exc)
            pg = b.new_page(viewport={"width": 1280, "height": 800})
            pg.goto(base_url + "/canvas")
            pg.wait_for_timeout(1500)

            def slow(route):
                _time.sleep(2.5)      # the look settles first, as on dexter's 25 MB PNGs
                route.continue_()
            pg.route("**/d05.png*", slow)
            canvas.set_live(other)
            code, body = canvas.apply("/point", {"selector": "d05", "look": True, "lane": other})
            assert code == 200, body
            pg.wait_for_function("() => { const i = document.querySelector('[data-frame=\"d05\"] img');"
                                 " return i && i.complete && i.naturalWidth > 0; }", timeout=20000)
            # WAIT FOR THE STATE THIS CHECKS, not a fixed 1.5 s (it failed 1 in 3 on main, 2026-11-12, when the
            # relayout and re-frame after the picture took longer): the camera at rest (`cbLookLeft` 0) with
            # the card framed as the assertion below wants. A page that never re-frames times out here and the
            # same assertion then fails on the boxes it measured.
            try:
                pg.wait_for_function("""() => {
                    if (typeof window.cbLookLeft !== 'function' || window.cbLookLeft() > 0) return false;
                    const v = document.getElementById('view').getBoundingClientRect();
                    const r = document.querySelector('[data-frame="d05"]').getBoundingClientRect();
                    const mx = r.left + r.width / 2, my = r.top + r.height / 2;
                    return v.left <= mx && mx <= v.right && v.top <= my && my <= v.bottom
                        && r.width <= v.width * 1.02 && r.width >= v.width * 0.5; }""", timeout=10000)
            except Exception:  # noqa: BLE001 — the assertion below reports what it saw
                pass
            pg.wait_for_timeout(300)   # and it stays there: a later move away still fails below
            got = pg.evaluate("""() => { const v = document.getElementById('view').getBoundingClientRect();
                const c = document.querySelector('[data-frame="d05"]'), r = c.getBoundingClientRect();
                return { view: [v.left, v.top, v.width, v.height], card: [r.left, r.top, r.width, r.height],
                         // why, when it fails: where the packer put it and whether the camera is still moving
                         at: [c.offsetLeft, c.offsetTop, c.offsetWidth, c.offsetHeight],
                         left: window.cbLookLeft && window.cbLookLeft(),
                         stage: (document.getElementById('stage') || {}).style?.transform }; }""")
            b.close()
    finally:
        canvas.state().lanes.pop(other, None)
        canvas.set_live(LANE)
    vx, vy, vw, vh = got["view"]
    cx, cy, cw, ch = got["card"]
    on_screen = vx <= cx + cw / 2 <= vx + vw and vy <= cy + ch / 2 <= vy + vh
    assert on_screen and cw <= vw * 1.02 and cw >= vw * 0.5, got


def test_frame_sources_are_still_never_served(base_url, lane_dir):
    (lane_dir / "notes.md").write_text("# private source", encoding="utf-8")
    with pytest.raises(urllib.error.HTTPError) as e:
        _get(f"{base_url}/canvas/file/{LANE}/notes.md")
    assert e.value.code == 404


def test_a_media_file_is_not_a_frame_of_its_own():
    from command_bridge.canvas import folder
    assert folder.kind_of("clip.mp4") is None and folder.kind_of("song.mp3") is None


def test_an_html_frames_relative_audio_loads_from_its_lane_folder(base_url, lane_dir):
    pw = pytest.importorskip("playwright.sync_api")
    (lane_dir / "beep.wav").write_bytes(_wav())
    canvas.set_live(LANE)
    code, body = canvas.apply("/frame", {"id": "player", "kind": "html", "lane": LANE,
                                         "content": '<p>listen</p><audio controls src="beep.wav"></audio>'
                                                    '<video controls><source src="clip.mp4"></video>'})
    assert code == 200, body
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        pg = b.new_page()
        pg.goto(base_url + "/canvas")
        pg.wait_for_function("() => document.querySelector('[data-frame=\"player\"] audio')", timeout=20000)
        pg.wait_for_function("() => document.querySelector('[data-frame=\"player\"] audio').readyState >= 1",
                             timeout=10000)
        got = pg.evaluate("""() => { const c = document.querySelector('[data-frame="player"]');
            return { audio: c.querySelector('audio').currentSrc,
                     source: c.querySelector('video source').getAttribute('src') }; }""")
        b.close()
    assert got["audio"].endswith(f"/canvas/file/{LANE}/beep.wav"), got
    assert got["source"].startswith(f"/canvas/file/{LANE}/clip.mp4"), got


@pytest.fixture()
def copy_lanes():
    root = canvas_root(config.DEFAULT_SESSION)
    worker, lead = root / "atlas", root / "magnus"
    worker.mkdir(parents=True)
    (worker / "reel.html").write_text('<video src="reel.mp4"></video><img src="./cover.png">'
                                      '<audio src="https://x.test/a.mp3"></audio>', encoding="utf-8")
    (worker / "reel.mp4").write_bytes(b"MP4" * 10)
    (worker / "cover.png").write_bytes(b"PNG" * 10)
    (worker / "unrelated.mp4").write_bytes(b"NO")
    return worker, lead


def test_canvas_copy_brings_the_frames_media_along(copy_lanes, capsys):
    worker, lead = copy_lanes
    code = cli.main(["canvas", "copy", "reel", "--from", "atlas", "--lane", "magnus"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["copied"] is True
    assert (lead / "reel.mp4").read_bytes() == (worker / "reel.mp4").read_bytes()
    assert (lead / "cover.png").read_bytes() == (worker / "cover.png").read_bytes()
    assert not (lead / "unrelated.mp4").exists()
    assert sorted(out["media"]) == ["cover.png", "reel.mp4"]
