---
id: "047"
title: A real launcher icon, and unread counts the server sends
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in ae23721 (app 0.9.0); AC1-AC4 pinned (tests/test_app_paths_unread_fresh.py, PrimitivesTest). AC5 manual, on his phone"
blocked_by: []
blocks: []
---

# A real launcher icon, and unread counts the server sends

## Overview

The app's launcher icon is the platform's stock `ic_btn_speak_now` drawable, which is unreadable on a
home screen and looks like no product. Its notifications use the same stock glyph. And while the page
shows each lane's held clips as a count on that lane's card (the waiting badge), the phone shows
nothing of it outside the app: no number on the launcher icon, no count in the notification shade.

JJ, voice, 2026-10-14: *"for the Command Bridge app on the phone, I think we need a better icon. And I
would like the notifications to show us also as the unread counts and of the bubbles in the app. And
all of that should be driven by the command bridge web page so that the Android app stays dumb."*

So the app gets a proper adaptive icon and a monochrome notification icon, and ONE new primitive,
`unread`: a per-lane notification carrying a number, which Android's launcher turns into the icon's
badge. WHEN to show it, the count, the words and whether it rings are the server's (spec 044): the
server already holds every lane's held clips (`lane_held`), the same number the page's card badge
paints, so the phone and the page can never disagree.

> **Completion rule:** not complete until every acceptance criterion is verified. How the icon and the
> badge look on his launcher is JJ's manual check.

## Functional requirements

- **FR1 — An adaptive launcher icon.** A background layer in the page's dark colour and a foreground
  vector: the orb (a ring) holding three voice bars, drawn bold enough to read at 48 dp, kept inside the
  adaptive icon's 66 dp safe zone. A `monochrome` layer for Android 13 themed icons. `roundIcon` uses the
  same drawable.
- **FR2 — A notification icon.** Every notification the app posts uses a white-on-transparent vector of
  the same orb (`ic_stat_bridge`) instead of `ic_btn_speak_now`.
- **FR3 — The `unread` primitive.** `{"type":"native","op":"unread", lane, count, title, text, color,
  alert}`. `count > 0` posts or replaces ONE notification for that lane (a stable id per lane), with
  `setNumber(count)` so the launcher badge shows it; `count == 0` cancels it. `alert: true` posts on the
  ringing channel; otherwise on a new silent `unread` channel (low importance, badge on). An update to
  an existing lane's notification never re-rings unless `alert` says so. Tapping it opens the app on
  that lane (spec 036's lane hand-off). The app lists `unread` in its hello `ops`; an older server never
  sends it.
- **FR4 — The server's rule** (`native.py`, pure): a lane's unread count is its held REGULAR clips
  (`lane_split_for(lane).regular`) — an intent-only backlog is a supersedable "on it…" and is not
  unread, matching the card badge's emphasis. The text is the newest held regular clip's words; the
  title is `<Lane> · <n> waiting`. Sent only on a change from what this app was last told: on its
  `hello` (the whole picture, silent), and on every `lane_waiting` broadcast. It alerts only when a
  lane's count ROSE while the app is not in front. For an app that lists `unread`, the old
  `"<Lane> raised a hand"` notify is not sent: the unread notification replaces it.
- **FR5 — Old apps unchanged.** An app that does not list `unread` (0.8.0) gets exactly the spec 044
  directives it gets today.
- **FR6 — Version** 0.9.0 (versionCode 11), shared with specs 048 and 049.

## Acceptance criteria

- **AC1** `native.unread_directives`: a held regular clip on a lane → one `unread` with that count and
  the newest text; the same counts again → nothing; a count dropping to 0 → `count: 0`; an intent-only
  lane → nothing; `alert` only on a rise with the app not in front; never for a client without the
  `unread` op (pytest, seen red when broken).
- **AC2** Through the server: a native `hello` listing `unread` with clips already held gets the
  picture right after `hello_ack`; a `lane_waiting` broadcast sends the change; such an app gets no
  `raised a hand` notify, and an app without `unread` still does (pytest).
- **AC3** The app parses `unread` (count, alert, colour), ignores one without a lane, gives each lane a
  stable notification id distinct from every other key's, and lists `unread` in its hello (Kotlin unit
  test).
- **AC4** The manifest points `icon` and `roundIcon` at an adaptive icon with background, foreground and
  monochrome layers; no source file posts a notification with `ic_btn_speak_now` (pytest over the
  Android sources).
- **AC5 (JJ, phone)** The new icon on the launcher; with an agent's clip held and the app in the
  background, a notification reads `<Lane> · 1 waiting` with the words, the launcher icon carries a
  badge, and both clear once he hears the clip.

## Out of scope

- A numeric badge on launchers that show only a dot (Pixel): Android has no badge API besides the
  notification number; OxygenOS shows the number when its badge style is set to "Numbers".
- Conversation bubbles (`BubbleMetadata`): a floating chat head is a different feature.
