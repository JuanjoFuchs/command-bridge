"""A pending audio-shell update lands by itself in a quiet moment, and his session comes back as it was.

JJ: "I see that there is this yellow dot on top of the power button on the UI. I guess
you trigger that to push a UI change that cuts the audio. But if we are able to do full graceful
restarts on the server, and I'm fine with that, can you push that as well on a moment of silence?
Whenever I'm not doing anything and we're not saying anything, can you just push that refresh, without
making me click unnecessarily?"

The shell held a change to itself while he was live, and applied it only when he next turned the orb
off, because "a browser will not restart either without a fresh tap". That turned out to be false for
this case. Probed in Chromium under its default autoplay policy (`document-user-activation-required`):
a cold page with no tap gets a SUSPENDED AudioContext, but a page that had a tap and then did a
same-origin `location.replace` gets a RUNNING one and a live microphone, with no new tap. So the held
update can land itself:

- **When:** he is live, the update is pending, and for QUIET_RELOAD_MS he has not been speaking, no
  clip has been playing, queued or streaming, and no fresh partial transcript has been in flight.
  That is the pure `quietVerdict`, run here as the page's own text.
- **After:** the reloaded page finds its resume note and starts itself, so the mic and channel come
  back on with no tap, and mute stays as it was (the server holds it). If the browser refuses the
  audio anyway, the page turns the orb off honestly instead of claiming to be live.
"""
import json
import pathlib
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import wave

import pytest

from command_bridge import browser_low
from tests.no_chromium import no_chromium

REPO = pathlib.Path(__file__).resolve().parents[1]
SHELL = REPO / "command_bridge" / "web" / "shell.html"


def _between(name):
    src = SHELL.read_text(encoding="utf-8")
    m = re.search(rf"// >>> {name}\n(.*?)// <<< {name}", src, re.S)
    assert m, f"shell.html must keep its {name} between the '>>> / <<< {name}' markers"
    return m.group(1)


# ---------------------------------------------------------------------------------- the pure verdict
@pytest.fixture   # per test: a module-scoped sync Playwright collides with the page test's own
def verdict():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001 — playwright without its browser (a CI runner): skip, as elsewhere
            no_chromium(exc)
        pg = b.new_page()
        pg.set_content("<html></html>")
        pg.add_script_tag(content=_between("quiet reload") + "\nwindow.__q = { quietVerdict, QUIET_RELOAD_MS };")
        yield pg
        b.close()


def _run(pg, timeline):
    """timeline: [(ms, busy_fields_dict)] stepped every 250 ms; returns the ms at which it says reload."""
    return pg.evaluate(
        """(tl) => { const q = { busyAt: 0 }; let t = 0;
             for (const [ms, s] of tl) { const end = t + ms;
               for (; t < end; t += 250) if (quietVerdict(q, Object.assign({ speaking: false, playing: false,
                   queued: 0, streaming: false, partial: false }, s), t)) return t; }
             return null; }""",
        timeline,
    )


def test_it_waits_for_the_quiet_window(verdict):
    ms = verdict.evaluate("__q.QUIET_RELOAD_MS")
    assert _run(verdict, [(ms + 2000, {})]) == ms


@pytest.mark.parametrize("busy", [{"speaking": True}, {"playing": True}, {"queued": 2},
                                  {"streaming": True}, {"partial": True}])
def test_any_activity_restarts_the_window(verdict, busy):
    ms = verdict.evaluate("__q.QUIET_RELOAD_MS")
    # quiet, then 3 s of this activity, then quiet: the reload comes a full window AFTER the activity
    at = _run(verdict, [(ms - 1000, {}), (3000, busy), (ms + 2000, {})])
    assert at == (ms - 1000) + 3000 - 250 + ms, f"{busy} must hold the reload off until it has been quiet a full window ({at})"


# ------------------------------------------------------------------------ the real page and server
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def real(tmp_path):
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-m", "command_bridge", "serve", "--port", str(port),
                             "--token", "probe", "--no-wake-gate"],
                            cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.monotonic() + 60
    while time.monotonic() < end:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5)
            break
        except Exception:
            time.sleep(0.1)
    yield port
    subprocess.run([sys.executable, "-m", "command_bridge", "stop"], cwd=REPO, capture_output=True, timeout=60)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()


def _status(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/status?token=probe", timeout=5) as r:
        return json.load(r)


def _quiet_wav(path):
    """A quiet room for the fake mic: Chrome's default fake device beeps, and a beep is speech."""
    import random
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"".join(struct.pack("<h", int(random.gauss(0, 60))) for _ in range(48000 * 30)))


@pytest.mark.parametrize("muted", [False, True])
def test_a_held_update_lands_in_silence_and_he_stays_live(real, tmp_path, muted):
    pw = pytest.importorskip("playwright.sync_api")
    wav = tmp_path / "quiet.wav"
    _quiet_wav(wav)
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p, args=["--autoplay-policy=document-user-activation-required",
                                        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                        f"--use-file-for-fake-audio-capture={wav}"])
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        ctx = b.new_context(permissions=["microphone"])
        pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{real}/?token=probe")
        pg.wait_for_function("window.__voiceTunnel && window.__voiceTunnel.connected", timeout=20000)
        pg.frame_locator("#ui").locator("#power").click()            # his one tap, a real input event
        pg.wait_for_function("cbShell.state.phase === 'live'", timeout=20000)
        if muted:
            pg.evaluate("__voiceTunnel.signal('muted', true)")
            pg.wait_for_timeout(500)
        assert _status(real)["channel_open"] is True
        url0 = pg.url
        with pg.expect_navigation(timeout=20000):
            pg.evaluate("__voiceTunnel.pendShellUpdate()")              # what a shell change on disk does
        assert pg.url != url0, "the held update reloaded the page"
        # The reloaded page starts itself: no click here.
        pg.wait_for_function("cbShell.state.phase === 'live'", timeout=20000)
        assert pg.evaluate("__voiceTunnel.resumed") == "live"
        st = _status(real)
        assert st["channel_open"] is True and st["capturing"] is True, f"he is live again after the update ({st})"
        assert st["muted"] is muted, f"mute is as he left it ({st})"
        b.close()
