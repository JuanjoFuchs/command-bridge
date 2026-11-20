---
id: "033"
title: The app is the bridge, not a browser in a box
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 55d415a (+ 0433617); AC1-AC5 pinned (ProtocolTest, tests/test_app_is_the_bridge.py); FR7 later moved to spec 044. AC6 manual"
blocked_by: []
blocks: []
---

# The app is the bridge, not a browser in a box

## Overview

Spec 032 put the whole page in the app. JJ used 0.3.0 on his phone on 2026-10-09 and listed what still
reads as a browser page in a wrapper rather than the bridge itself:

1. **His wave never moves.** The live lane's waveform follows the page's own microphone level and
   speech detector, and in `?native=1` the page has neither: the service captures and never tells it.
2. **Two titles.** The activity has the platform's default action bar ("Command Bridge") above the
   page's own header, which says command-bridge again.
3. **No output chooser.** The browser welds a device caret to the mute button. In the app the page
   never enumerates devices (it never captures), so the caret is gone and the route is whatever the
   service picked.
4. **No transcript caret.** The scope dropdown (spec 026) is hidden below 480px because the header
   had no room for a fifth control on a phone.
5. **The pair button, inside the app.** Pairing is how a browser hands itself to the app; offering it
   in the app is circular.
6. **A cog over the page** that opens a second, native settings UI.
7. **A light page on a dark phone.** The activity has no theme, so the default is a light one, and a
   WebView reports `prefers-color-scheme` from the app's theme rather than the system's.
8. **The page should take the whole app area** (no title bar; the status bar may stay).
9. **The screen should stay awake** while the conversation is on, and sleep normally once he turns the
   orb off.
10. **The app's version should show beside the title**, so he can see which build he is on.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. What only the phone can show (route, look, screen staying on) is JJ's manual check.

**Prompt (voice, 2026-10-09, relayed):** *"The spectrometer does not move on your lane. And also, I
don't know why the app has a title, Command Bridge, and then renders the page that also says Command
Bridge. The microphone button doesn't have the toggle to choose between Bluetooth, earpiece or speaker.
And the Transcript toggle doesn't have the dropdown either. And the phone app also shows the phone
button, which doesn't make sense now … It should be a different link … the app shows a weird like
button with a cog inside that opens another weird UI. And I don't think we need that other weird UI …
It's using my system theme. I use a dark system theme and it's showing me a light command bridge."* ·
*"I want this up to be like full screen without that weird title … taking the full app space and I
want the app to keep the screen awake. Unless I turn the orb off."* · *"show the app version next to
the title."*

## Functional requirements

- **FR1 — His level reaches the page.** While the app is in front, the service hands the page each
  captured frame's level (on the page's scale, `min(1, rms/0.15)`) and its speech detector's state
  through `cbNative.level(level, speaking)`. The shell writes them to `levelTarget` and
  `speakingSignal`, so the lane's existing level-driven bars draw his voice. Nothing is sent while
  muted or with the channel closed (level 0, not speaking), matching the page's own capture gate.
- **FR2 — No action bar, the page's theme follows the system.** The activity uses
  `Theme.DeviceDefault.DayNight.NoActionBar`: one title (the page's), the WebView fills the whole
  window below the status bar, and the WebView reports the system's dark or light preference.
- **FR3 — An output chooser on the mute button.** In `?native=1` the page shows its own caret welded to
  the mute button (the same weld as the browser's input pill), listing the outputs the phone has right
  now: Speaker, Phone (earpiece), Bluetooth, Wired or USB headset. Choosing one is remembered and
  routes the voice there (`setCommunicationDevice`). The remembered choice is used whenever that
  output is present; otherwise the spec 032 rule applies (a headset if connected, else the speaker).
  The list repaints when a device comes or goes.
- **FR4 — The transcript caret in the app.** In `?native=1` the scope dropdown is shown on a narrow
  screen too: there the pair button is gone, so the header has room for it.
- **FR5 — No pair button in the app.** `#pairbtn` is never shown in `?native=1`. Pairing stays the
  browser page's link that opens the app.
- **FR6 — No native settings UI.** The cog and its panel are gone. The only native screen left is the
  one shown when the app has no pairing or cannot load the paired page: how to pair, and the
  pasted-URL fallback. A new pairing link replaces an old pairing, so "Forget" is not needed.
- **FR7 — Screen awake while the conversation is on.** The activity holds `FLAG_KEEP_SCREEN_ON` while
  the service runs with the channel open, and clears it when the orb turns the channel off or the
  service stops.
- **FR8 — The version beside the title.** The app loads `?native=1&app=<versionName>`; the page shows
  `v<version>` beside its title when that parameter is present and well-formed, and nothing otherwise.
- **FR9 — Update in place.** `versionCode` 4, `versionName` 0.4.0.

## Acceptance criteria

- **AC1** The route-choice function honours a remembered output when present and falls back to the
  spec 032 rule when absent (Kotlin unit test, seen red when broken).
- **AC2** The level the service sends is on the page's scale and clamps at 1 (Kotlin unit test).
- **AC3** The shell in `?native=1` exposes `cbNative.level` and `cbNative.routes`, writing
  `levelTarget`/`speakingSignal` (pytest over shell.html source).
- **AC4** The page never shows `#pairbtn` in `?native=1`; it has a route picker shown only in
  `?native=1`; the narrow-screen rule hiding `#logpick` does not apply in `?native=1`; the version
  badge renders only a well-formed `app` parameter (pytest over index.html source).
- **AC5** The manifest's activity theme is a DayNight NoActionBar theme, and `MainActivity` has no cog
  (pytest over the Android sources).
- **AC6 (JJ, phone)** One title; dark page on his dark phone; his wave moves as he speaks; the caret on
  the mic lists Speaker / Phone / Bluetooth and switching moves the voice; the transcript caret is
  there; no pair button or cog; the screen stays on while the orb is on; `v0.4.0` shows by the title.

## Out of scope

- Immersive full screen (hiding the status bar).
- Bluetooth routing on Android 11 and older (speaker/earpiece only there).
- A real frequency analyser for his voice in the app (the level-driven bars are the page's own
  fallback).
