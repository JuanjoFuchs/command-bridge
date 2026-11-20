---
title: Page and audio harnesses
description: Which script verifies which part of the phone page or the audio path, why each exists, and which are safe to run during a live session.
applies_to: command_bridge/web/index.html, scripts/canvasstays.py, scripts/layout.py, scripts/bargein.py, scripts/voicecheck_replay.py, scripts/orbstate.py, scripts/lanestrip.py, scripts/devicepills.py, scripts/channel.py, scripts/repotree.py, scripts/crewstrip.py, scripts/framewidth.py, scripts/saymargin.py, scripts/canvasempty.py, scripts/wakelook.py
read_before: changing what opens or closes the canvas, the page's geometry, the orb, the lane strip, the device pickers, the channel controls, barge-in, the repo canvas's layout, the bottom agent-state strip, or how the canvas loads and reconnects
---

# Page and audio harnesses

The unit tests and `scripts/e2e.py` cannot see most of what a person experiences on the page. Each
harness below covers one of those blind spots. **Safe during a live session:** only `lanestrip.py`,
`devicepills.py`, `repotree.py` and `crewstrip.py` — they start no command-bridge server and assert
that they didn't.

## Size or position — `python scripts/layout.py`

For anything in `command_bridge/web/index.html` that affects SIZE or POSITION. Asserts the page
never outgrows the viewport and the newest row is on screen, at five viewports. The unit tests and
e2e both pass while the bottom of the transcript is cropped off a phone — geometry is invisible to
them.

## Barge-in and the voiceprint gate — `python scripts/bargein.py`

Drives the real socket with his recorded speech AND the agent's own TTS. Both directions matter: a
tunnel you cannot interrupt is annoying, one that stops on any noise is unusable. **Needs the real
voiceprint gallery** — it lives in the session dir, so isolating COMMAND_BRIDGE_DIR isolates his
identity and every score comes back 0.0.

## What counts as him speaking, noise or voice — `python scripts/voicecheck_replay.py noise|speech`

For `voicecheck.py` and `reply_held`: the `say` refusal, the clip hold, a `--reply` watch. Nothing that keeps his
words reads them: `talking` and `speaking_now` stay on energy for a restart, a session switch and a mute. Replays
his real audio through the real `_on_audio`, with no server and only the recognizer stood in for: `noise` over
the kept empty-ASR clips (how many count as him), `speech` over the session WAVs against their logged turns (false
negatives by count, and the lag), on the real turn model. It prints numbers only and is safe during a live session.
**`tests/test_voicecheck_replay.py` and `tests/test_voicecheck_keeps_his_words.py` need a corpus outside the repo
and SKIP without one**, so a green run that skipped says nothing about real audio: `python
scripts/voicecheck_replay.py build --out <dir>`, then `COMMAND_BRIDGE_VOICE_CORPUS=<dir>`; the tests pick their
turns from whatever that build holds. `--live-wav <copy of main.wav> --t0 <n>` adds his turns on the mic he's on
today (optional; the copy needs `main.jsonl` beside it). In a worktree, point
`COMMAND_BRIDGE_MODELS_DIR` at the main checkout's `models/`: a worktree's is empty, and the turn model silently
isn't there. Copy `main.wav` before you need it: it's rewritten every time a
page reconnects, while the turn clock runs on, so its log is only on its clock with `--t0`. The replay
measures that drift and excludes a WAV that's off it; `demo.wav` is.

## The orb — `python scripts/orbstate.py` (`--update` to re-bless the snapshot)

For what the ORB SAYS, or when its elapsed-seconds clock runs — `orbView`, `applyOrb`, the
agent-state handler, or anything on the server that publishes `agent_state`. Sweeps all 384
combinations of running x phase x channel x mute x playing x agent-state through the PURE reducer,
diffs them against `tests/golden/orb-states.json`, then drives the real transitions. **The orb is a
pure function of a model — do not write a label or a class outside `applyOrb`.** It read "Thinking"
with no clock because four handlers painted it independently, and nothing in the suite could see
that.

## The lane strip — `python scripts/lanestrip.py`

