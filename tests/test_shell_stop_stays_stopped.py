"""stop() stays stopped: a socket he closed is never reopened by a reconnect already on its way.

found on 913ca71: stop() never cleared `reconnectTimer`, so a pending backoff reconnect opened a
fresh socket after stop, and a reconnect already past its first check opened one once its await returned.
cc5edaf guarded it in four places (stop clears the timer, scheduleReconnect and reconnect bail on
`closedOnPurpose`, and reconnect checks again after its await). Each planted alone goes red here except
reconnect's first check: stop() nulls `ctx`, so a reconnect past it reaches the after-await check with nothing
to wait on and is held there, and no test can tell the two apart.

The shell's own stop / openSocket / scheduleReconnect / reconnect / reopenIfDead run under node with a fake
clock and a fake WebSocket (skipped without node). The real page is the browser probe in cc5edaf's notes.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SHELL = (ROOT / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str, is_async: bool = False) -> str:
    head = ("  async function " if is_async else "  function ") + name + "("
    start = SHELL.index(head)
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def _decls() -> str:
    start = SHELL.index("  let reconnectTimer = null")
    end = SHELL.index("\n", SHELL.index("const RECONNECT_MIN", start))
    return SHELL[start:end]


# Everything the five functions touch that is not theirs, as inert stand-ins. The clock is fake: timers run
# only when a test advances it, and every promise settles between timers.
_SIM = r"""
let now = 0, tid = 0;
const timers = [];
function setTimeout(fn, ms) { const id = ++tid; timers.push({ id, at: now + (ms || 0), fn }); return id; }
function clearTimeout(id) { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); }
async function flush() { for (let i = 0; i < 50; i++) await Promise.resolve(); }
async function advance(ms) {
  const end = now + ms;
  for (;;) {
    timers.sort((a, b) => a.at - b.at);
    const t = timers[0];
    if (!t || t.at > end) break;
    timers.shift(); now = t.at; t.fn(); await flush();
  }
  now = end;
}

const sockets = [];
class WebSocket {
  constructor(url) { this.url = url; this.readyState = WebSocket.CONNECTING; sockets.push(this);
                     Promise.resolve().then(() => { if (this.readyState === WebSocket.CONNECTING) {
                       this.readyState = WebSocket.OPEN; this.onopen && this.onopen(); } }); }
  send() {}
  close() { if (this.readyState === WebSocket.CLOSED) return; this.readyState = WebSocket.CLOSED;
            this.onclose && this.onclose(); }
  drop() { this.close(); }   // the network (Android, a minimize) cuts it: same onclose, not stop()'s
}
WebSocket.CONNECTING = 0; WebSocket.OPEN = 1; WebSocket.CLOSING = 2; WebSocket.CLOSED = 3;

