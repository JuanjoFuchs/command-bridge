"""What the page does with its clips when its connection drops and comes back (rules 3 and 5 of the clip-queue rules).

The page outlives the socket, and a server restart: it keeps its queue and plays on. The server can't know that, so it
sends again whatever has no receipt.
  - A clip the page already has, queued or playing, is not taken a second time.
  - A reply cut in half by the drop gets no more pieces: it is closed, with no receipt, and its whole copy is taken.
The real functions of shell.html run in node, with the sound and the socket stubbed. No server, no browser.
"""
import json
import os
import shutil
import subprocess

import pytest

SHELL = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "command_bridge", "web", "shell.html"),
             encoding="utf-8").read()
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(marker):
    start = SHELL.index(marker)
    depth, i = 0, SHELL.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(SHELL[i], 0)
        if depth == 0:
            return SHELL[start:i + 1]
        i += 1


REAL = ["function rememberHeard(", "function refuseHeard(", "function refuseHeld(", "function dropHalfReply(",
        "function silencePlayback(", "function cutStream(", "function wakeStream(", "function finishClip(",
        "async function playStream(", "async function drainClips(", "function onServerMessage(", "function openSocket("]

STUBS = """
let NATIVE = false, PRIMS = null, SPECTATE = false, HAS_CAMERA = false, INSTANCE = "i", token = "t", running = false;
let playing = false, playingSource = null, playingClipId = null, playingLane = null, defaultLane = "m", draining = false;
let heardAt = 0, pingSentAt = 0, pingsMissed = 0, readySeen = false, reconnectWhy = null, clientInfoSent = "";
let speakingSignal = false, closedOnPurpose = false, channelOpen = true, ctx = { state: "running" };
let pendingClip = null, streamingClip = null, halfClipId = null;
const hellos = () => { if (ws.onopen) ws.onopen(); return sent.filter((m) => m.type === "hello").map((m) => m.playing); };
const ended = () => sent.filter((m) => m.type === "half_ended").map((m) => m.id);
const clipQueue = [], heardIds = new Set(), sent = [], played = [], location = { protocol: "http:", host: "h" };
const diag = { played: [], errors: [] };
class WebSocket { constructor() { this.readyState = 1; } send(s) { sent.push(JSON.parse(s)); } }
WebSocket.OPEN = 1;
let ws = new WebSocket();
function applyOrb() {} function applyLaneOrbs() {} function ui() {} function clipOwner() { return "m"; }
function reportClientInfo() {} function reportShellReload() {} function tellServer() {} function scheduleReconnect() {}
// One clip, or one piece of a reply, is on the speaker until the test ends it: `end()`, or a stop by the page.
let end = () => {};
async function playClip(header, buf, part) {
  const src = { stop: () => end() };
  playingSource = src;
  played.push([header.id, buf.byteLength]);
  await new Promise((r) => { end = r; });
  if (playingSource === src) playingSource = null;
  if (!part || part.last || src.__cut) finishClip(header, src.__cut || null, 1, 1);
  return { cut: src.__cut || null };
}
const tick = () => new Promise((r) => setTimeout(r, 5));
const say = (o) => onServerMessage({ data: JSON.stringify(o) });
const bytes = (n) => onServerMessage({ data: new ArrayBuffer(n) });
const clip = (id, n) => { say({ type: "audio_header", id }); bytes(n); };
const finish = async () => { end(); await tick(); };
const receipts = () => sent.filter((m) => m.type === "played").map((m) => [m.id, m.cut || (m.already ? "already" : "whole")]);
"""


def _run(script):
    # (one the page lacks is left out, so a page without it fails on what it does, not here)
    js = STUBS + "\n".join(_block(m) for m in REAL if m in SHELL) + "\n(async () => {\n" + script + \
        "\nconsole.log(JSON.stringify({ played, receipts: receipts(), queued: clipQueue.length, hellos: hellos(), " \
        "ended: ended() })); process.exit(0); })();"
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_clip_waiting_on_the_page_is_not_taken_twice():
    r = _run("clip('a', 10); clip('b', 20); await tick(); openSocket(1); clip('b', 20); clip('c', 30);\n"
             "for (let i = 0; i < 4; i++) await finish();")
    assert r["played"] == [["a", 10], ["b", 20], ["c", 30]]
    assert r["receipts"] == [["a", "whole"], ["b", "whole"], ["c", "whole"]], "the copy it has answers for both"


def test_a_clip_on_its_speaker_is_not_taken_twice():
    r = _run("clip('a', 10); await tick(); openSocket(1); clip('a', 10);\nfor (let i = 0; i < 3; i++) await finish();")
    assert r["played"] == [["a", 10]] and r["receipts"] == [["a", "whole"]]


def test_a_whole_reply_streamed_again_is_not_taken_twice_and_the_next_clip_plays():
    r = _run("clip('a', 10); clip('b', 20); await tick(); openSocket(1);\n"
             "say({ type: 'audio_header', id: 'b', streamed: true }); bytes(12); bytes(8); say({ type: 'audio_end', id: 'b' });\n"
             "clip('c', 30);\nfor (let i = 0; i < 4; i++) await finish();")
    assert r["played"] == [["a", 10], ["b", 20], ["c", 30]]