For who is in the meeting, which lane is live, the waiting mark, or per-lane state (`lanesView`,
`applyLanes`). Sweeps every shape of the PURE `lanesView` (lane count x live lane x waiting depth x
per-agent state), then drives the real page through its own message handler with a stubbed socket.
**`applyLanes` is the only thing allowed to paint a chip**, exactly as `applyOrb` is for the orb and
for the same reason: the orb once read "Thinking" with no clock because four handlers painted it
independently. **No strip is shown below two agent lanes** — one agent plus `everyone` is the same
destination twice, so a solo session's layout is unchanged. Like `devicepills.py` it starts **no
command-bridge server** and proves it, so it is safe to run during a live session.

## The device pickers — `python scripts/devicepills.py`

For which pills are on screen, the alias-collapsed device count, or the route readout beside them
(`pillsView`, `applyPills`, `distinctDevices`). Sweeps all 64 enumeration shapes through the PURE
`pillsView`, then drives the real page in a browser with a stubbed `enumerateDevices` — which is how
the ANDROID case gets tested with no phone in the room. **No pill may be on screen with fewer than
two choices, and `applyPills` is the only thing allowed to assign one's `hidden`.** Chrome lists one
physical device up to three times (`default`, `communications`, real), so a row count says two where
there is one choice — the alias collapse is the whole rule. It starts **no command-bridge server** (a
static server on an ephemeral port) and asserts that it didn't, so it is the one page harness that
is safe to run during a live session.

## The repo canvas's sunflower | tree layout — `python scripts/repotree.py`

For how the repo canvas lays out a repo's files: the tree (`fleetTreeLayout`, spec 046), the
sunflower seats, the sunflower|tree toggle and its remembered pick. Sweeps the PURE tree layout over
fixtures (no overlapping dots, single-folder chains collapsed, folder pies equal to the sum of their
files, exactly one highlighted root-to-file path), runs the same checks on doctored layouts that must
fail, then drives the real page (static server, `?mock=fleet`) through its own handler and toggle,
including storage that throws. Like `devicepills.py` it starts **no command-bridge server** and
proves it, so it is safe during a live session. It also drives the **work view on a phone in portrait**
(`?mock=workview` at 390x844): the agent tree as one row of dots along the top of the repo canvas
(`wvBandOrder`, `wvBandPlace`) in reading order, the header with its wordmark, each dot's state / held
clips / live ring, every repo below the row, each agent's file lines starting at its dot, a tap on a
lead switching (and any dot naming itself), and landscape putting the tree back on the left. **The tree column
scrolls on a landscape phone** (844x390, 915x412, 667x375 with 6, 11 and 16 lanes; mizar, 2026-11-07): real touch
through CDP reaches every lane and a tap switches to it, the drag moves no page, repo canvas or agent canvas, the
repo canvas's own pan and pinch still work, an open agent canvas sits right of the column which still scrolls and
taps, and the scroll survives a lane switch and a reload (`column-*.png`). Desktop 1440x900 and portrait 390x844
write their card boxes to `unchanged-*.json` beside `unchanged-*.png`, to diff against a run on main.

## The bottom agent-state strip — `python scripts/crewstrip.py`

For the 34px strip along the bottom of the fleet view (spec 052): one row per lane, working solid,
idle dashed, waiting on him dotted (`crewState`, `crewOrder`, `crewRuns`, `fleetCrewStrip`). Checks
the pure functions against hand-worked answers, then renders `?mock=crew` and reads the strip's own
canvas pixels back, row by row, classifying solid / dashed / dotted and the lane colour — the strip is
canvas, so the DOM cannot see it. Its pixel classifier is run against doctored rows that must fail.
Static server on an ephemeral port, **no command-bridge server**, so it is safe during a live session.

## Frame width per device, and whose legibility reading counts — `python scripts/framewidth.py [--shots DIR]`

For the markdown measure (`.md` max-width in `canvas/page.py`), `fitScaleFor`, or which page's
`/placed` report a `say` is gated on. Renders the real page at 1440x900 and 390x844: a prose frame must
span the width a 1:1 `look` shows on EACH screen, a phone whose canvas is closed must not overwrite the
open computer's reading, and a long document's reported `fit_scale` must equal the camera's zoom after
`look`. Starts its OWN server (port 8799, scratch session dir, token `probe`).

