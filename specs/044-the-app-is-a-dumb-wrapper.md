---
id: "044"
title: The app is a dumb wrapper; behaviour ships from the server
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in df6fdbd (server + page) and 776973c (app 0.8.0); AC1-AC7 pinned (tests/test_native_primitives.py, PrimitivesTest). AC8 manual"
blocked_by: []
blocks: []
---

# The app is a dumb wrapper; behaviour ships from the server

## Overview

Every behaviour change to the phone has meant a new APK, a copy to the Drive and an install on his
phone: spec 040's "Heard you" notification and spec 043's orb-off hang-up were both pure POLICY (when
to notify, when to hold the call) that happened to be written in Kotlin. JJ, voice, 2026-10-10:
*"I would like to architect this thing in a way that we don't need so many Android app updates and it
can be controlled by the thing inside... so that the APK is just a dumb wrapper."* · *"I'm going to
skip that version [0.7.1] in favor of this new architecture... Start building it."*

So the app keeps only what Android forces to be native, exposed as a small, versioned set of
**primitives**, and the server — which already holds the session, the channel and every turn —
decides when to use them. The page is already served, so the orb and the output caret move to it.

The policy lives in the SERVER, not in the page's JavaScript: the page runs in the activity's
WebView, which Android throttles or destroys once he leaves the app, while the voice service's socket
stays up in the car with the screen off. The server is the one place that is awake whenever the app is.

> **Completion rule:** not complete until every acceptance criterion is verified. What only the
> phone and the car can show is JJ's manual check.

## What stays native, and why

| Primitive | Why it cannot be served |
|---|---|
| Microphone capture (AudioRecord) | Only native code can capture with the screen off / another app in front |
| Playback (AudioTrack, VOICE_COMMUNICATION) | Same; and the echo canceller needs the voice-call stream |
| Audio mode + communication device | AudioManager is not reachable from a page |
| Foreground service, wake lock, keep-screen-on | OS lifecycle; Android 14 lets only a visible app start a mic service |
| Notifications (two channels: `alert`, `quiet`) | Posting needs the app; a channel's sound is fixed at creation |
| Socket, reconnect, path pick (spec 034), pairing storage | Must run with no page loaded |
| The playback gate on a closed channel, receipts, `clip_played` | Transport: the second lock spec 036 asked for, not a decision |

## Functional requirements

