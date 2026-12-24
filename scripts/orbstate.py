"""The orb's state machine — exhaustively as pure logic, then as real transitions.

**Why this harness exists, in one sentence:** the orb said "Thinking" with no elapsed-seconds
counter, and nothing in the suite could have caught it.

Live, 2026-08-07: *"the thinking status had the timer, the seconds counter, and then the
second counter disappeared while it was in thinking status. So I want to make sure we do proper
unit testing of that logic and proper UI testing of the transitions, so that we can catch
regressions."*

The bug had two halves, and they need two different kinds of test:

1. **The server published mute through the agent-state channel** (`_set_agent_state("idle")` on
   every mute toggle), so muting mid-thought erased what the agent was doing. That is a
   TRANSITION bug — it only appears when two events interleave — and it is covered at the bottom
   of this file, against a real server and a real browser socket.

2. **The page painted the orb from four separate handlers**, so whichever ran last won and none
   of them knew about the others. That is a LOGIC bug, and the fix was to make the orb a pure
   function of a model (`orbView`). Pure means it can be swept exhaustively: every combination of
   running x phase x channel x mute x playing x agent-state, 300-odd cases, in about a second.

**On snapshot testing** (he asked): yes, but of the MODEL, not of pixels. The golden file below
records what every state combination renders to. A screenshot diff on this page would fail on
every glow, gradient and animation frame while missing "the label is right but the clock is
gone" — which is the actual defect. A state snapshot fails on exactly that and nothing else.

Run: `python scripts/orbstate.py [--update]`
"""
import itertools
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import browser_low
import harness_voice

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOLDEN = os.path.join(ROOT, "tests", "golden", "orb-states.json")
PORT = 8801
TOKEN = "orb-check"
SESSION = "orb"
UPDATE = "--update" in sys.argv

fails = []

# A microphone that exists. Every state below "Tap to start" requires `running`, which requires a
# real getUserMedia grant — so without this the harness would only ever see the one state it does
# not need to test. An oscillator is enough: this checks the STATE MACHINE, and e2e.py is where
# audio content is proved.
FAKE_MIC = """(() => {
  if (!navigator.mediaDevices) navigator.mediaDevices = {};
  navigator.mediaDevices.getUserMedia = async () => {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    if (ctx.state === 'suspended') await ctx.resume();
    const dest = ctx.createMediaStreamDestination();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    // SILENT on purpose. A stream loud enough to hear is a stream the server segments, and it
    // will happily transcribe a test tone — which then writes agent_state out from under the
    // assertions below. This harness needs frames to exist, not to mean anything; e2e.py is
    // where audio with content is proved.
    gain.gain.value = 0.0;
    osc.frequency.value = 180;
    osc.connect(gain); gain.connect(dest); osc.start();
    return dest.stream;
  };
  if (!navigator.mediaDevices.enumerateDevices) {
    navigator.mediaDevices.enumerateDevices = async () => [];
  }
})();"""


def check(ok, label, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail else ""))
    if not ok:
        fails.append(label)


def api(path, payload=None):
    # Name the session (spec 059 Stage 1, 1d532ec): with none, a call goes to the DEFAULT session
    # `main`, not the `orb` session this server makes active, so /status and /consumed read the wrong one.
    url = f"http://127.0.0.1:{PORT}{path}?token={TOKEN}&session={SESSION}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode() or "{}")


AGENT_STATES = ["idle", "transcribing", "thinking", "synthesizing", "waiting", "speaking"]
PHASES = ["idle", "starting", "warming", "live", "denied"]
TIMED = {"transcribing", "thinking", "synthesizing", "waiting"}

# A scratch HOME as well as a scratch COMMAND_BRIDGE_DIR: the shared canvas file lives at
# `~/.command-bridge-canvas.json`, which COMMAND_BRIDGE_DIR does NOT isolate. Without this, a
# session that has drawn frames leaks them into this harness's server, which flips `body.sharing`
# on — and `body.sharing #collapse{display:none}` then hides the transcript toggle, so the collapse
# step times out clicking an element that is correctly invisible. layout.py already guards this the
# same way (see its iso_home note); orbstate was missing it and only failed once the canvas had
# frames. Isolating HOME makes the run deterministic regardless of the real canvas state.
_iso_home = tempfile.mkdtemp(prefix="command-bridge-orb-home-")
env = dict(os.environ, COMMAND_BRIDGE_DIR=tempfile.mkdtemp(prefix="command-bridge-orb-"),
           **harness_voice.env(),
           USERPROFILE=_iso_home, HOME=_iso_home, HOMEPATH=_iso_home)
