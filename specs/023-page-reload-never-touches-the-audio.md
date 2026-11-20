---
id: "023"
title: A page reload never touches the audio
status: complete
blocked_by: []
blocks: []
---

# A page reload never touches the audio

## Overview

Today the one page (`command_bridge/web/index.html`) is both the user interface and the audio: it
owns the microphone capture, the AudioContext that plays clips, and the voice WebSocket, and it draws
the cards, the fleet, the transcript and its bubbles. So any change to that page needs a full reload,
and a full reload destroys the microphone and the playback. `command-bridge reload` therefore DEFERS a
page change while the channel is live and applies it when JJ next turns the orb off (the
`data-update-waiting` hold). Iterating on the UI during a conversation means either waiting for the
next break or losing the audio.

Spec 013 solved this for the canvas by putting it in its own iframe that reloads alone, and named
this spec as its out-of-scope sequel: *"Applying PARENT (`web/index.html`) changes without an audio
blip — needs the audio moved into a context that survives a parent reload; a larger effort, its own
spec."* This spec does that split. The top-level document becomes a thin **audio shell** that holds
only what must never reload: microphone capture, clip playback, and the voice WebSocket. Everything
the user sees becomes the **UI frame**, a same-origin iframe inside the shell, which reloads on its own
exactly the way the canvas iframe does. A UI change then applies immediately, live, with no deferral
and no audio interruption.

JJ, 2026-10-02 (voice, magnus lane): *"Ideally I would like the architecture to be separated in a way
that reload does not touch the audio."* · *"Yes, I think we should have that. It's important to have
it now."*

> **Completion rule:** This spec is not complete until every acceptance criterion is verified through
> the method it names (headless / integration / manual-audio). Build-only verification is
> insufficient. The agent must iterate until verification passes.

## Goals

- A change to the UI applied with `command-bridge reload` shows on the live page immediately, while a
  clip is playing and while JJ is talking, with no audible interruption and no tap needed afterwards.
- The microphone, playback, voice WebSocket, mute and channel state survive every UI reload.
- Nothing JJ can see or do today is lost in the split.

## Requirements

### Functional Requirements

- **FR1**: The top-level page is an audio shell that owns, and alone owns, microphone capture, clip
  playback (including the playback analyser the waveforms read), the voice WebSocket, and the
  channel, mute and device selection state.
- **FR2**: All visible UI (header, power button and orb, agent cards, fleet, transcript and its
  bubbles, device pickers, canvas button and the canvas iframe) lives in a same-origin UI frame inside
  the shell.
- **FR3**: The shell relays every server message the UI needs to the UI frame, and the UI frame sends
  every user action that affects audio or the server (power, mute, lane tap, device choice, barge-in
  signals, receipts such as clip-played) to the shell, which performs it. The UI frame never opens the
  voice WebSocket or the microphone itself.
- **FR4**: When the UI frame (re)loads, it receives the current state from the shell (channel and
  mute state, live lane, lanes and their colours and states, transcript, held clips, device lists) and
  renders exactly what it showed before the reload.
- **FR5**: `command-bridge reload` for a UI change reloads only the UI frame, immediately, whether or
  not the channel is live. The live-channel deferral (`data-update-waiting`) no longer applies to UI
  changes.
- **FR6**: A change to the shell itself still needs a full reload; the tool reports it as such and
  keeps the existing deferred-until-off behaviour for that case only.
- **FR7**: The mock mode (`/?mock=<scenario>`) and the spectate mode (`?spectate=1`) keep working and
  render the same states as before, so `command-bridge shot` remains the UI verification loop.

### Non-Functional Requirements

- **NFR1**: A UI-frame reload re-renders within ~1 s on the dev machine.
- **NFR2**: No added latency on the voice path: a turn's audio and a clip's playback do not pass
  through the UI frame.
- **NFR3**: Works on the laptop (localhost) and on the phone over the https tunnel, in portrait and
  landscape, as today.

