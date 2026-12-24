"""A frame's sound plays on the speaker he picked, not on the computer's default.

The clips go where
the page's output drop-down says (the shell's applySink, on its AudioContext), but a <video> in a frame is an element
of the canvas document and played on the system default. Now every audio and video on the canvas follows the pick the
shell keeps in localStorage: one painted with a frame, one added later, and all of them again when he changes it.

The browser's own routing needs a real speaker, which a headless browser does not list, so `setSinkId` is stood in for
by a recorder; whether his browser routes an element in a frame denied the microphone is read on his page with
`cbMediaSink()`. The frame's iframes must also delegate `speaker-selection`, which is checked on the page sources.
"""
from __future__ import annotations

import json
import pathlib
import re

import pytest

from command_bridge import browser_low
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium
from tests.test_canvas_media import LANE, base_url, lane_dir  # noqa: F401  (fixtures)

WEB = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"

RECORD = """
window.__sinks = [];
HTMLMediaElement.prototype.setSinkId = function (id) {
  window.__sinks.push([this.dataset.name || this.getAttribute('src'), id]);
  Object.defineProperty(this, 'sinkId', { value: id, configurable: true });
  return Promise.resolve();
};
"""


def _sinks(pg) -> list:
    return pg.evaluate("() => window.__sinks.map(([n, id]) => [String(n).split('/').pop().split('?')[0], id])")


def test_every_frame_video_follows_his_pick_now_later_and_when_he_changes_it(base_url, lane_dir):  # noqa: F811
    pw = pytest.importorskip("playwright.sync_api")
    (lane_dir / "a.mp4").write_bytes(b"\x00")
    canvas.set_live(LANE)
    code, body = canvas.apply("/frame", {"id": "ad", "kind": "html", "lane": LANE,
                                         "content": '<video src="a.mp4" autoplay muted controls></video>'})
    assert code == 200, body
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        ctx = b.new_context()
        ctx.add_init_script(f"localStorage.setItem('command-bridge.sinkId', 'spk-1');{RECORD}")
        pg = ctx.new_page()
        pg.goto(base_url + "/canvas")
        pg.wait_for_function("() => window.__sinks.some(([n]) => String(n).includes('a.mp4'))", timeout=20000)
        painted = _sinks(pg)

        # one added later, as a redraw or a live edit would
        pg.evaluate("""() => { const v = document.createElement('video'); v.dataset.name = 'later';
                               document.querySelector('[data-frame="ad"]').appendChild(v); }""")
        pg.wait_for_function("() => window.__sinks.some(([n]) => n === 'later')", timeout=5000)

        # he picks another speaker: written in another window of the page, as the drop-down does
        other = ctx.new_page()
        other.goto(base_url + "/canvas/file/" + LANE + "/a.mp4")
        other.evaluate("() => localStorage.setItem('command-bridge.sinkId', 'spk-2')")
        pg.wait_for_function("() => window.__sinks.filter(([, id]) => id === 'spk-2').length >= 2", timeout=5000)
        after = _sinks(pg)
        state = pg.evaluate("() => window.cbMediaSink()")
        b.close()
    canvas.set_live(LANE)
    assert ["a.mp4", "spk-1"] in painted, painted
    assert ["later", "spk-1"] in after, after
    assert ["a.mp4", "spk-2"] in after and ["later", "spk-2"] in after, after
    assert state["wanted"] == "spk-2" and state["refused"] == 0 and state["applied"] >= 4, state


REFUSING = """
window.__allow = false;
HTMLMediaElement.prototype.setSinkId = function (id) {
  if (id === 'gone') return Promise.reject(new DOMException('no such speaker', 'NotFoundError'));
  if (!window.__allow) return Promise.reject(new DOMException('a gesture first', 'NotAllowedError'));
  Object.defineProperty(this, 'sinkId', { value: id, configurable: true });
  return Promise.resolve();
};
"""