HALF = "say({ type: 'audio_header', id: 'a', streamed: true }); bytes(10); await tick();\n"


def test_a_reply_cut_in_half_is_closed_and_its_whole_copy_plays():
    r = _run(HALF + "openSocket(1); clip('a', 40); clip('b', 20);\nfor (let i = 0; i < 4; i++) await finish();")
    assert r["played"] == [["a", 10], ["a", 40], ["b", 20]], "never the sound of a later clip inside the dead one"
    assert r["receipts"] == [["a", "whole"], ["b", "whole"]], "none for the half: a receipt would retire the whole copy"


def test_a_half_reply_waiting_for_its_next_piece_lets_go_of_the_queue():
    r = _run(HALF + "await finish(); openSocket(1); await tick(); clip('b', 20); await tick(); await finish();")
    assert r["played"] == [["a", 10], ["b", 20]] and r["receipts"] == [["b", "whole"]]


def test_a_half_reply_still_in_the_queue_never_starts():
    r = _run("clip('a', 10); say({ type: 'audio_header', id: 'b', streamed: true }); bytes(5); await tick();\n"
             "openSocket(1); clip('b', 20);\nfor (let i = 0; i < 4; i++) await finish();")
    assert r["played"] == [["a", 10], ["b", 20]] and r["receipts"] == [["a", "whole"], ["b", "whole"]]


def test_a_header_whose_sound_never_came_takes_no_other_clips_sound():
    r = _run("say({ type: 'audio_header', id: 'a' }); openSocket(1); bytes(7); clip('b', 20); await tick(); await finish();")
    assert r["played"] == [["b", 20]]


def test_a_clip_it_played_while_the_connection_was_down_is_answered_when_it_comes_again():
    """That receipt had no socket to go to: the refusal gives it, or the server would send the clip for ever."""
    r = _run("clip('a', 10); await tick(); ws.readyState = 3; await finish(); openSocket(1); clip('a', 10);\n"
             "await tick(); await finish();")
    assert r["played"] == [["a", 10]] and r["receipts"] == [["a", "already"]]


@pytest.mark.parametrize("script, playing", [
    ("clip('a', 10); clip('b', 20); await tick(); openSocket(1);", "a"),
    (HALF + "openSocket(1); await tick();", "a"),                                   # half of it, still sounding
    (HALF + "openSocket(1); openSocket(1); await tick();", "a"),                    # and a second drop
    ("clip('a', 10); await tick(); await finish(); openSocket(1);", None),
    (HALF + "await finish(); openSocket(1); await tick();", None),                  # it was waiting for more
    (HALF + "openSocket(1); await finish();", None),                                # it ended before the socket opened
    (HALF + "openSocket(1); say({ type: 'stop_playback', reason: 'barge_in' }); await tick();", None),
])
def test_its_hello_names_the_clip_still_on_its_speaker(script, playing):
    """The server forgot who was speaking when the connection went; without this his voice can't stop the reply."""
    assert _run(script)["hellos"] == [playing]


@pytest.mark.parametrize("ctx, sound", [("ctx = null;", False), ("", True)])
def test_its_hello_says_whether_it_can_play_at_all(ctx, sound):
    """A page he never started is sent every clip and plays none, so the server mustn't wait for it to end one."""
    r = _run(ctx + " openSocket(1); hellos(); played.push(sent.find((m) => m.type === 'hello').sound);")
    assert r["played"] == [sound]


def test_it_says_when_half_a_reply_has_stopped_sounding():
    """That half gets no receipt, so without a word his next sentence would pass for an interruption of it."""
    r = _run(HALF + "openSocket(1); await tick(); const before = ended().length; await finish();\n"
             "if (before) throw new Error('said while it still sounds');")
    assert r["ended"] == ["a"] and r["receipts"] == []


def test_his_voice_stops_the_half_reply_and_its_receipt_says_so():
    r = _run(HALF + "openSocket(1); await tick(); say({ type: 'stop_playback', reason: 'barge_in' }); await tick();")
    assert r["receipts"] == [["a", "barge_in"]] and r["ended"] == []


def test_a_reloaded_page_has_nothing_and_takes_the_clip():
    assert "heardIds" not in "".join(ln for ln in SHELL.splitlines() if "Storage" in ln), "kept nowhere over a reload"
    r = _run("openSocket(1); clip('a', 10); await tick(); await finish();")
    assert r["played"] == [["a", 10]] and r["receipts"] == [["a", "whole"]]


@pytest.mark.parametrize("stop", ["say({ type: 'stop_playback', reason: 'session_switch' })", "silencePlayback()"])
def test_a_clip_that_was_stopped_is_taken_when_it_comes_again(stop):
    """It comes back on purpose, and may come before the page has finished closing the first play."""
    r = _run(f"clip('a', 10); await tick(); {stop}; clip('a', 10); await tick(); await finish(); await finish();")
    assert r["played"] == [["a", 10], ["a", 10]] and r["receipts"][-1] == ["a", "whole"]
