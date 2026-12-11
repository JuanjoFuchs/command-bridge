"""His waveform shows for EVERY phrase he speaks, at his mic's real (quiet) level.

JJ: "whenever I speak now, I don't always see the animation of the waveform
whenever I speak. It sometimes plays, sometimes it doesn't. I don't know what drives that. That
waveform is a critical piece of the feedback for me to know whether you are picking up what I'm
saying."

THE CAUSE, measured on that session's audio (sessions/main.wav, 398 s, 16 kHz). The page's own speech
detector is what gates his waveform (drawWaves' `heSpeaking`) and what tells the server "he is talking,
hold the reply". It fired only when the RMS stayed at or above a FIXED 0.045 for 120 ms. His phrases
peak between 0.049 and 0.092, right at that line, so 16 of his 29 phrases tripped it and 13 never did.
Those are the phrases with no waveform (and with nothing holding an agent's reply off him). At 0.02,
all 29 trip.

THE FIX: the threshold follows his room. It is a multiple of the room's own level, which is the
quietest 250 ms block in the last 3 s (the gaps between his words are the room, so speech never
raises it). It is clamped between a floor that is still above a quiet room and the old 0.045, so a
loud room behaves exactly as before.

The detector runs here AS THE PAGE'S OWN CODE: its function text is lifted out of shell.html and
evaluated in Chromium. The suite has no other JavaScript runtime, and a Python port would test the
port.
"""
import pathlib
import re

import numpy as np
import pytest

from command_bridge import browser_low
from tests.no_chromium import no_chromium

SHELL = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "shell.html"
CHUNK_MS = 1024 / 48000 * 1000          # one capture block at 48 kHz, ~21 ms


def _detector_source():
    src = SHELL.read_text(encoding="utf-8")
    m = re.search(r"// >>> speech detector\n(.*?)// <<< speech detector", src, re.S)
    assert m, "shell.html must keep its speech detector between the '>>> / <<< speech detector' markers"
    return m.group(1)


def _rms_track(segments, seed=1):
    """[(seconds, rms)] -> a per-chunk RMS track with a little jitter, like a real mic's."""
    rng = np.random.default_rng(seed)
    out = []
    for secs, rms in segments:
        n = int(secs * 1000 / CHUNK_MS)
        out += list(np.clip(rms * (1 + 0.15 * rng.standard_normal(n)), 0, None))
    return out


def _quiet_speaker():
    """Room tone, then phrases at his mic's level: syllables ~0.03-0.04 RMS, word gaps at the room."""
    room = 0.003
    segs = [(2.0, room)]
    for peak in (0.03, 0.034, 0.038, 0.03, 0.036):
        for _ in range(6):                       # a phrase: six syllables with short gaps
            segs += [(0.18, peak), (0.08, room)]
        segs += [(1.6, room)]                    # the pause between phrases
    return segs


@pytest.fixture(scope="module")
def page():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001 — playwright without its browser (a CI runner): skip, as elsewhere
            no_chromium(exc)
        pg = b.new_page()
        pg.set_content("<html><body></body></html>")
        pg.add_script_tag(content=_detector_source() + "\nwindow.__det = { speechStep, newSpeechState };")
        yield pg
        b.close()


def _run(page, track):
    """Feed the track through the page's detector; return the 'on' transitions and the time held on."""
    return page.evaluate(
        """([track, dt]) => {
             const st = newSpeechState(); let t = 1000, ons = 0, onMs = 0;
             for (const r of track) { const e = speechStep(st, r, t); if (e === "on") ons++;
                                      if (st.signal) onMs += dt; t += dt; }
             return { ons, onMs };
           }""",
        [track, CHUNK_MS],
    )


def test_every_quiet_phrase_turns_the_signal_on(page):
    res = _run(page, _rms_track(_quiet_speaker()))
    # Five phrases with 1.6 s pauses (longer than the 0.7 s hangover): five separate "he is talking"
    assert res["ons"] == 5, f"each of his five quiet phrases must assert speaking once ({res})"


def test_a_steady_fan_settles_out_of_speech(page):
    # A fan or AC switching on at 0.02 RMS, above the quiet-room floor: a fixed low threshold would fire
    # forever. The room level catches up within its 3 s window, so the fan may read as speech that long
    # (plus the 0.7 s hangover) and never after. The cost of following the room, named.
    res = _run(page, _rms_track([(2.0, 0.003), (12.0, 0.02)]))
    assert res["onMs"] < 4000, f"a fan must settle out of 'speaking' within the room window ({res})"
    late = _run(page, _rms_track([(12.0, 0.02)]))
    assert late["onMs"] == 0, f"a fan already running when he starts must never read as speech ({late})"


def test_a_knock_never_reads_as_speech(page):
    # A desk knock: one loud 40 ms burst, shorter than the 120 ms minimum run.
    res = _run(page, _rms_track([(3.0, 0.003), (0.04, 0.25), (3.0, 0.003)]))
    assert res["ons"] == 0, f"a single knock must not assert speaking ({res})"


def test_a_loud_room_keeps_the_old_threshold(page):
    # A loud room never needs a threshold above the old fixed 0.045, and ordinary speech over it still fires.
    res = _run(page, _rms_track([(3.0, 0.02), (1.0, 0.09), (2.0, 0.02)]))
    assert res["ons"] == 1, f"loud speech over a loud room must still assert speaking once ({res})"
