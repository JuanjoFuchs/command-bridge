"""The page notices a socket that is open on its side and dead on the way, and reconnects by itself.

After a tailscale drop his app sat at "disconnected": a half-open path never fires `onclose`, so the backoff reconnect
never ran. The shell now pings; a ping sent while the page is visible that gets nothing back within PONG_WAIT_MS
abandons the socket and opens a new one at once, never waiting on its onclose. A hidden page's timers are throttled,
so its pings are never judged (no reconnect loop on a phone in a pocket), and his speech going up in the last two
seconds means he may be mid-sentence: never then (a live mic at silence does not count). Every hello names the page's own instance, so the server replaces only this page's old
socket. The verdict runs under node (skipped without it); the real drop is the rig's (scripts/reconnect_rig.py).
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SHELL = (ROOT / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = SHELL.rindex("\n", 0, SHELL.index(f"function {name}(")) + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def _const(line_start: str) -> str:
    at = SHELL.index(line_start)
    return SHELL[at:SHELL.index("\n", at)]


def _dead(cases):
    prog = (_const("const PING_EVERY_MS") + "\n" + _fn("socketLooksDead") + "\n"
            + f"console.log(JSON.stringify({json.dumps(cases)}.map(c => socketLooksDead(...c))));")
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_two_missed_visible_pings_are_a_dead_socket_and_one_late_pong_is_not():
    """On tailscale over cellular a round trip can stall for seconds on a live socket, and every needless reconnect
    re-sends clips: one late answer never reconnects; two pings in a row with nothing back do (about 20 s)."""
    # (now, firstUnansweredPingAt, heardAt, visible, audioUpAt, missed)
    got = _dead([[30000, 10000, 9000, True, 0, 2],    # two ticks, nothing heard since the first ping: dead
                 [20000, 10000, 9000, True, 0, 1],    # one late pong: not yet
                 [30000, 10000, 12000, True, 0, 2],   # something heard after the ping: alive
                 [30000, 0, 9000, True, 0, 2]])       # no ping out: nothing to judge
    assert got == [True, False, False, False]


@needs_node
def test_a_hidden_page_is_never_judged_and_never_mid_sentence():
    got = _dead([[30000, 10000, 9000, False, 0, 2],      # a throttled background page
                 [30000, 10000, 9000, True, 29000, 2]])  # audio went up a second ago
    assert got == [False, False]


@needs_node
def test_the_tick_counts_misses_only_while_visible_and_resets_on_any_answer():
    """Drives pingTick itself: visible and silent, the third tick (20 s) closes; hidden, it never does; an answer
    between ticks starts the count again."""
    prog = (_const("const PING_EVERY_MS") + "\n" + _fn("socketLooksDead") + "\n" + _fn("pingTick") + "\n" + r"""
      let now = 0; Date.now = () => now;
      const WebSocket = { OPEN: 1 }, diag = { errors: [] };
      let closedOnPurpose = false, reconnectWhy = null, closes = 0, sends = 0;
      let heardAt = 0, pingSentAt = 0, pingsMissed = 0, audioUpAt = 0;
      const ws = { readyState: 1, send: () => { sends++; }, close: () => { closes++; } };
      const document = { visibilityState: "visible" }, applyOrb = () => {}, scheduleReconnect = () => {};
      const run = (ticks, answerAt) => { for (let i = 0; i < ticks; i++) { now += 10000;
        if (answerAt === i) { heardAt = now - 1; pingSentAt = 0; pingsMissed = 0; } pingTick(); } };
      now = 1000; run(3);                          const visible = closes;
      closes = 0; pingSentAt = 0; pingsMissed = 0; document.visibilityState = "hidden"; run(6); const hidden = closes;
      closes = 0; document.visibilityState = "visible"; run(4, 2);                  const answered = closes;
      console.log(JSON.stringify({ visible, hidden, answered }));
    """)
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"visible": 1, "hidden": 0, "answered": 0}


def _chunk_rig(script: str) -> dict:
    """The page's own capture handler (onChunk), the speech detector and pingTick, run under node with the socket,
    the clock and the sender stubbed. `feed(rms, ticks)` sends ten capture frames a second at that level and ticks
    the ping every 10 s; the socket never answers."""
    at = SHELL.index("const onChunk = (ch) => {")
    on_chunk = SHELL[at:SHELL.index("\n    };", at) + len("\n    };")]
    speech_consts = SHELL[SHELL.index("const SPEAKING_RMS ="):SHELL.index("const SPEAKING_MIN_RUN_MS")]
    prog = "\n".join([
        _const("const PING_EVERY_MS"), speech_consts, _const("const SPEAKING_MIN_RUN_MS"),
        _fn("newSpeechState"), _fn("speechThreshold"), _fn("speechStep"),
        "const speech = newSpeechState(); let speakingSignal = false; const tellServer = () => {};",
        _fn("reportSpeaking"), _fn("rmsOf"), _fn("chunkIsSpeech"), _fn("socketLooksDead"), _fn("pingTick"), r"""
      let now = 1000; Date.now = () => now; const performance = { now: () => now };
      const WebSocket = { OPEN: 1 }, diag = { errors: [], framesSent: 0, peakRms: 0 };
      let closedOnPurpose = false, reconnectWhy = null, closes = 0;
      let heardAt = now, pingSentAt = 0, pingsMissed = 0, audioUpAt = 0;
      let muted = false, channelOpen = true, levelTarget = 0;
      const CUE_GATE_ENABLED = false, echoGuard = false, cueGateUntil = 0;
      const floatToPCM16 = (ch) => ({ buffer: ch });
      const ws = { readyState: 1, send: () => {}, close: () => { closes++; } };
      const document = { visibilityState: "visible" };
      let scheduleReconnect = () => {}; const applyOrb = () => {};
      """, on_chunk.replace("const onChunk = ", "onChunk = ", 1), r"""
      function feed(rms, ticks) { for (let t = 0; t < ticks; t++) { for (let i = 0; i < 100; i++) { now += 100;
        onChunk(new Float32Array(1600).fill(rms)); } pingTick(); } }
      """, script])
    prog = "let onChunk;\n" + prog
    assert NODE
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_a_live_mic_at_silence_does_not_hold_off_the_dead_socket_check():
    """The orb on means the mic streams frames all the time, silence included. A stamp per frame kept `now - audioUpAt`
    under two seconds forever, so a half-open path with his mic live never reconnected: his report. Only speech
    holds the check off. Muted frames still go up (the voice unmute) and are judged the same way."""
    got = _chunk_rig(r"""
      feed(0.002, 3); const silent = closes;
      closes = 0; pingSentAt = 0; pingsMissed = 0; muted = true; feed(0.002, 3); const mutedSilent = closes;
      closes = 0; pingSentAt = 0; pingsMissed = 0; muted = false; feed(0.2, 3); const speaking = closes;
      console.log(JSON.stringify({ silent, mutedSilent, speaking }));
    """)
    assert got == {"silent": 1, "mutedSilent": 1, "speaking": 0}


@needs_node
def test_a_dead_socket_is_abandoned_and_the_new_one_opens_at_once():
    """On a half-open path ws.close() can wait out the browser's close timeout before onclose fires, so the reconnect
    must not hang on it: the page drops the old socket's handlers (a late word from it is ignored, and the server
    replaces it by instance) and schedules the new one immediately. Here close() never fires onclose at all."""
    got = _chunk_rig(r"""
      let immediate = [];
      scheduleReconnect = (now) => { immediate.push(Boolean(now)); };
      ws.onclose = () => { immediate.push("onclose"); }; ws.onmessage = () => {}; ws.onerror = () => {};
      feed(0.002, 3);
      console.log(JSON.stringify({ closes, immediate, handlers: [ws.onclose, ws.onmessage, ws.onerror].map(h => h === null) }));
    """)
    assert got == {"closes": 1, "immediate": [True], "handlers": [True, True, True]}


@needs_node
def test_pings_missed_while_hidden_never_close_the_page_on_its_first_visible_tick():
    """A ping goes out visible and the page goes to the back before it is answered (the phone locks). Its hidden ticks
    must not count: when it is in front again, even on a path where no visibilitychange reset ran first (a frozen page
    resumed straight into a timer), its first visible tick sends a fresh ping instead of closing a socket that may be
    fine. Only pings missed in front are evidence."""
    got = _chunk_rig(r"""
      ws.send = () => {};
      now += 10000; pingTick();                                   // a visible ping, never answered
      document.visibilityState = "hidden";
      for (let i = 0; i < 6; i++) { now += 10000; pingTick(); }    // a minute in a pocket, timers throttled
      document.visibilityState = "visible";
      now += 10000; pingTick();                                   // back in front: the first visible tick
      console.log(JSON.stringify({ closes, pingsMissed }));
    """)
    assert got == {"closes": 0, "pingsMissed": 0}


def test_a_dead_socket_says_why_and_a_plain_drop_still_reconnects():
    tick = _fn("pingTick")
    assert 'reconnectWhy = "silent"' in tick
    assert re.search(r"if \(!closedOnPurpose\) \{ reconnectWhy = reconnectWhy \|\| \"closed\"; scheduleReconnect\(\); \}",
                     SHELL), "onclose still schedules the reconnect"


def test_anything_from_the_server_counts_as_alive():
    body = SHELL[SHELL.index("function onServerMessage(ev) {"):][:200]
    assert "heardAt = Date.now()" in body


def test_every_hello_names_this_pages_instance():
    hellos = re.findall(r'type:\s*"hello"[^)]*\)', SHELL)
    assert len(hellos) >= 3 and all("instance: INSTANCE" in h for h in hellos), hellos


def test_the_server_takes_the_silent_reconnect_reason():
    server = (ROOT / "command_bridge" / "server.py").read_text(encoding="utf-8")
    assert '("closed", "resume", "silent")' in server


def _refused(answer: str, script: str) -> dict:
    """The page's own openSocket, retry loop and key check. Every socket is refused; `answer` is what a plain request
    with the same key gets; `tick()` lets one timer fire."""
    consts = SHELL[SHELL.index("  const RECONNECT_MIN ="):SHELL.index("  // BACK IN FRONT, A DEAD SOCKET")]
    prog = "\n".join([r"""
      const said = [], timers = []; let opens = 0, connects = false;
      globalThis.setTimeout = (f) => { timers.push(f); return timers.length; };
      globalThis.clearTimeout = (n) => { if (n) timers[n - 1] = null; };
      class WebSocket { constructor() { opens++; this.readyState = 0; setImmediate(() => {
        if (connects) { this.readyState = 1; this.onopen(); } else { this.readyState = 3; this.onerror();
          setImmediate(() => this.onclose()); } }); }    // (a browser runs the promises between the two)
        send() {} }
      WebSocket.OPEN = 1; WebSocket.CONNECTING = 0;
      const location = { protocol: "http:", host: "x" }, document = { visibilityState: "visible" };
      const diag = { errors: [] }, token = "old", NATIVE = false, HAS_CAMERA = false, INSTANCE = "i", SPECTATE = false;
      const running = false, ctx = null, refreshRoute = async () => {}, onServerMessage = () => {}, applyOrb = () => {};
      const reportClientInfo = () => {}, reportShellReload = () => {}, tellServer = () => {}, restartText = () => "restarting";
      const setError = (t) => { said.push(t); };
      const dropHalfReply = () => {}, playingClipId = null, halfClipId = null;     // no reply is playing here
      let ws = null, readySeen, heardAt, pingSentAt, pingsMissed, clientInfoSent, speakingSignal, restartingSince = 0;
      let reconnectTimer = null, reconnectDelay = 0, reconnecting = false, closedOnPurpose = false, reconnectWhy = null;
      const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(setImmediate); };
      const tick = async () => { const f = timers.pop(); if (f) f(); await settle(); };
    """, f"const fetch = async () => {{ {answer} }};", consts, _fn("openSocket"), _fn("reopenIfDead"),
        _fn("scheduleReconnect"), _fn("reconnect"), "(async () => {", script, "})();"])
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


BAD = 'return { status: 403, json: async () => ({ error: "invalid or missing token" }) };'
TRIES = """await reconnect(); await settle(); for (let i = 0; i < 5; i++) await tick();
           const first = opens, last = said[said.length - 1];"""


@needs_node
def test_a_page_whose_key_no_longer_works_says_so_and_stops_trying():
    got = _refused(BAD, TRIES + """
      reopenIfDead("resume"); await settle(); for (let i = 0; i < 5; i++) await tick();
      console.log(JSON.stringify({ first, last, again: opens - first, still: said[said.length - 1] }));""")
    assert got["first"] == 1 and "open the page again" in got["last"]
    assert got["again"] == 1 and got["still"] == got["last"], "back in front it tries once more, no loop"


@needs_node
@pytest.mark.parametrize("answer", ['throw new Error("down");', "return { status: 200, json: async () => ({}) };",
                                    'return { status: 403, json: async () => ({ error: "peer x not in allowlist" }) };',
                                    'return { status: 403, json: async () => { throw new Error("no json"); } };'])
def test_a_server_that_is_down_or_refuses_for_another_reason_is_still_tried(answer):
    got = _refused(answer, TRIES + "console.log(JSON.stringify({ first, last }));")
    assert got["first"] == 6 and "disconnected" in got["last"]


@needs_node
def test_a_key_that_works_again_brings_the_retries_back():
    got = _refused(BAD, TRIES + """
      connects = true; await openSocket(48000); connects = false;
      ws.readyState = 3; ws.onclose(); await tick();
      console.log(JSON.stringify({ first, now: opens }));""")
    assert got["now"] == got["first"] + 2


def test_the_page_reads_the_servers_own_words():
    from command_bridge import security
    assert f'const BAD_KEY = "{security.BAD_KEY}"' in SHELL
    assert security.Gate("k").check("127.0.0.1", "old") == (False, security.BAD_KEY)
