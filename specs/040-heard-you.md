---
id: "040"
title: Heard you — a notification with what he said, when he speaks from another app
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 998a42a; AC1 pinned (ProtocolTest); spec 044 later moved the notification to the server. AC2 manual"
blocked_by: []
blocks: []
---

# Heard you — a notification with what he said, when he speaks from another app

## Overview

With the app in the background he talks to an agent and gets no sign it heard him until the answer
plays. He asked for the mirror of the spoken-clip notification: *"while using the Android app ... when
I speak to you while I am using other apps, I would like some sort of notification to know that you
recognized me. So whenever you do recognize me when I say something, I would like a notification with
what has been transcribed from me. As I get notifications when you speak."*

The server already broadcasts every FINAL turn as `{"type": "turn", text, addressed, lane}` (a partial
is a separate `partial` message), so this is an app-only change: no server code, no restart.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. Seeing it on the phone is JJ's manual check.

## Functional requirements

- **FR1** On a `turn` that is addressed to an agent and has words in it, while the app is not in front,
  the voice service posts a notification: title "Heard you → <Lane>", text the transcript, tap opens
  the app.
- **FR2** Never for a partial, an unaddressed turn, or an empty one; never while the app is in front
  (the transcript already shows it).
- **FR3** ONE notification id, updated per turn, so a burst replaces rather than stacks.
- **FR4** Its own channel, "What you said": it peeks so he sees it from another app, but is silent
  and does not vibrate, separate from the spoken-clip channel.
- **FR5** Version 0.7.0 (versionCode 8).

## Acceptance criteria

- **AC1** `Notices.heardYou` is true only for a final, addressed, non-empty turn with the app behind
  (Kotlin unit test, red when the `addressed` check is removed).
- **AC2 (JJ, phone)** Speaking with another app in front shows "Heard you → Magnus" with his words;
  a second turn replaces it; no sound.