server = subprocess.Popen(
    [sys.executable, f"{ROOT}/bin/command-bridge-run.py", "serve",
     "--session", SESSION, "--port", str(PORT), "--token", TOKEN],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)

def wait_for_health(limit_s=90):
    """Until the server answers /health, instead of a fixed sleep that a loaded machine outruns."""
    deadline = time.time() + limit_s
    while time.time() < deadline:
        if server.poll() is not None:
            raise SystemExit(f"the server exited before it was healthy (code {server.returncode})")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
                if json.loads(r.read().decode() or "{}").get("ok"):
                    return
        except Exception:
            pass
        time.sleep(0.3)
    raise SystemExit(f"the server was not healthy within {limit_s}s")


try:
    wait_for_health()
    from pagesplit import ui_frame
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = browser_low.launch(p, args=[
            "--use-fake-device-for-media-stream",   # a REAL MediaDevices, silent hardware
            "--use-fake-ui-for-media-stream",       # auto-grant, no prompt to click
            "--autoplay-policy=no-user-gesture-required",
        ])
        top = browser.new_page()
        top.add_init_script(FAKE_MIC)   # init scripts run in every frame, so the shell gets it too
        top.goto(f"http://127.0.0.1:{PORT}/?token={TOKEN}", wait_until="load")
        # Spec 023: everything he sees is the UI frame inside the audio shell. `__voiceTunnel` is
        # the same object in both documents, so every check below runs in the frame.
        page = ui_frame(top)
        page.wait_for_function(
            "() => window.__voiceTunnel && window.__voiceTunnel.orbView", timeout=15000)

        # ---------------------------------------------------------------- pure logic
        combos = [
            {"running": r, "phase": ph, "channelOpen": c, "muted": m, "playing": pl,
             "agentState": a}
            for r, ph, c, m, pl, a in itertools.product(
                [True, False], PHASES, [True, False], [True, False], [True, False], AGENT_STATES)
        ]
        views = page.evaluate(
            "(cases) => cases.map(c => window.__voiceTunnel.orbView(c))", combos)
        snapshot = {
            "|".join(str(c[k]) for k in
                     ("running", "phase", "channelOpen", "muted", "playing", "agentState")): v
            for c, v in zip(combos, views, strict=True)
        }
        check(len(snapshot) == len(combos), "every combination produced a view",
              f"{len(snapshot)} cases")

        # The properties that matter, asserted as rules rather than read off the snapshot — a
        # golden file only catches CHANGE, and cannot say whether the current behaviour is right.
        live = [(c, v) for c, v in zip(combos, views, strict=True)
                if c["running"] and c["phase"] == "live" and c["channelOpen"]
                and not c["playing"]]

        check(all(v["timer"] == c["agentState"]
                  for c, v in live if c["agentState"] in TIMED),
              "every working state runs its own clock, muted or not")
        check(all(v["timer"] is None for c, v in live if c["agentState"] not in TIMED),
              "idle and speaking never run a clock")

        # THE REGRESSION. Mute must change the idle label and nothing else — no state, no clock.
        by_key = {(c["muted"], c["agentState"]): v for c, v in live}
        differs = [s for s in AGENT_STATES
                   if by_key[(True, s)] != by_key[(False, s)]]
        check(differs == ["idle"],
              "mute changes ONLY the idle label, never another state and never the clock",
              f"states affected by mute: {differs}")
        check(by_key[(True, "idle")]["label"] == "Muted"
              and by_key[(False, "idle")]["label"] == "Listening",
              "muted renames Listening to Muted")
        check(by_key[(True, "thinking")]["label"] == "Thinking"
              and by_key[(True, "thinking")]["timer"] == "thinking",
              "muted while thinking still says Thinking and still counts",
              "the exact case he reported")

        # Precedence, each layer answering a different question.
        check(all(v["label"] == "Tap to start"
                  for c, v in zip(combos, views, strict=True)
                  if not c["running"] and c["phase"] not in ("starting", "denied")),
              "no session means Tap to start, whatever the server says")
        check(all(v["label"] == "No mic" for c, v in zip(combos, views, strict=True) if c["phase"] == "denied"),
              "a refused microphone says so ON THE ORB, from every other state",
              "silence here reads as a tap that never registered")
        check(all(v["label"] == "Warming up"
                  for c, v in zip(combos, views, strict=True) if c["running"] and c["phase"] == "warming"),
              "warming outranks everything below it")
        check(all(v["label"] == "Off" for c, v in zip(combos, views, strict=True)
                  if c["running"] and c["phase"] == "live" and not c["channelOpen"]),
              "a closed channel reads Off, not Muted and not the agent's state")
        check(all(v["label"] == "Speaking" and v["timer"] is None for c, v in zip(combos, views, strict=True)
                  if c["running"] and c["phase"] == "live" and c["channelOpen"] and c["playing"]),
              "audible playback wins the label and carries no clock")

        # ---------------------------------------------------------------- snapshot
        if UPDATE:
            os.makedirs(os.path.dirname(GOLDEN), exist_ok=True)
            with open(GOLDEN, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, indent=1, sort_keys=True)
            print(f"\nwrote {GOLDEN} ({len(snapshot)} states)")
        elif os.path.exists(GOLDEN):
            with open(GOLDEN, encoding="utf-8") as f:
                golden = json.load(f)
            drift = sorted(k for k in set(golden) | set(snapshot)
                           if golden.get(k) != snapshot.get(k))
            check(not drift, "the state table matches the golden snapshot",
                  "" if not drift else f"{len(drift)} changed, first: {drift[0]} "
                                       f"{golden.get(drift[0])} -> {snapshot.get(drift[0])}")
        else:
            check(False, "golden snapshot exists", "run with --update to create it")

        # ---------------------------------------------------------------- real transitions
        # CLICK the real controls rather than calling diag.signal. `signal` talks to the
        # SERVER only — it never touches the page's own model — so an assertion about what the
        # ORB says has to go through the button, or it passes without testing anything. This
        # harness caught exactly that mistake in its own first draft.

        # Start a genuine session: the tap is the browser's own requirement for a microphone, so
        # this is the same path a person takes rather than a back door around it.
        page.click("#power")   # the start control since the single orb was retired (2026-11-17)
        page.wait_for_function("() => window.__voiceTunnel.framesSent > 3", timeout=20000)
        page.wait_for_function(
            "() => (window.__voiceTunnel.orb || {}).label === 'Listening'", timeout=15000)
        check(True, "a real session starts and settles on Listening")
        time.sleep(0.4)

        def orb():
            return page.evaluate("() => window.__voiceTunnel.orb")

        def label():
            return page.evaluate("() => (window.__voiceTunnel.orb || {}).label")

        # The stage the model is timing (`orbView`'s `timer`). The single orb that painted this
        # clock is retired (2026-11-17); the cards' own clocks read the per-lane state.
        def timer_visible():
            return bool((orb() or {}).get("timer"))

        # Drive the agent through a working state the way the server does.
        api("/consumed", {"cursor": 0, "state": "thinking"})
        time.sleep(0.7)
        check(label() == "Thinking", "a thinking agent shows Thinking", f"label={label()!r}")
        check(timer_visible(), "and the clock is running")

        # THE BUG, end to end: mute while it is thinking.
        page.click("#mute")
        time.sleep(0.9)
        check(api("/status")["agent_state"] == "thinking",
              "muting does not overwrite what the agent is doing",
              "the server used to force idle here")
        check(label() == "Thinking", "the orb still says Thinking through a mute",
              f"label={label()!r}")
        check(timer_visible(), "and the clock survives the mute",
              "this is the regression he reported")

        page.click("#mute")
        time.sleep(0.5)
        api("/consumed", {"cursor": 0, "state": "idle"})
        time.sleep(0.6)
        check(label() == "Listening" and not timer_visible(),
              "back to idle: Listening, no clock")

        page.click("#mute")
        time.sleep(0.6)
        check(label() == "Muted", "muted at idle reads Muted", f"label={label()!r}")
        check(page.evaluate("() => document.getElementById('mute').getAttribute('aria-checked')")
              == "true", "and the mute button is the thing carrying that state")
        page.click("#mute")
        time.sleep(0.4)

        # Closing the channel outranks the agent's state.
        api("/consumed", {"cursor": 0, "state": "thinking"})
        time.sleep(0.6)
        # 🔴 THE POWER BUTTON IS THE CHANNEL SWITCH NOW (spec 014 FR2), not the orb.
        #
        # The orb owned the session because it was the only thing on screen that could — coherent
        # while one orb meant one agent, and impossible once every lane has an orb, since N
        # controls cannot each own one microphone. ⚠ **This is not a weakened assertion:** every
        # check below is unchanged and still runs, on the control that now carries the behaviour.
        page.click("#power")
        time.sleep(0.8)
        check(label() == "Off", "a closed channel reads Off even mid-think", f"label={label()!r}")
        check(not timer_visible(), "and stops the clock")
        check(api("/status")["agent_state"] == "thinking",
              "closing the channel does not overwrite the agent's state either")

        page.click("#power")
        # REOPENING NOW COSTS A WARM-UP. Since 2026-08-16 switching the orb off RELEASES the
        # microphone, so tapping it back on re-acquires — the same warm-up the first tap has always
        # had, and it exists so the page never says "Listening" into a gap he is already talking
        # into. The property this check is about is unchanged (the agent's state survives a close),
        # so wait for the restart rather than sampling the fixed 0.8s that was enough back when
        # reopening was a flag flip. Sampling mid-restart would fail on "Warming up" and read as
        # the state having been lost, which is the one thing it is NOT.
        try:
            page.wait_for_function(
                "() => !['Starting', 'Warming up'].includes("
                "(window.__voiceTunnel.orb || {}).label)", timeout=20000)
        except Exception:
            pass
        check(label() == "Thinking", "reopening restores what was actually happening",
              f"label={label()!r}")
        api("/consumed", {"cursor": 0, "state": "idle"})
        time.sleep(0.5)

        # ---------------------------------------------------------------- state is DERIVED
        # A WATCH THAT HAS RETURNED MEANS THINKING; A WATCH THAT IS OPEN MEANS LISTENING.
        #
        # The agent no longer declares its status, so this has to hold from the tool's own
        # behaviour. The first version reported only the opening edge, which made "thinking"
        # last milliseconds — the loop drains by re-watching — and painted the real 20-second
        # think as "Listening". Reported 2026-08-07: "I haven't seen the thinking that often."
        import subprocess as _sp2

        # ⚠ ROUND 3: `watch --timeout` is RETIRED. A watch given it returns at once with
        # reason `retired_flag`, before it ever opens /watching, so no open or close edge reached the server
        # and the three checks below failed for that reason alone (the mute "returning after 0.4 s" was
        # this, not a cbe5f1c regression). A bounded wait is the COMMAND_BRIDGE_WATCH_MAX_S ceiling now.
        # The cursor is the last turn's ID: `turns_logged - 1` is a count, and an id above it reads as
        # an unread turn, which ends the wait at once.
        def _watch_env(wait_s):
            return {**env, "COMMAND_BRIDGE_WATCH_MAX_S": str(wait_s)}

        def _last_id():
            return api("/status")["last_turn_id"]

        def _reason(out):
            try:
                return json.loads(out or "{}").get("reason")
            except Exception:
                return f"non-json: {(out or '')[:80]!r}"

        r = _sp2.run([sys.executable, "-m", "command_bridge", "watch", "--json", "--session", SESSION,
                      "--since", str(_last_id())],
                     capture_output=True, text=True, cwd=ROOT, env=_watch_env(2))
        print(f"   watch 1 returned: reason={_reason(r.stdout)}")
        time.sleep(0.8)
        check(api("/status")["agent_state"] == "thinking",
              "a watch that RETURNED leaves the agent thinking",
              "the edge that was missing")
        check(page.evaluate("() => (window.__voiceTunnel.orb || {}).label") == "Thinking",
              "and the orb says so without anyone declaring it")

        # ---------------------------------------------------------------- a mute rides back, it does not wake
        # THE MUTE IS REPORTED, NOT A WAKE (stale; the rule changed in cbe5f1c).
        # It used to be the opposite: "whenever I mute or unmute, that resolves the watch". JJ
        # narrowed it: "I'd stop waking on mute and unmute, but keep the wake when you turn the
        # orb on or open the page" — each wake cost a ~50 s re-arm during which his next turn sat unread. So a
        # mute pressed during a wait does NOT end it; it rides back in `changed` (event `control`) on whatever
        # does end the wait — here the timeout. The orb-on wake is pinned by tests/test_watch.py (cbe5f1c).
        import subprocess as _sp
        import threading as _th

        cursor_now = _last_id()
        result = {}
        WAIT_S = 8

        def _blocked_watch():
            t0 = time.time()
            r = _sp.run([sys.executable, "-m", "command_bridge", "watch", "--json", "--session", SESSION,
                         "--since", str(cursor_now)],
                        capture_output=True, text=True, cwd=ROOT, env=_watch_env(WAIT_S))
            result["elapsed"] = time.time() - t0
            result["out"] = r.stdout.strip()

        th = _th.Thread(target=_blocked_watch)
        th.start()
        time.sleep(3)                      # let it be genuinely blocked, not racing the start
        page.click("#mute")
        th.join(timeout=40)
        try:
            woke = json.loads(result.get("out") or "{}")
        except Exception:
            woke = {}
        print(f"   watch 2 (mute pressed mid-wait) returned after {result.get('elapsed', -1):.1f}s: "
              f"reason={woke.get('reason')} event={woke.get('event')} changed={woke.get('changed')}")
        check(result.get("elapsed", 0) >= WAIT_S - 1.5,
              "pressing MUTE does NOT end a blocked watch (cbe5f1c)", f"returned after {result.get('elapsed', -1):.1f}s")
        check(woke.get("event") == "control" and woke.get("changed", {}).get("muted") is True,
              "but it rides back, naming which button moved", f"event={woke.get('event')} changed={woke.get('changed')}")
        nxt = woke.get("next") or ""
        # Assert the PROPERTY, not the wording: the hint must hand back a runnable watch and must
        # never tell the agent to stop. An earlier version of this check pinned the exact phrase
        # "keep watching" and broke the moment the hints became literal commands — which is a test
        # asserting prose rather than behaviour.
        #
        # `watch` is THE command: spec 005 made it smart enough that `drain` was unnecessary rather
        # than renaming it. A tool that keeps teaching a spelling it is retiring is how
        # `--waits 5,3,2` outlived the ladder it configured — and this check made the same mistake in
        # reverse: it pinned `watch --session`, but the CLI's resume hints have all been the
        # session-defaulting `watch --since <cursor>` since 2026-09-04 (cli.py builds them that way),
        # so the assertion asserted a spelling the code had retired. Match the canonical form.
        # ...and since spec 061 FR3 `next` carries the session it came from (`--session orb`, this harness's
        # session, which is not the default), so the check is "a watch on THIS session from a cursor", not
        # one exact spelling (round 3: the old substring could never match `--session orb`).
        check(nxt.startswith("command-bridge watch") and f"--session {SESSION}" in nxt and "--since" in nxt
              and "stop watching" not in nxt,
              "and hands back a runnable watch instead of telling the agent to stop",
              f"next={nxt!r}")
        page.click("#mute")                # back to unmuted for the checks that follow
        time.sleep(0.6)

        # No branch of the hint may ever tell the agent to stop watching again.
        raw = _sp.run([sys.executable, "-m", "command_bridge", "watch", "--json", "--session", SESSION,
                       "--since", str(_last_id())],
                      capture_output=True, text=True, cwd=ROOT, env=_watch_env(2)).stdout
        print(f"   watch 3 returned: reason={_reason(raw)}")
        check("stop watching" not in raw, "no hint tells the agent to stop watching", raw[-90:])

        # ---------------------------------------------------------------- collapse
        #
        # 🔴 A ROW HAS TO EXIST BEFORE THE HEADER CAN BE CLICKED, and until spec 013 it did not
        # have to. `body:has(#log:empty) #collapse { display:none }` has always hidden the toggle
        # over an empty transcript — a control for an empty box is noise — but the read-boundary
        # DIVIDER was a child of `#log`, so the log was never actually `:empty` and the rule never
        # fired here. Spec 013 deleted the divider (the per-turn tick replaced it), and this step
        # started timing out on an element that is correctly invisible.
        #
        # 🎯 **Neither change was wrong and the interaction was invisible to both.** The geometry
        # block below already knew this rule and inserted its own fixture row for exactly this
        # reason; the collapse block was relying on a side effect of a feature in another spec.
        page.evaluate("""() => {
          const d = document.createElement('div');
          d.className = 'row';
          d.textContent = 'collapse fixture';
          document.getElementById('log').appendChild(d);
        }""")
        time.sleep(0.2)
        check(page.evaluate("() => !document.getElementById('log').hidden"),
              "the transcript starts visible")
        page.click("#collapse")
        time.sleep(0.3)
        check(page.evaluate("() => document.getElementById('log').hidden"),
              "tapping collapse hides the transcript")
        # #power, not the orb: in fleet mode the orb has no box at all (06e2a10), the session control does.
        check(page.evaluate("() => document.getElementById('power').offsetHeight > 0"),
              "the session control and its buttons stay")
        check(page.evaluate("() => document.body.scrollHeight <= window.innerHeight + 1"),
              "and the page still fits without a hole where the transcript was")

        top.reload(wait_until="load")
        page = ui_frame(top)
        page.wait_for_function("() => window.__voiceTunnel", timeout=10000)
        check(page.evaluate("() => document.getElementById('log').hidden"),
              "collapsed survives a reload")
        check(page.evaluate(
            "() => document.getElementById('collapse').getAttribute('aria-expanded')") == "false",
            "and the header reports itself collapsed to assistive tech")
        page.click("#collapse")
        time.sleep(0.3)
        check(page.evaluate("() => !document.getElementById('log').hidden"),
              "and it comes back")

        # The toggle is the transcript's HEADER, not a control in the orb's row.
        #
        # A row has to exist first: an EMPTY transcript hides its own header (a control for an
        # empty box is noise), so measuring before anything is said returns a zero rect and every
        # geometry assertion below passes or fails for the wrong reason.
        page.evaluate("""() => {
          const d = document.createElement('div');
          d.className = 'row';
          d.textContent = 'geometry fixture';
          document.getElementById('log').appendChild(d);
        }""")
        time.sleep(0.2)
        # RETIRED (mizar's slot): "the transcript header sits below the control row" and "directly
        # above the transcript", and earlier "centered on the orb". All three measured the single-column page,
        # where the controls, the orb and the transcript stacked down the middle. Since 06e2a10 every
        # page is the fleet home (the controls in the top bar, the transcript in its own column, no orb box),
        # so those rects no longer relate that way; layout.py measures the fleet header and transcript.
        # What still holds anywhere: the toggle says what it opens.
        geo = page.evaluate("""() => ({
          labelled: /transcript/i.test(document.getElementById('collapse').getAttribute('aria-label') || '')
                    && /transcript/i.test(document.getElementById('collapse').title) })""")
        check(geo["labelled"], "the transcript toggle names what it opens, to a screen reader and on hover")

        # ---------------------------------------------------------------- the FIRST TAP
        # A SECOND browser, with Chrome's own fake capture device and NO getUserMedia stub.
        #
        # Every other harness in this repo — this one above, e2e.py, channel.py — replaces
        # `navigator.mediaDevices.getUserMedia` with something that returns a synthetic stream.
        # That is right for testing audio, and it means NONE of them execute the real start
        # path: the permission call itself, the deviceId constraint, the fallback when a
        # remembered microphone has vanished, or `populateMics()`. So "tap to start does nothing"
        # was a failure mode with no coverage at all, which is exactly how it reached a person.
        #
        # `--use-fake-device-for-media-stream` gives a REAL MediaDevices implementation backed by
        # a silent device: real permission grant, real enumerateDevices, real track settings. The
        # audio is worthless and that is fine — this asserts the session STARTS, not what it hears.
        real = browser.new_context()
        rtop = real.new_page()
        rerrors = []
        rtop.on("pageerror", lambda e: rerrors.append(str(e)))
        rtop.goto(f"http://127.0.0.1:{PORT}/?token={TOKEN}", wait_until="load")
        rp = ui_frame(rtop)
        rp.wait_for_function("() => window.__voiceTunnel", timeout=15000)
        check(rp.evaluate("() => (window.__voiceTunnel.orb || {}).label") == "Tap to start",
              "a fresh page invites the first tap")
        rp.click("#power")
        try:
            rp.wait_for_function(
                "() => (window.__voiceTunnel.orb || {}).label === 'Listening'",
                timeout=25000)
            started = True
        except Exception:
            started = False
        seen_label = rp.evaluate("() => (window.__voiceTunnel.orb || {}).label")
        seen_err = rp.evaluate("() => document.getElementById('err').textContent")
        check(started, "TAPPING POWER STARTS A SESSION on a real device path",
              f"label={seen_label!r} err={seen_err!r}")
        # WAIT rather than sample: "Listening" is reached either when frames arrive OR after the
        # 4 s warm-up ceiling, so a single read right after it can legitimately catch zero.
        try:
            rp.wait_for_function("() => window.__voiceTunnel.framesSent > 3", timeout=15000)
        except Exception:
            pass
        frames = rp.evaluate("() => window.__voiceTunnel.framesSent")
        check(frames > 3, "and audio is actually flowing after it", f"frames={frames}")
        check(not rerrors, "no uncaught exception in the start path", "; ".join(rerrors[:2]))

        # ------------------------------------------------- ORB OFF RELEASES THE MICROPHONE
        # Reported live 2026-08-16: "you're hugging the microphone but the orb is off, so there's
        # no point in that... what I did is I closed the tab, but I would like to keep the tab open
        # so that I can just come back and hit the orb again."
        #
        # This is the only harness that can check it, for the same reason it is the only one that
        # can check the first tap: everything else stubs `getUserMedia`, and a stubbed stream has
        # no tracks to end. `micState()` reads the tracks themselves rather than a flag the page
        # sets, because a flag written by the same code that does the releasing would restate the
        # claim instead of testing it.
        # Spec 014 FR2: the session's off switch is the POWER BUTTON. The property under test —
        # that switching off actually ends the microphone tracks rather than merely stopping
        # listening — is unchanged and is still read from the tracks themselves.
        rp.click("#power")
        rp.wait_for_timeout(900)
        tracks = rp.evaluate("() => window.__voiceTunnel.micState()")
        check(tracks == [], "SWITCHING THE SESSION OFF RELEASES THE MICROPHONE",
              f"tracks={tracks!r} — anything but [] means the OS indicator is still lit")
        check(rp.evaluate("() => (window.__voiceTunnel.orb || {}).label") == "Off",
              "and it still reads Off, not back to Tap to start",
              "releasing capture clears `running`; only `everStarted` separates the two")
        check(rp.evaluate("() => window.__voiceTunnel.connected"),
              "WITHOUT CLOSING THE SOCKET — the tab, the session and the URL survive",
              "closing the tab already released the mic; he rejected that, the URL is the cost")
        off = api("/status")
        check(off.get("capturing") is False and off.get("channel_open") is False,
              "and the server is told, so `watch` stops reporting him as listening",
              f"capturing={off.get('capturing')} channel_open={off.get('channel_open')}")

        # ------------------------------------------------- AND THE NEXT TAP PICKS IT BACK UP
        # What this canNOT show: whether a real phone re-prompts for permission.
        # `--use-fake-ui-for-media-stream` auto-grants silently, so a green re-acquire proves the
        # path works and proves nothing about the prompt. That one wants a real device.
        before = rp.evaluate("() => window.__voiceTunnel.framesSent")
        rp.click("#power")
        try:
            rp.wait_for_function(
                f"() => window.__voiceTunnel.framesSent > {before} + 3", timeout=20000)
        except Exception:
            pass
        again = rp.evaluate("() => window.__voiceTunnel.framesSent")
        check(again > before + 3, "TAPPING IT BACK ON RE-ACQUIRES AND STREAMS AGAIN",
              f"frames {before} -> {again}")
        check(rp.evaluate("() => window.__voiceTunnel.micState()") == ["live"],
              "with a live track again")
        check(not rerrors, "and no uncaught exception across the whole off/on cycle",
              "; ".join(rerrors[:2]))
        real.close()

        # A REFUSED microphone must be visible and RETRYABLE. Third context, no fake device
        # flag at all, so the permission is genuinely unavailable.
        denied = browser.new_context()
        dtop = denied.new_page()
        dtop.add_init_script(
            "navigator.mediaDevices.getUserMedia = () => "
            "Promise.reject(new DOMException('Permission denied', 'NotAllowedError'));")
        dtop.goto(f"http://127.0.0.1:{PORT}/?token={TOKEN}", wait_until="load")
        dp = ui_frame(dtop)
        dp.wait_for_function("() => window.__voiceTunnel", timeout=15000)
        dp.click("#power")
        time.sleep(1.2)
        check(dp.evaluate("() => (window.__voiceTunnel.orb || {}).label") == "No mic",
              "a refused tap reads No mic rather than falling back to Tap to start",
              "the ambiguity that cost a live session")
        check(not dp.evaluate("() => document.getElementById('err').hidden"),
              "and the error line explains it")
        denied.close()

        # ---------------------------------------------------------------- the read boundary
        # THE DIVIDER MUST BE ON SCREEN, not one line below the fold.
        #
        # `placeDivider` inserts it AFTER the row that was just scrolled to, so with a
        # scroll-to-the-row policy it was permanently invisible. Reported 2026-08-07: "the text that
        # says claude has read to here is not always displayed... it's below the scroll and I
        # need to scroll to see it."
        page.evaluate("""() => {
          const log = document.getElementById('log');
          for (let i = 0; i < 40; i++) {
            const d = document.createElement('div');
            // `addressed` because a receipt is about HIS turns — he knows what he heard, so agent
            // rows carry none. A fixture of plain rows would have no ticks and the boundary check
            // below would report "not drawn" against a page that is behaving correctly.
            d.className = 'row addressed';
            d.dataset.id = String(i);
            const t = document.createElement('span');
            t.className = 'text';
            t.textContent = 'filler line ' + i + ' with enough text to wrap on a narrow log';
            d.appendChild(t);
            log.appendChild(d);
          }
          log.scrollTop = 0;
        }""")
        time.sleep(0.3)
        # A read receipt is not a new line: it follows the end only for someone already there.
        api("/consumed", {"cursor": 20})
        time.sleep(1.2)
        check(page.evaluate("() => document.getElementById('log').scrollTop") == 0,
              "a read receipt leaves him where he had scrolled up to")
        page.evaluate("() => { const log = document.getElementById('log'); log.scrollTop = log.scrollHeight; }")
        time.sleep(0.3)
        api("/consumed", {"cursor": 39})
        time.sleep(1.2)
        # 🔴 THE READ BOUNDARY IS A PER-TURN TICK NOW, not a divider (spec 013 FR7).
        #
        # The divider marked ONE position for ONE reader, which stopped being coherent the moment
        # three agents shared the log — so it was deleted and every turn carries its own receipt
        # instead: grey when no agent has taken it, blue once it is in one's context.
        #
        # ⚠ **The assertions are the same three questions, asked of the thing that answers them
        # now.** Is the boundary drawn at all; is it visible without scrolling; is the log at its
        # true end. Retargeting them is not weakening them — deleting them would have been.
        seen = page.evaluate("""() => {
          const log = document.getElementById('log');
          const ticks = [...log.querySelectorAll('.row .tick')];
          if (!ticks.length) return { present: false };
          // The boundary is where 'read' stops and 'sent' begins; the last read tick marks it.
          const read = ticks.filter((t) => t.dataset.state === 'read');
          const mark = read.length ? read[read.length - 1] : ticks[0];
          const lr = log.getBoundingClientRect(), dr = mark.getBoundingClientRect();
          return { present: true,
                   states: [...new Set(ticks.map((t) => t.dataset.state))].sort(),
                   visible: dr.top >= lr.top - 1 && dr.bottom <= lr.bottom + 1,
                   atEnd: Math.abs(log.scrollTop + log.clientHeight - log.scrollHeight) < 4 };
        }""")
        check(seen.get("present"), "the read boundary is drawn in the transcript",
              f"tick states: {seen.get('states')}")
        check(seen.get("visible"), "and it is ON SCREEN without scrolling",
              "it used to land one line below the fold, every time")
        check(seen.get("atEnd"), "the log is scrolled to its true end")

        # ---------------------------------------------------------------- the removed line
        check(page.evaluate("() => document.getElementById('state') === null"),
              "the status narration line is gone")
        check(page.evaluate("() => document.getElementById('err').hidden"),
              "the error line is hidden until there is an error")

        # ---------------------------------------------------------------- one row
        # The verbose toggle was RETIRED 2026-09-02 (verbose is the only mode now), so the row's
        # right-hand anchor is the mute button alone; the sameRow / muteFirst ordering checks that
        # keyed off verbose are gone with it. What still matters is that the control row sits above
        # the orb, in the header (spec 014 FR1), close under it and not overlapping.
        # The orb-relative row checks ("above the orb", "close under it", "a cluster no wider than the orb")
        # are RETIRED: since 06e2a10 the orb has no box in fleet mode, which is every page, so they compared
        # against a zero rect. The fleet header's geometry is layout.py's. The picker width still matters.
        width = page.evaluate("""() => ({ mic: document.getElementById('mic').getBoundingClientRect().width })""")
        check(width["mic"] <= 160, "the picker is not the widest thing on the page",
              f"mic={width['mic']:.0f}px")

        browser.close()
finally:
    server.terminate()

print()
print("ALL PASS" if not fails else f"{len(fails)} FAILURES: {fails}")
sys.exit(1 if fails else 0)