const location = { protocol: "http:", host: "x" }, token = "t";
const document = { visibilityState: "visible", addEventListener() {} };
const diag = { errors: [] };
const HAS_CAMERA = false, NATIVE = false, SPECTATE = false, INSTANCE = "page-1";   // every hello names its instance
let ws = null, readySeen = false, running = false, channelOpen = false, speakingSignal = false, clientInfoSent = "";
let node = null, analyser = null, source = null, micStream = null, wakeLock = null, playingSource = null;
let ctx = null, playAnalyser = null, phase = "idle", playing = false, restartingSince = 0;
let playingClipId = null, halfClipId = null;
function tellServer() {} function reportClientInfo() {} function reportShellReload() {} function applyOrb() {}
function onServerMessage() {} function dropHalfReply() {} function ui() {} function devicesChanged() {} function setError() {}
function restartText() { return ""; } async function refreshRoute() {}
"""


def _line(start: str) -> str:
    at = SHELL.index(start)
    return SHELL[at:SHELL.index("\n", at)]


def _run(steps: str) -> dict:
    prog = (_SIM + _decls() + "\n" + _line("const PING_EVERY_MS") + "\n" + _line("let heardAt = ") + "\n"
            + "\n".join([_fn("openSocket"), _fn("reopenIfDead"), _fn("scheduleReconnect"),
                         _fn("reconnect", True), _fn("stop", True), _fn("socketLooksDead"), _fn("pingTick")])
            + "\n(async () => { const out = {};\n" + steps
            + "\nprocess.stdout.write(JSON.stringify(out)); })().catch(e => { console.error(e); process.exit(1); });")
    assert NODE is not None
    done = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_CONNECTED = "await openSocket(48000); await flush();\n"


@needs_node
def test_the_harness_sees_a_dropped_socket_come_back():
    """Control: with no stop(), a drop reopens after the backoff, so a quiet clock below means stop() held."""
    out = _run(_CONNECTED + """
      sockets[0].drop(); await advance(10000);
      out.sockets = sockets.length; out.open = ws.readyState === WebSocket.OPEN;
    """)
    assert out == {"sockets": 2, "open": True}


@needs_node
def test_a_backoff_pending_when_he_stops_never_opens_a_socket():
    out = _run(_CONNECTED + """
      sockets[0].drop();
      out.pending_before = timers.length;
      await stop(); await flush();
      out.pending_after = timers.length;
      await advance(60000);
      out.sockets = sockets.length;
    """)
    assert out["pending_before"] == 1, "the drop must have scheduled a reconnect for this test to mean anything"
    assert out["pending_after"] == 0, "stop() leaves no reconnect waiting on the clock"
    assert out["sockets"] == 1


@needs_node
def test_a_reconnect_that_fires_after_stop_does_not_open_one():
    """A timer already being dispatched when stop() lands still runs reconnect(): its own check holds it."""
    out = _run(_CONNECTED + """
      await stop(); await flush();
      await reconnect(); await flush();
      out.sockets = sockets.length;
    """)
    assert out["sockets"] == 1


@needs_node
def test_a_reconnect_mid_flight_when_he_stops_does_not_open_one():
    """reconnect() past its first check, waiting on the audio context to resume, when stop() lands."""
    out = _run(_CONNECTED + """
      let wake;
      ctx = { state: "suspended", sampleRate: 48000, resume: () => new Promise(r => { wake = r; }), close: async () => {} };
      sockets[0].drop(); await advance(RECONNECT_MIN);
      out.waiting = typeof wake === "function";
      await stop(); await flush();
      wake(); await flush(); await advance(60000);
      out.sockets = sockets.length;
    """)
    assert out["waiting"], "reconnect must be parked in ctx.resume() for this test to mean anything"
    assert out["sockets"] == 1


# The page's own ping finds a half-open socket dead after two visible pings with nothing back (pingTick abandons it and
# schedules a reconnect at once). Set up here as: a ping out long ago, one tick already missed, nothing heard since.
_PING_DEAD = "pingSentAt = now - 20000; pingsMissed = 1; heardAt = now - 30000; audioUpAt = 0;\n"


@needs_node
def test_the_harness_sees_a_silent_ping_reopen_the_socket():
    """Control: with no stop(), the ping's verdict abandons the socket and a new one opens."""
    out = _run(_CONNECTED + "now = 100000;\n" + _PING_DEAD + """
      pingTick(); await advance(10000);
      out.sockets = sockets.length; out.open = ws.readyState === WebSocket.OPEN;
    """)
    assert out == {"sockets": 2, "open": True}


@needs_node
def test_a_silent_ping_after_he_stops_never_reopens():
    """He stopped the shell while a ping was out with two visible misses already counted; the next tick lands. The
    ping must not even reach its dead-socket path: nothing scheduled the moment it ticks, no 'reopening' said, and no
    socket opened later. Read right after the tick, before reconnect()'s own check could hide what the ping did."""
    out = _run(_CONNECTED + "now = 100000;\n" + "pingSentAt = now - 20000; pingsMissed = 2; heardAt = now - 30000;\n" + """
      await stop(); await flush();
      pingTick();
      out.pending_at_tick = timers.length;
      out.reopening = diag.errors.filter(e => e.includes("reopening")).length;
      await advance(60000);
      out.sockets = sockets.length;
    """)
    assert out == {"pending_at_tick": 0, "reopening": 0, "sockets": 1}


@needs_node
def test_a_silent_ping_reconnect_pending_when_he_stops_never_opens():
    """The ping abandoned the socket and scheduled the reconnect; he stops before it fires. stop() clears it."""
    out = _run(_CONNECTED + "now = 100000;\n" + _PING_DEAD + """
      pingTick();
      out.pending_before = timers.length;
      await stop(); await flush();
      await advance(60000);
      out.sockets = sockets.length;
    """)
    assert out["pending_before"] == 1, "the ping must have scheduled a reconnect for this test to mean anything"
    assert out["sockets"] == 1


@needs_node
def test_coming_back_to_the_page_after_stop_does_not_reopen():
    out = _run(_CONNECTED + """
      await stop(); await flush();
      reopenIfDead("resume"); scheduleReconnect(true);
      out.pending = timers.length;
      await advance(60000);
      out.sockets = sockets.length;
    """)
    assert out["pending"] == 0, "nothing is scheduled for a page he stopped"
    assert out["sockets"] == 1
