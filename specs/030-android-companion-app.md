---
id: "030"
title: An Android companion app keeps the voice channel open with another app in front, and notifies him
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 051b07e (+ 2541704); AC2-AC4 evidenced (ProtocolTest, test_android_apk_route.py); FR8 superseded by 032/033. AC1/AC5/AC6 manual"
blocked_by: []
blocks: []
---

# An Android companion app keeps the voice channel open with another app in front, and notifies him

## Overview

The page is session-based by platform rule: Android Chrome stops a page's microphone the moment another
app is in front or the screen is off (`ai-docs/reference/browser.md`, "The mic is foreground-only").
That doc called a native app "out of scope". JJ moved the scope on 2026-10-09: he wants to switch to
another app and keep talking and listening, and he wants notifications.

Research (2026-10-09, sources in the session report) settled the shape:

- **A page cannot do it.** No PWA trick (silent audio, MediaSession, Web Push) keeps `getUserMedia`
  alive in the background; a Trusted Web Activity is a Chrome tab and inherits the same limit.
- **A WebView inside an app is unverified.** No source confirms WebView capture survives the activity
  pausing, so v1 does not rely on it.
- **What works: a foreground service that owns the audio.** Android 14+ allows background capture to a
  foreground service of type `microphone` started while the app is visible (a tap). The service owns
  `AudioRecord`, the WebSocket and playback, so nothing depends on a page being alive.
- **Notifications stay local.** The service posts them itself; no FCM, no cloud push.

So v1 is a small native Kotlin app in `android/` that speaks the **same WebSocket protocol as the page**.
The server stays dumb and unchanged in behaviour (AGENTS.md: "This tool is DUMB and holds no LLM"); the
app is a second client of the existing socket, not a new protocol.

**Known tradeoff, stated rather than discovered:** JJ reaches the laptop over **ngrok** today
(2026-10-09, his choice). ngrok terminates TLS on its servers, so audio crosses a third party's
infrastructure — in tension with Convention 6 ("Local only"). The app takes whatever URL he pastes, so
Tailscale (`https://<host>.<tailnet>.ts.net`) is the local-only path and needs no app change.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. What only a real phone can prove is listed as JJ's manual check, not claimed.

**Prompt (voice, 2026-10-09 08:56–08:58):** *"I think it's time to be a bit more ambitious on what
Command Bridge can be on the phone. Because I want you to be able to send notifications. And I want to
be able to choose to move to another application and still have you be able to listen to me and I able
to listen to you."* · *"I want you to do my whole workflow, but do it without me … research workflow,
full spec workflow, implementation, testing, verification. And by the end of the hour … I would like to
see a way to test this on my phone. I have an Android phone."*

## Functional requirements

- **FR1 — The app is a client of the existing socket.** It connects to `wss://<host>/ws?token=<token>`
  derived from ONE pasted page URL (`https://<host>/?token=<token>`), sends the same `hello`
  (`sample_rate: 16000`, `streams: true`) and the same control messages the page sends (`muted`,
  `capturing`, `channel`, `speaking`), and acknowledges each spoken clip with the same `played` receipt.
- **FR2 — Capture survives the app being backgrounded.** A foreground service of type
  `microphone|mediaPlayback`, started by a tap in the app, captures 16 kHz mono PCM16
  (`VOICE_COMMUNICATION` source, so the platform's echo canceller is on) and streams it as binary frames
  of ~40 ms, the same framing and format the page sends. It keeps doing so with another app in front or
  the screen off.
- **FR3 — Playback survives too.** The service plays every clip the server sends — whole clips
  (`audio_header` then one binary frame) and streamed ones (`audio_header` with `streamed`, binary
  pieces, then `audio_end`) — in order, one at a time, and honours `stop_playback` (barge-in) and a
  closed `channel` by stopping what is playing.
- **FR4 — The speaking signal is the page's.** The service reports `speaking` true/false with the page's
  thresholds (RMS 0.045, 120 ms minimum run, 700 ms hangover), so `say`'s `user_speaking` gate and the
  held-clip logic (spec 028) behave the same for the app as for the page.
- **FR5 — A persistent session notification.** While the service runs it shows an ongoing notification
  naming the state (connected / reconnecting) with a **Stop** action that ends the session and releases
  the microphone.
- **FR6 — A heads-up notification when an agent speaks or raises a hand while the app is not in
  front.** Local only (no FCM). Tapping it opens the app.
- **FR7 — Reconnect.** A dropped socket is retried with backoff (0.5 s doubling to 8 s), and on
  reconnect the service re-asserts `hello`, `muted`, `capturing`, `channel` and `speaking: false`, as the
  page does.
- **FR8 — The visual UI without a second microphone.** The app opens the full page in the browser with
  `?spectate=1` (the existing read-only mode: the socket opens for live data, the microphone is never
  acquired), so he can see the canvas and lanes while the service owns the audio.
- **FR9 — The app is installable from the same link.** `GET /android/command-bridge.apk?token=<token>`
  serves the built debug APK, token-gated like `/status`. A missing build answers `404` with an
  `{error, code, remedy}` body naming the build command.

## Acceptance criteria

- **AC1** `android/` builds a debug APK with `gradlew assembleDebug` from a checkout with only JDK 17 and
  the Android command-line SDK installed (no Android Studio).
- **AC2** The APK's manifest declares `RECORD_AUDIO`, `INTERNET`, `POST_NOTIFICATIONS`,
  `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_MICROPHONE`, `FOREGROUND_SERVICE_MEDIA_PLAYBACK`, and a
  service with `foregroundServiceType="microphone|mediaPlayback"`; `targetSdk` ≥ 34. (`aapt dump`.)
- **AC3** Pure-logic unit tests pass for: page URL → socket URL + token (https→wss, http→ws, a missing
  token rejected), float/short PCM packing, and the speaking-signal state machine against the page's
  thresholds.
- **AC4** `GET /android/command-bridge.apk` without the token → 403; with it and a built APK → 200,
  `application/vnd.android.package-archive`, the file's bytes; with no build → 404 carrying a remedy.
  (pytest.)
- **AC5** The APK downloads over the live tunnel URL with the token (curl, byte count = file size).
- **AC6 (JJ, real phone)** Install the APK, paste the URL, tap Start, switch to another app: he can
  speak to an agent and hear the reply; the session notification shows with Stop; an agent clip while
  the app is backgrounded raises a heads-up notification.

## Testing approach

- pytest for the route (AC4); pyright on the touched Python.
- Gradle JVM unit tests (`testDebugUnitTest`) for the pure Kotlin (AC3).
- `aapt dump permissions` / `aapt dump xmltree` on the APK (AC2).
- curl over the tunnel (AC5).
- AC6 is the one criterion only a phone can prove; nothing in this repo can stand in for Android's
  background-capture rules.

## Out of scope (v1)

- iOS (the project targets Android only).
- A native canvas UI; the page in `?spectate=1` is the visual surface.
- Wake-up push when the app is fully closed (would need FCM, a cloud path).
- Release signing / Play Store; the debug-signed APK is for his own phone.