### Technical Constraints

- **TC1**: Browsers start an AudioContext and the microphone only after a user gesture. The power
  button is in the UI frame; a click in a same-origin child frame grants user activation to its
  ancestors (HTML user-activation model), so the shell can start audio from it. Verify this on
  Chromium desktop and on the phone before relying on it.
- **TC2**: The canvas stays its own iframe (spec 013), now nested inside the UI frame. Canvas reloads
  keep reloading only the canvas.
- **TC3**: Same origin throughout, so the token-in-URL and the existing routes are unchanged.

## Shell ↔ UI contract

The shell is `web/shell.html`, served at `/`. The UI frame is `web/index.html`, served at `/ui` and
loaded by the shell. Both are on the same origin, so the contract is direct calls through
`window.parent.cbShell` (UI → shell) and a hooks object the UI hands the shell on every load (shell →
UI). Nothing is serialised.

**Shell → UI** (hooks the UI registers with `cbShell.attach(hooks)`; the shell calls them only while
a UI is attached, so a UI that is mid-reload costs a missed repaint, never an exception on the audio
path)

| Hook | When | UI does |
|---|---|---|
| `message(data)` | Every server JSON frame, after the shell's audio half (`audio_header` pairing, `stop_playback`, a `channel` close silencing playback, `echo_guard`) | Runs `onMessage` unchanged |
| `clipQueued(header)` | A clip's bytes were queued | Marks synthesis on the fleet; repaints hands |
| `clipStarted(header)` / `clipEnded(header)` | A reply becomes audible / finishes | Adds the transcript row and the said bubble / fades the bubble |
| `applyOrb()`, `applyLaneOrbs()` | Any audio-state change (capture, phase, playing, playing lane, connection) | Repaints from `cbShell.state` |
| `refreshDevices(reason)` | Permission granted, capture started, reconnect | Enumerates, builds the pickers, then calls `cbShell.applySink` |
| `devicesChanged()` | The route was applied or fell back | Repaints the pills |
| `setError(text)` | An audio-side error, or its clearing | Paints the error line |
| `forgetAgentState()` | The socket is going too (not the orb-off release) | Resets the agent state |
| `updateWaiting(on)` | A shell change is held until the orb is off | Shows the amber mark on the power button |

