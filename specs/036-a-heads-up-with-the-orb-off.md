---
id: "036"
title: A heads-up on his phone for important clips, even with the orb off
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 3083de5; AC1-AC4 pinned (tests/test_notices.py, ProtocolTest). AC5 manual"
blocked_by: []
blocks: []
---

# A heads-up on his phone for important clips, even with the orb off

## Overview

With the orb off the app has no connection, so nothing an agent says reaches him until he turns it
back on and the held clips play. JJ wants to know when something important is waiting, without the
message being read to him early: *"I would like you to be able to send me notifications for important
stuff even when the orb is off."* · *"But just as a notification, right? So that when I turn the orb on,
I get to hear it."*

So an agent marks a clip as important (`say --notify`). The clip is held and played exactly as any
other clip; separately, the server records a **notice** for it. A light background connection in the
app shows each notice as an Android notification. When he hears the clip, its `played` receipt
resolves the notice and the phone clears the notification.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. What only his phone can show (the notification, Doze) is JJ's manual check.

**Prompt (voice, 2026-10-09, relayed):** as quoted above.

## Functional requirements

- **FR1 — `say --notify`.** Agents decide what is important. The flag is a `say` like any other (lane
  rules, refusals, hold, synthesis unchanged) that ALSO records a notice `{id, seq, clip, lane, text,
  at, resolved}`. A plain `say` records nothing. `--notify` with `--intent` is refused: an announcement
  can be superseded and dropped unheard, which would leave a notice for a message that no longer exists.
  `describe` documents it.
- **FR2 — The notice never stands in for the clip.** Only an uncut `played` receipt for the clip
  resolves its notice. Showing the notification does not mark anything played.
- **FR3 — Offline phones catch up.** Notices are persisted per session (newest 100). Every change (a
  notice added, a notice resolved) takes the next `seq`. `GET /notify/wait?since=<seq>&wait=<s>`
  (key or token) returns every change after `since`, oldest first, at once if there is one, else after
  up to 50 s. A `since` ahead of the server reads as 0. So a phone that was offline gets each change
  once, in order.
- **FR4 — The app's light connection.** A separate foreground service, `NotifyService`, typed
  `remoteMessaging` (Android 14's type for relaying messages from another device), with a minimum-
  importance persistent notification ("Watching for important messages", a Stop action). It holds no
  microphone, no audio focus, no wake lock and no keep-screen-on: it long-polls `/notify/wait` with
  50 s waits on the path spec 034 picks (home Wi-Fi, else the tunnel), re-picking after every error, with
  exponential backoff (1 s to 60 s). It keeps its `seq` in preferences. Each notice is a high-importance
  notification: the lane name as the title, its colour, the text; tapping opens the app on that lane.
  A resolved notice cancels its notification. Started when the app is opened while paired.
- **FR5 — Permission once.** On Android 13+ the app asks for POST_NOTIFICATIONS once, the first time it
  starts, and never nags afterwards.
- **FR6 — Update in place.** `versionCode` 7, `versionName` 0.6.0.

## Acceptance criteria

- **AC1** A notified say records a notice keyed by its clip; a plain say records none; notify+intent is
  refused (pytest).
- **AC2** An uncut `played` receipt resolves the notice; a cut one does not (pytest).
- **AC3** `/notify/wait` returns changes after `since` oldest first, each once, survives a reload of the
  store (persistence), treats a future `since` as 0, wakes a waiting poll when a notice is added, and
  refuses without key or token (pytest).
- **AC4** The app's notice parsing and backoff are pure and unit-tested (Kotlin).
- **AC5 (JJ, phone)** With the orb off, an agent's `say --notify` shows a notification with its lane and
  text; turning the orb on plays the clip once and the notification clears.

## Out of scope

- Push through Google's FCM (no cloud path: Conventions #6).
- Starting the light connection at boot without opening the app.