## When the canvas opens and closes, and what `canvas_view` reports — `python scripts/canvasstays.py [--port 8788] [--shots DIR] [--only A,V] [--rest-s 65]`

For `openCanvas`/`closeCanvas`, `canvasShow`, `clipShow`, `autoCanvasOnClip`, anything that could close the canvas on
his speech, a turn or a clip's end (JJ, 2026-11-06: "the canvas hides when I speak"), and the page's report behind
`canvas_view` (`sendPageView`, `focusedFrameOf`, `handle_page_view`). A real server, real clips (SAPI), real clicks, a
turn through the page's own message handler, and what is checked is what the page shows: the class, the iframe's size,
the camera's transform. Open through his speech, a turn, a plain clip and after it, with the camera unmoved; `say
--show`; `canvas close` on and off his lane; his tap both ways; a lane switch and back; a held `--show`; a lane's last
frame leaving; orb off and on; two pages; `?spectate`; desktop and 390x844 (`desktop-open.png`, `phone-open.png`,
`phone-closed.png`: open them); a worker under a lead. **Phones, portrait and landscape** (scenario P, `phone-<shape>-*.png`):
the open canvas clear of the lane row, a real click on a dot or card switching his lane with the canvas following, the
close control reachable, one tap back to the transcript. **His fingers** (scenario T): real multi-touch, one finger
pans and never zooms, two zoom about their midpoint, on both canvases, and still so after a frame re-rendered under
his finger (it left a ghost finger in the pinch tracker: JJ 2026-11-07, "if I just move with one finger, it zooms"). **A real pushed `reload`** (scenario L) of the UI frame and of
the canvas iframe, from a COPY of the code so there is a real change on disk: same open state, lane, frame and camera,
`canvas_view` true after it, the shell and socket untouched; and a restart; and a landscape phone's scrolled tree
column kept where it was through a pushed reload (L18). **Closed after a `say --show` was sent**
(D7, D8): his tap before the first word and `canvas close` right after `say` returns, each watched in real time past the
clip's end, because rules run off a clip's END, seconds after `say` returns. Escape from both documents (X). The frame he
was reading going away (Y). The frame he is plainly looking at staying named (W). `canvas_view`: tap, pan, zoom-out, a
refused `say`, an accepted `say --show` before it lands, a spoofed `cb-view`, a report held back on the wire, a hidden tab,
a closed tab, two pages, a page loading, a plain headless page, and the page's report rate during a flight and at rest
(`--rest-s`). **His page is told it is no robot** (`navigator.webdriver`, the user agent): an untreated headless
page never reports, which is also why `shot` does not count. Starts its OWN servers (ports 8788 and 8793, or `--port` and
`--reload-port`, scratch session dirs, token `probe`). Not safe beside another run on those ports.

## A look while his screen is off — `python scripts/wakelook.py [--port 8791] [--relay-port 8796] [--only K1,K3] [--mode tab|app|both]`

For anything that moves the camera or (re)connects the canvas: `flyTo`, `lookAt`, the `replay` of a lane's last look
(`canvas.last_look`, `replayIsNews`, the UI frame's `uiLooks`), the canvas iframe re-pointed on wake (`onUp`). JJ,
2026-11-07 12:19:54 and 13:41:33, his phone asleep: "You didn't focus the frame", "your frames don't focus". His page
reaches the server through a raw-socket relay that really cuts every stream and the voice socket, and every document
is put to sleep by an init script: `hidden`, `visibilitychange`, animation frames held, timers throttled (`tab`) or
paused (`app`, the WebView in the background). Headless Chromium cannot do either itself. A look delivered while
asleep, one sent while away, several, one before and one after, his pan and his close kept, a later look opening what
he closed, a `say --show` clip replayed after wake, `canvas_view` on each. **An answer counts only once held for 3 s,
8 s after the wake**: the UI frame re-points the canvas when its stream returns, and the new document boots on the
default camera until its `sync`. Starts its OWN server (port 8791, scratch session dir, token `probe`).

## A `say --show` against his board — `python scripts/saymargin.py [--runs 5] [--out FILE] [--refusals] [--synth-ms N]`

For when a clip's frame moves (`look_for_clip`, `clipShow`, the `cb-clip-lead` hold, the say gate). The real CLI, a real
server and a real page, with a fake mic. Reports how long before the first word the camera stopped moving, sampled every
16 ms inside the canvas and stamped against the audio start, for a closed canvas, an open one on another frame, a frame
in view, a held clip on his switch-back, inline marks, `--verify`, and a clip queued behind another. `--refusals` instead
asks whether a refused say left the page as it was. **Compare against a clean checkout of main in the same conditions:**
the margin includes the clip's synthesis, so CPU kokoro reads seconds where the live GPU reads a fraction of one, and
`--synth-ms 30` (a tone in place of synthesis) is how to see the fast path, where a look and its clip are closest. Starts
its OWN server (port 8786 or `--port`, scratch session dir, token `probe`), kokoro on CPU from the main checkout's models.

## The session picker — `python scripts/sessionpicker.py [--shots DIR]`

For the header's session pill and anything a session switch re-points (spec 059): `/history`, `/lane`,
the canvas iframe and its `/events`, the `resync` for the cards. Starts its OWN server (port 8799,
scratch session dir, token `probe`) and drives two real sessions through a headless page: switch
time, each session's transcript and canvas frames, a refusal while he speaks, a CLI-side switch
arriving as the server's push, and that the shell, the UI frame and the voice socket never reload.
`?mock=sessions` renders the pill with two sessions for a `command-bridge shot --url`.

## An empty canvas, and whether the page tells the truth about it — `python scripts/canvasempty.py [--only C1,C4] [--session-dir <scratch copy>] [--shots DIR]`

For the canvas's load path: its vendored libraries (`CB_LIBS`, `web/vendor/`), its own stream (`stream`, `checkStall`),
what the empty state says (`emptyView`, `paintEmpty`), how a degraded frame recovers (`showSource`, `repaintDegraded`),
the watchdog (`CB_CANVAS_FAILED`) and a chart's rows (`applyRows`, `rowsWaiting`). JJ, 2026-11-06 10:31:34: "So the
canvas is open, but it says nothing drawn yet." On the real page: a library missing, corrupt or truly stalled, and
frames appear anyway, then draw properly once it's back. "Nothing drawn yet" only on a lane with no frames, never while
loading, mid lane-switch, or opened mid-load. A server restart and a pushed reload. The canvas's own `/events` refused,
its stream cut, its script crashing on load or in `sync`. A frozen connection found, a dead one backed off from, a slow
frame not mistaken for either, measured as reopen and reload counts at the relay. Bars on a chart fed through `--rows`.
**Healing needs no reconnect** (C8): a library missing or hung, then served, and its frames draw within seconds on a page
whose one canvas stream is never reopened (mizar: "stream healing needs a reconnect"); one missing for good backs off
(`LIB_RETRY_MS` to `LIB_RETRY_MAX_MS`), and a healthy page asks for none again.
Shell and UI frame never navigate; that detector is run against a real shell reload, which must fail it. Starts its OWN
server (port 8797, scratch session dir, token `probe`) behind a relay on 8798; it stops the server when it ends, so
never kill a run mid-way with that port in demand. `--session-dir` runs on a scratch COPY of his frames and refuses the
live folder. **Open the shots:** a canvas that is closed passes every DOM check, which is why each "frames appear" also
needs the iframe to have a size on screen. **The canvas's stream is what's tested, alone:** the UI frame re-points the
iframe when its own stream recovers, so a fault on all three streams hides whether the canvas recovers by itself.

## Orb, mute, the channel, the speaking signal — `python scripts/channel.py`

For those controls in `command_bridge/web/index.html`. Drives them through a real socket. Every one
of them needs `running`, which needs a `getUserMedia` grant a headless run cannot produce — so
without this the controls a person actually touches are the least tested part of the page.