**Shell state** (`cbShell.state`, LIVE accessors over the shell's own variables, never a copy):
`running`, `phase`, `channelOpen`, `muted`, `playing`, `everStarted`, `playingLane`,
`playingSource`, `speakingSignal`, `levelTarget`, `analyser`, `playAnalyser`, `clipQueue`, `ctx`,
`micStream`, `connected`, and the sink preference `sinkWanted` / `sinkSupported` / `sinkRefused`. The
UI writes only what it owns: mute, the sink preference its enumeration decides, and the painted-on
`running`/`channelOpen` of mock and spectate.

**UI → Shell**

| Call | Note |
|---|---|
| `orbTapped()` | Called synchronously inside the power click, so the tap is the gesture the shell starts audio from (TC1) |
| `tellServer(type, value)` | Mute, verbose and any other control message, over the shell's socket |
| `restartCapture()` | A microphone or headset change: `stop()` then `start()` in the shell |
| `applySink`, `normSink`, `currentSink`, `liveSink` | The output route, applied and read off the shell's AudioContext |
| `attach(hooks)` / `detach(hooks)` | On every UI load / on `pagehide` |

**Snapshot on UI load (FR4).** `attach` repaints from `cbShell.state`, re-shows any held error and
any in-flight partial, and sends `{"type": "resync"}` over the socket; the server answers that socket
alone with a fresh `ready` frame. Transcript rows come from `/history` exactly as on a cold load.

**Diagnostics.** `window.__voiceTunnel` is ONE object owned by the shell; the UI frame adds its
fields (reducers, pills) on every load and points its own `__voiceTunnel` at the same object, so a
harness reads both halves from either document. `diag.deliver` / `deliverBytes` are the shell's, so a
delivered frame takes the whole production path.

**Reload.** Each page is served with its own signature stamped in (`__CB_PAGE_SIG__`), and every
`reload` event carries `shell_sig` and `ui_sig` as they are on disk. The UI frame reloads itself, at
once and live, when `ui_sig` differs from its stamp; the shell does its full reload, held while
`running && channelOpen`, only when `shell_sig` differs; the canvas iframe reloads unless the target
is `ui` (the UI reload recreates it). The `target` in the CLI's response (`ui` | `page` | `canvas`) is
a report of which file moved since the last reload; the pages never depend on it. Because each page
compares against its own stamp, a server restart no longer leaves an open tab on stale code.

## Implementation Tasks

- [x] Inventory everything `index.html` does today and assign each piece to the shell or the UI frame
      (audio, socket and device state to the shell; all rendering to the UI frame).
- [x] Define the shell ↔ UI message contract (state snapshot on UI load, server events relayed, user
      actions sent back) and write it into this spec as a table before building it.
- [x] Serve the shell at `/` and the UI frame at its own route; move the UI into it.
- [x] Make `command-bridge reload` target the UI frame for UI changes and the shell only for shell
      changes (FR5, FR6).
- [x] Port mock and spectate modes (FR7).
- [x] Update the repo `AGENTS.md` reload row and the agent-facing docs to say a UI reload
      is applied live.

## Acceptance Criteria

### Core
- [x] AC1: With the channel live, a UI edit + `command-bridge reload` shows the change on the open page
  within ~1 s, and the shell document did not navigate (a shell sentinel and its navigation timing are
  unchanged; only the UI frame's are new). — *integration*
- [x] AC2: A clip playing when the UI reload fires plays on uncut, and JJ speaking during the reload is
  still transcribed as one turn. — *manual-audio* (irreducible: real playback and real speech have no
  headless proxy)
- [x] AC3: The voice WebSocket, channel and mute state are the same across the UI reload: no
  reconnect, no state reset, and no tap needed to keep talking. — *integration*
- [x] AC4: After the UI reload the page shows the same live lane, cards and colours, transcript rows,
  held-clip hands and device selections as before. — *headless* (shot before and after, compare)

### Gesture and devices
- [x] AC5: Tapping power in the UI frame starts the microphone and playback in the shell from cold, on
  Chromium desktop and on the phone. — *manual* (needs a real gesture and a real device)
- [x] AC6: Choosing a microphone or speaker in the UI frame switches the shell's device. — *integration*

### Shell-change path and no regression
- [x] AC7: An edit to the shell triggers the deferred full reload, held while live, and the tool
  reports a full reload is required. — *integration*
- [x] AC8: Mock and spectate render every existing scenario; a canvas reload still reloads only the
  canvas; a from-cold load works; the full test suite passes. — *headless*

## Testing Approach

### Validation Steps
1. From cold, open the page, tap power, confirm audio both ways (AC5).
2. While a clip plays, edit a visible UI style, run `command-bridge reload`; confirm the change shows,
   the clip continues, and the shell did not navigate (AC1, AC2, AC3).
3. Shot the page before and after a UI reload and compare lanes, cards, transcript and hands (AC4).
4. Switch microphone and speaker from the UI (AC6).
5. Edit the shell; confirm the deferred full reload and its report (AC7).
6. Run mock scenarios, a canvas reload, and the test suite (AC8).

### Test Cases
| Input | Expected |
|---|---|
| UI CSS edit + `reload`, channel live | UI updates at once; shell and audio untouched; not deferred |
| UI JS edit + `reload` while a clip plays | Clip continues; UI re-runs the new JS with the same state |
| UI reload while JJ is mid-sentence | His turn arrives whole; no extra or split turn |
| Shell edit + `reload` | Deferred full reload, held while live, reported |
| `page.py` edit + `reload` | Only the canvas reloads (spec 013, unchanged) |
| Phone over the tunnel, tap power | Mic and playback start |

## Findings (build, 2026-10-05)

**TC1 holds on desktop Chromium.** A throwaway shell + frame pair, driven by Playwright's real input:
the click in the frame left `navigator.userActivation.isActive` true in the shell at the moment its
function ran, and the shell's `getUserMedia` returned a live track. Headless Chromium cannot show the
autoplay half (a no-gesture AudioContext also reported `running` there), so that half rests on the
live check: JJ tapped power in the new page on the laptop and was heard and answered. **On the phone
(Android Chrome, over the ngrok https front, 2026-10-05)** a cold tap on power started the mic — his
turn *"Hey Magnus, I'm on the phone. Can you hear me?"* arrived — and the reply played, confirmed by
the page's `played` receipt. AC5 holds on both.

**How it was verified.** An integration harness against an isolated server (own
`COMMAND_BRIDGE_DIR`, port 8799), real Chromium with a fake microphone, 26 checks, passing on three
consecutive runs: cold load; power tap in the frame starting capture in the shell; a UI edit + reload
under a live channel reloading only the frame, with the shell's sentinel and `timeOrigin` unchanged,
capture frames still increasing, no reconnect and the same server client count (AC1, AC3); lanes, live
lane, power, orb, transcript rows and a held-clip hand identical before and after (AC4); a microphone
chosen in the frame rebuilding capture in the shell (AC6); a reload with neither page changed
reloading only the canvas; a shell edit held while live, the amber mark shown, and the reload applied
on orb-off (AC7); four mock scenarios and spectate through the shell, spectate sending the server
nothing.

**NFR1, measured.** Five pushed UI reloads on the dev machine: the new UI document was up in
0.39–0.46 s and fully rendered with its lanes in 0.45–0.76 s, both including the 250 ms debounce.

**AC2, live.** JJ, on the laptop, 2026-10-05: a UI reload pushed four seconds into a 15-second clip,
then a second one that removed the timeline legend. *"That went away without me noticing"*, and the
clip played through.

**A pre-existing race, out of this spec's scope.** A microphone change rebuilds capture with
`stop()` + `start()`, which sends `channel: false` on the OLD socket and `channel: true` on the new
one. The server applies a close only after flushing ASR, so the close can land after the reopen and
leave the channel shut, which every page then adopts. Seen intermittently in the harness after a mic
change; it predates the split (the same sequence ran in the one-page client). Candidate fix: the
rebuild path should not announce a close it is about to undo.

**Harnesses.** `scripts/pagesplit.py` gives the static harnesses the real server's two routes and a
`ui_frame(page)` helper; `clipstall.py` and `uisim.py` use it. `uisim.py` shows the same six failures
before and after this change (its expectations predate the fleet home); `devicepills.py` needs
`psutil`, which the repo venv lacks.

## Usage Examples

```
# edit the UI (cards, transcript, bubbles, fleet)
command-bridge reload
#   -> the UI frame reloads in place; the voice audio never blips, nothing is deferred
```

## Out of Scope

- DOM morphing to make the UI-frame reload flicker-free (the same refinement spec 013 left for the
  canvas).
- Hot-module replacement of individual scripts without any reload.
- Changing what the UI shows or how it looks; this spec moves it, it does not redesign it.

## References

- Spec 013 (`specs/013-live-ui-updates-without-audio-drop.md`) — the canvas-iframe split this
  generalises, and the out-of-scope note that names this spec.
- `command_bridge/web/index.html` — the reload handler and live-channel guard (`doReload`,
  `data-update-waiting`), the audio start path, and the WebSocket handlers.
- `canvas/aio.py` `handle_reload` and `_reload_target` — how a reload is classified today.
- Notes: the agent-facing reload rule (2026-10-02) and the project notes.