- **FR1 — The handshake.** The app's `hello` carries `native: {protocol: 1, ops: [...], app:
  <versionName>}`. The server answers in `hello_ack` with `native: {protocol: 1}` only when it drives
  that protocol; an app that sees no such answer is NOT driven (FR8). A `hello` without `native` (an
  app before 0.8.0, a browser) gets no directive, ever. `status` lists each connected app's protocol,
  version, ops and last reported state.
  *(2026-10-28, app 0.9.1)* `hello_ack` also carries `channel` (bool, the conversation's state now),
  and the app ADOPTS it on every connect instead of re-asserting its own flag. It sends `channel` on
  connect only for a tap made while no socket was up. JJ, 2026-10-21: *"even though the UI on the
  phone was showing that the orb was off, somehow [it] triggered for it to listen to me."* A close
  the page made while the app's socket was down left the app's flag open, and its next reconnect
  reopened the mic.
- **FR2 — The app reports, never decides.** `{"type":"native_state", foreground, devices:[types],
  mic, call, device, mic_error}` on connect, and again whenever any field changes (app in/out of
  front, an output added/removed, a directive applied). Unchanged state is not re-sent.
- **FR3 — Directives** (server → app), `{"type":"native","op":…}`, each idempotent:
  - `audio {mic, call, device}` — DECLARATIVE: hold the mic or not, call mode or not, on this output
    type (null = none). The app applies only the difference (CallHold.plan: route before mic going
    up, mic before route going down).
  - `notify {key, style: alert|quiet, title, text}` — one notification per `key`, replaced not
    stacked; `notify_cancel {key}`.
  - `awake {on}` — keep the screen on while the app is in front.
  - An op the app does not list is never sent; an op the app does not know is ignored.
- **FR4 — The server's policy** (`command_bridge/native.py`, pure, unit-tested):
  - Hold the call iff the channel is open (spec 043): `audio` is sent on every channel change and
    whenever a report differs from what the policy wants.
  - The output: his caret pick when that output is present, else a headset, else the loudspeaker,
    never the earpiece (spec 032/033's rule, moved).
  - Heard you (spec 040): a final, addressed, non-empty turn while the app is not in front →
    `notify heard quiet "Heard you → <Lane>"`.
  - A spoken clip while the app is not in front → `notify speak alert <Lane> <text>`; a lane's hand
    count going up → `notify hand alert "<Lane> raised a hand"`.
  - Screen awake iff the channel is open.
- **FR5 — The orb and the caret are the page's.** The app loads the page with `&prims=1`. In that
  mode the orb's tap starts the service when it is not running (the one gesture Android requires
  natively) and otherwise sends `channel` to the server on the page's own socket; the caret sends
  `route_pick`. The server stores the pick (`<session dir>/native.json`, so it survives a restart),
  re-routes every driven app and broadcasts `native_routes {available:[{type,label}], current}`,
  which the page paints. Without `prims=1` the page behaves exactly as before.
- **FR6 — Start still opens.** His Start tap acquires the mic and call at once, as before, so the
  first words are not lost to a round trip; the server's first `audio` then confirms or corrects it.
- **FR7 — Old apps never break.** A 0.7.x app sends no `native`: it gets no directive and the page it
  loads (no `prims=1`) forwards the orb to it as before.
- **FR8 — A new app on an old server keeps working.** Not driven, the app falls back to its frozen
  0.7.1 behaviour (hold while the channel is open, its own route rule and notifications). The
  fallback is a floor and is not extended: new behaviour goes in the server.
- **FR9 — Version** 0.8.0 (versionCode 10). 0.7.1 is skipped on the phone; 0.8.0 carries spec 043.

## Acceptance criteria

- **AC1 — The orb-off fix ships with zero APK change.** With the channel closed, the server policy
  emits `audio {mic:false, call:false}` to a driven app; opened, `audio {mic:true, call:true,
  device:<pick>}`; changing that rule is an edit to `native.py` alone (pytest, against the policy
  and through `_on_control`).
- **AC2 — "Heard you" ships with zero APK change.** A final addressed turn broadcast while the
  driven app reports `foreground:false` sends it `notify {key:"heard", style:"quiet", title:"Heard
  you → Magnus"}`; not when in front, not for an unaddressed or empty turn, never to an undriven
  client (pytest).
- **AC3** The handshake: `native` hello → `hello_ack.native.protocol == 1`; no `native` → no
  `native` key in the ack and no directive on any broadcast (pytest).
- **AC4** A report equal to what the policy wants sends nothing; a different one sends `audio`
  once (pytest).
- **AC5** `route_pick` is stored, survives a reload of the store, re-routes a driven app and
  broadcasts `native_routes` (pytest).
- **AC6** The shell, with `prims`, sends `channel` / `route_pick` to the server and paints
  `native_routes`; without it, keeps `nativeCall("orbTapped")` (pytest over shell.html).
- **AC7** The app parses each directive, ignores an unknown op, and the hello it builds lists its
  protocol and ops (Kotlin unit test).
- **AC8 (JJ, phone + car)** On 0.8.0 with the restarted server: orb off → the car and phone drop the
  call and music resumes; orb on → voice both ways; the caret moves the voice; "Heard you" and agent
  notifications still appear with the app in the background.

## Out of scope

- `NotifyService` (spec 036's orb-off poll): its notifications are already the server's text; left
  as is.
- New notification channels (a third sound profile needs an APK: Android fixes a channel's sound at
  creation).
- Moving pairing, the path pick or reconnect timing to the server.
