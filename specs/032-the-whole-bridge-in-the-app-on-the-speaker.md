---
id: "032"
title: The whole Command Bridge in the app, on the loudspeaker, with one capturing client
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in b959bf8; AC1-AC4 pinned (ProtocolTest, test_pairing.py, test_played_elsewhere.py); FR4 superseded by 033. AC5 manual"
blocked_by: []
blocks: []
---

# The whole Command Bridge in the app, on the loudspeaker, with one capturing client

## Overview

Pairing worked on his phone (spec 031). Two things were wrong the moment he used it, 2026-10-09:

1. **The earpiece.** Spec 030's review moved playback to `USAGE_VOICE_COMMUNICATION` so the echo
   canceller hears the agent's voice. That usage puts Android in communication mode, whose default
   output is the earpiece: *"It was using the speaker … but now it's using the headset as if I were
   speaking on the phone. But I was using the speaker."*
2. **No Command Bridge in the app.** The app was a Start/Stop screen plus a link to the browser: *"Am I
   supposed to use it with the browser? Where is my whole Command Bridge experience? I wanted that in
   the app now."*

So the app hosts the real page, and the native service stays the only thing that touches audio.

- **The page in a WebView, in a new `?native=1` mode.** The shell (spec 023's audio half) opens its
  socket for live data exactly as now, but never acquires the microphone and never plays a clip: the
  native service does both. Everything else is the real page: lanes and orbs, transcript, canvas, the
  power orb and mute. The orb is forwarded to the app (a JavaScript bridge), and the app tells the page
  what the service is doing so the orb and the transcript's spoken rows paint truthfully.
- **Authenticated by the device key as a cookie.** A WebView cannot add a header to its page's
  sub-requests or its WebSocket, but it can hold a cookie. The app sets `cb_device=<key>` for the paired
  origin; the server accepts that cookie exactly like the `X-CB-Device` header, and the ngrok policy
  lets either past the browser sign-in.
- **The loudspeaker by default, a headset when one is connected.** The service keeps
  `VOICE_COMMUNICATION` capture and playback (AEC needs both) and picks the communication device
  itself: a Bluetooth or wired headset if present, else the built-in speaker. It re-picks when
  devices come and go, and clears the choice on stop.
- **One capturing client.** The app's page never captures. A separate browser page with its orb on would
  be a second microphone in the same session; the app does not fight it (it never forces mute or the
  channel), and the documented rule is: use the app or the browser for voice, not both at once.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. What only the phone can show (route, look) is JJ's manual check.

**Prompt (voice, 2026-10-09, relayed):** *"It was using the speaker, on the app I mean, but now it's
using the headset as if I were speaking on the phone. But I was using the speaker."* · *"Am I supposed
to use it with the browser? Where is my whole Command Bridge experience? I wanted that in the app now."*

## Functional requirements

- **FR1 — Route.** Android 12+: `AudioManager.setCommunicationDevice` with, in order of preference, a
  Bluetooth SCO/LE headset, a wired headset or USB headset, else `TYPE_BUILTIN_SPEAKER`. Older:
  `MODE_IN_COMMUNICATION` + `isSpeakerphoneOn` (true unless a headset is present). Re-applied on
  `AudioDeviceCallback` changes; `clearCommunicationDevice` / mode reset on stop.
- **FR2 — `?native=1` page mode.** The shell never calls `getUserMedia`, never creates an AudioContext,
  never plays or queues a clip, never asserts `muted`, `capturing`, `channel` or `speaking` on connect.
  The orb tap calls `CBNative.orbTapped()`. The page exposes `cbNative.state({running, channelOpen,
  phase})` and `cbNative.clip("start"|"end", header)` for the app to drive the orb and the spoken rows.
  Mute stays the page's own control (it already goes over the page's socket and the service adopts the
  server's `muted`, spec 030 review).
- **FR3 — Cookie auth.** Every token-gated route and the WebSocket accept a valid `cb_device` cookie as
  they accept `X-CB-Device`. The ngrok policy skips the browser sign-in for either.
- **FR4 — The app hosts the page.** A paired app opens straight into the page (`<base>/?native=1`) in a
  full-screen WebView with JavaScript and DOM storage on; external links open in the browser; the orb
  starts/stops the service or toggles the channel; leaving the app keeps the service and voice running.
  A small native menu keeps Pair status, Forget pairing and the pasted-URL fallback reachable.
- **FR5 — One capturer.** The app's page never captures (FR2). The app does not force `muted` or reopen
  a channel someone else closed except by his own tap.
- **FR6 — Update in place.** `versionCode`/`versionName` bump so the Drive install visibly updates.

## Acceptance criteria

- **AC1** A pure route-choice function picks headset over speaker and the speaker when nothing else is
  present (Kotlin unit test, seen red when broken).
- **AC2** `_check` accepts a valid `cb_device` cookie and refuses a wrong or revoked one; the WebSocket
  handler refuses a bad cookie (pytest, seen red when broken).
- **AC3** The shell in `?native=1` contains no path to `getUserMedia`/`AudioContext` creation or clip
  playback, and does not assert the controls on connect (pytest over shell.html source, like the
  existing page-contract tests).
- **AC4** The ngrok policy's OAuth condition also exempts the `cb_device` cookie.
- **AC5 (JJ, phone)** The app opens on the full page; the reply plays on the loudspeaker (or his
  earbuds when connected); tapping the orb starts voice; switching apps keeps it running.

## Out of scope

- A native (non-web) UI.
- Preventing a second capturing browser page server-side.