def test_a_refusal_is_said_and_a_gesture_refusal_tries_again_on_his_next_tap(base_url, lane_dir):  # noqa: F811
    pw = pytest.importorskip("playwright.sync_api")
    (lane_dir / "a.mp4").write_bytes(b"\x00")
    canvas.set_live(LANE)
    code, body = canvas.apply("/frame", {"id": "ad", "kind": "html", "lane": LANE,
                                         "content": '<video src="a.mp4" controls></video>'})
    assert code == 200, body
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        ctx = b.new_context()
        ctx.add_init_script(f"localStorage.setItem('command-bridge.sinkId', 'spk-1');{REFUSING}")
        pg = ctx.new_page()
        pg.goto(base_url + "/canvas")
        pg.wait_for_function("() => window.cbMediaSink && window.cbMediaSink().sound === 'not_allowed'", timeout=20000)
        pg.evaluate("() => { window.__allow = true; }")
        pg.mouse.click(5, 5)                                       # his next tap on the page
        pg.wait_for_function("() => window.cbMediaSink().sound === null", timeout=5000)
        routed = pg.evaluate("() => document.querySelector('[data-frame=\"ad\"] video').sinkId")
        other = ctx.new_page()
        other.goto(base_url + "/canvas/file/" + LANE + "/a.mp4")
        other.evaluate("() => localStorage.setItem('command-bridge.sinkId', 'gone')")
        pg.wait_for_function("() => window.cbMediaSink().sound === 'speaker_gone'", timeout=5000)
        pg.evaluate("() => document.querySelector('[data-frame=\"ad\"] video').remove()")
        pg.wait_for_function("() => window.cbMediaSink().sound === null", timeout=5000)
        b.close()
    canvas.set_live(LANE)
    assert routed == "spk-1"


ABORTING = """
HTMLMediaElement.prototype.setSinkId = function (id) {
  return Promise.reject(new DOMException('the device is busy', 'AbortError'));
};
"""


def test_a_refused_player_on_another_lane_never_marks_the_lane_he_is_on(base_url, lane_dir):  # noqa: F811
    """Only the lane he is on counts, with the browser's name for why: players on a lane out of sight say nothing
    about the sound he hears."""
    pw = pytest.importorskip("playwright.sync_api")
    (lane_dir / "a.mp3").write_bytes(b"\x00")
    canvas.set_live(LANE)
    code, body = canvas.apply("/frame", {"id": "song", "kind": "html", "lane": LANE,
                                         "content": '<audio src="a.mp3" controls></audio>'})
    assert code == 200, body
    code, body = canvas.apply("/frame", {"id": "plain", "kind": "md", "lane": LANE + "-other", "content": "# hi"})
    assert code == 200, body
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        ctx = b.new_context()
        ctx.add_init_script(f"localStorage.setItem('command-bridge.sinkId', 'spk-1');{ABORTING}")
        pg = ctx.new_page()
        pg.goto(base_url + "/canvas")
        pg.wait_for_function("() => window.cbMediaSink && window.cbMediaSink().sound === 'refused'", timeout=20000)
        on_it = pg.evaluate("() => window.cbMediaSink()")
        canvas.set_live(LANE + "-other")                          # he moves to the other lane
        pg.wait_for_function("() => window.cbMediaSink().sound === null", timeout=10000)
        b.close()
    canvas.set_live(LANE)
    assert on_it["error"] == "AbortError", on_it


def test_canvas_view_carries_sound_only_when_wrong_and_only_a_known_word():
    from command_bridge import server
    now = 1000.0
    base = {"visible": True, "open": True, "lane": "atlas", "frame": "f", "at": now}
    assert "sound" not in server.page_view_now({"a": dict(base, sound=None)}, now)
    assert server.page_view_now({"a": dict(base, sound="speaker_gone")}, now)["sound"] == "speaker_gone"
    assert server.PAGE_SOUND_TROUBLE == ("speaker_gone", "not_allowed", "refused")
    src = (pathlib.Path(server.__file__)).read_text(encoding="utf-8")
    assert '"sound": body.get("sound") if body.get("sound") in PAGE_SOUND_TROUBLE else None' in src


def test_both_frames_on_the_way_to_the_canvas_delegate_speaker_selection_and_still_deny_the_mic():
    for path, frame in ((WEB / "shell.html", "ui"), (WEB / "index.html", "sharecanvas")):
        src = path.read_text(encoding="utf-8")
        tag = re.search(r'<iframe id="' + frame + r'"[^>]*>', src, re.S)
        assert tag, (path.name, frame)
        allow = re.search(r'allow="([^"]*)"', tag.group(0)).group(1)   # type: ignore[union-attr]
        parts = [a.strip() for a in allow.split(";")]
        assert "speaker-selection" in parts and "microphone 'none'" in parts, json.dumps([path.name, parts])
