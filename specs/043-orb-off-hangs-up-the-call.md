---
id: "043"
title: The orb off hangs up the call, so the car and the phone let go
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in f45d615; AC1-AC3 pinned (ProtocolTest), refined by 978fb48. AC4 manual"
blocked_by: []
blocks: []
---

# The orb off hangs up the call, so the car and the phone let go

## Overview

The app's voice service opens a VOICE_COMMUNICATION recorder and puts Android in
MODE_IN_COMMUNICATION with a communication device. To the phone, and to a car over Bluetooth HFP,
that IS a phone call. Turning the orb off only flipped the channel flag, so the call stayed up: JJ,
voice, 2026-10-10: *"whenever I turn off the orb on the new Android app, it's still holding like an
audio channel or something because the phone still thinks I'm on a call. And the car Bluetooth
infotainment system still thinks I'm on a call. But when I turn the orb off, what I want is to close
all those channels. So that I can continue listening to music or doing other stuff in the car."*

So the call resources are held only while the channel is open. The connection (socket, foreground
notification, wake lock) stays up with the orb off, so held clips, `say --notify` and "Heard you"
keep working, and turning the orb on takes the call back exactly as Start does.

> **Completion rule:** not complete until every acceptance criterion is verified. What only the car
> and the phone can show is JJ's manual check.

## Functional requirements

- **FR1 — Off lets go of everything call-shaped.** Whenever the channel closes, by his tap in the app
  OR a `channel` false from the server, the service cuts playback (the voice-call AudioTrack is
  released by the player), stops and releases the AudioRecord, clears the communication device,
  returns the audio mode to MODE_NORMAL and stops following device changes. The app holds no audio
  focus, so there is none to abandon.
- **FR2 — On takes it back like Start.** When the channel opens, routing first (call mode + the
  remembered or automatic output), then the microphone — the start path's own order.
- **FR3 — Idempotent and race-safe.** One function (`syncAudio`) applies only the difference between
  what is held and what the channel wants (`CallHold.plan`), always on the main thread, so a repeat
  is a no-op and two quick taps converge on the last state. The capture thread is joined before its
  recorder is released, and each recorder has its own stop flag.
- **FR4 — Differs from the page on purpose.** The page keeps its mic on a broadcast close (that mic
  answers only a tap on its own device). The app lets go on any close: with the channel shut its mic
  sends nothing, so holding it only keeps the car on a call. A broadcast is adopted, never echoed.
- **FR5 — Honest `capturing`.** His tap sends `capturing` (mic actually held) then `channel`, the
  page's order; a reconnect with the orb off asserts `capturing: false`.
- **FR6 — No route while off.** Picking an output on the caret with the orb off remembers it and sets
  no communication device; it applies when the channel reopens.
- **FR7 — Version** 0.7.1 (versionCode 9).

## Acceptance criteria

- **AC1** `CallHold.wanted`/`plan`: off releases mic then route; on routes then opens the mic; a
  partly held call is finished either way (Kotlin unit test).
- **AC2** Applying a plan twice is a no-op; a run of quick toggles converges on the last state with no
  double acquire or double release (Kotlin unit test).
- **AC3** `SessionFlags.onConnect` claims `capturing` only with the channel open (Kotlin unit test).
- **AC4 (JJ, phone + car)** Orb off in the app: the phone and the car drop the call and music
  resumes; a held clip still waits and `say --notify` / "Heard you" still arrive. Orb on: the car
  shows the call again and voice works both ways. The same from the laptop page's orb.
