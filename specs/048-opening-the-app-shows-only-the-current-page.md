---
id: "048"
title: Opening the app shows only the current page, never an old one
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in ae23721 (app 0.9.0); AC1-AC3 pinned (tests/test_app_paths_unread_fresh.py, AppPathsTest). AC4 manual, on his phone"
blocked_by: []
blocks: []
---

# Opening the app shows only the current page, never an old one

## Overview

JJ, voice, 2026-10-14: *"as soon as I open the Command Bridge app on the phone, I still see the old
version for a while until this new version loads ... we should no longer see the old version
anywhere."*

The server already serves every page `no-store`, so the HTTP cache is not where the old version comes
from. Reading the app's code, three things can put an old page on his screen, and all three are fixed
here:

1. **The recents snapshot.** Android keeps a screenshot of the app's last frame for the recents screen
   and, when the task still exists, draws that screenshot as the *starting window* while the app comes
   back. So the first thing he sees is a picture of whatever page he last had open, possibly built
   before the latest UI change.
2. **An activity kept alive by the voice service.** The foreground service keeps the process, and often
   the activity, alive. Coming back then RESUMES the WebView with the page it loaded hours ago. A
   `reload` pushed while the app was in the background is either missed (the event stream dropped with
   the network) or held until he returns (timers in a hidden WebView are throttled), so he sees the old
   UI first and the new one replaces it a moment later. Nothing re-checks on return: a page compares
   its signature only when a `reload` event arrives.
3. **A blank wait on a cold start.** `showPageOrSetup` probes the paths before anything loads, so a cold
   open shows an empty window first.

> **Completion rule:** not complete until every acceptance criterion is verified. What he sees when he
> opens the app is JJ's manual check.

## Functional requirements

- **FR1 — No stale snapshot.** The activity opts out of the recents screenshot
  (`setRecentsScreenshotEnabled(false)`, Android 13+), so neither the recents card nor the starting
  window can show an old page. The starting window is a neutral splash instead: the page's background
  colour (dark or light, following the system) with the app icon.
- **FR2 — A neutral cover until the current page is up.** The activity puts a cover (the page colour and
  the icon) over the WebView on a cold start and every time it comes back after being stopped. It drops
  the cover when the page says it is current (FR3), or after a fallback timeout, so an older server whose
  page never says so still shows its page. The cover never hides the pairing / unreachable screen.
- **FR3 — The page checks itself on return.** The shell gets `checkFresh()`: it reads
  `GET /page/sigs` (`{shell_sig, ui_sig}`, `no-store`) and compares them with the signatures it and its
  UI frame were served with. A stale shell reloads the whole page (in the app the shell holds no audio,
  so this is safe even with the orb on; in a browser the existing hold-until-orb-off rule stays); a stale
  UI frame reloads the frame; when both are current it posts `{op:"fresh"}` to the app. It runs when the
  UI frame attaches, when the page becomes visible again, and when the app asks on return.
- **FR4 — The app only asks and listens.** The new `fresh` message is accepted from the top frame of a
  paired origin only, like `orbTapped` (spec 033 review). The app decides nothing about versions.
- **FR5 — Version** 0.9.0 (versionCode 11), shared with specs 047 and 049.

## Acceptance criteria

- **AC1** `GET /page/sigs` returns the signatures of `shell.html` and `index.html` as served
  (`stamp_page`), with `Cache-Control: no-store`; on the LAN listener it needs the key like every route
  (pytest).
- **AC2** The shell defines `checkFresh`, fetches `/page/sigs` with `cache: "no-store"`, compares
  `SHELL_SIG` and the UI frame's `CB_UI_SIG`, posts `fresh` through `nativeCall`, and runs on attach and
  on `visibilitychange`; the UI frame exposes `window.CB_UI_SIG` (pytest over the page sources).
- **AC3** The activity disables the recents screenshot, shows the cover on create and on restart, drops
  it on `fresh` or a timeout, and the theme sets a splash background and icon (pytest over the Android
  sources); the cover timing rule is a pure function with a Kotlin unit test.
- **AC4 (JJ, phone)** After a UI change pushed while the app is in the background, opening it shows the
  splash or cover, then the new page; the old page never appears, including on the recents screen.

## Out of scope

- Caching the page for offline use.
