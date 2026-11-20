---
id: "049"
title: Every path from one pairing — home Wi-Fi, then ngrok, then Tailscale
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in ae23721 (app 0.9.0); AC1-AC4 pinned (tests/test_app_paths_unread_fresh.py, AppPathsTest). AC5 manual, on his phone"
blocked_by: []
blocks: []
---

# Every path from one pairing — home Wi-Fi, then ngrok, then Tailscale

## Overview

Spec 034 gave the app two stored addresses, a tunnel `base` and a home-Wi-Fi `lan`, both learnt only
from a pairing link. Any new tunnel address (a new free ngrok URL on every start, or Tailscale Serve
turned on later) means pairing again, and the dev session's device list holds six pairings of the same
phone. JJ, voice, 2026-10-14: *"Wi-Fi, and ngrok is the fallback, and then Tailscale. ... I would like
the app to not force me to pair or re-pair on each of those, it should try all of them, ... I just open
the app and it works, right? I'm still secure."*

So pairing gives the app its device key once, and the SERVER tells the app, on every connect and
whenever it changes, every address it can be reached on. The app keeps them all and tries them in
order. Security does not move: the device key is required on every path, and clear text stays limited
to the private home address fixed at build time (spec 034 FR6).

> **Completion rule:** not complete until every acceptance criterion is verified. Moving between
> networks with a tunnel up is JJ's manual check; no tunnel is started or exposed to build this.

## Functional requirements

- **FR1 — The server knows its paths** (`command_bridge/paths.py`). `lan`: the `serve --lan` URL.
  `ngrok`: a tunnel to this port in ngrok's local agent API (the same probe `status` uses).
  `tailscale`: a `tailscale serve` handler proxying to this port (`tailscale serve status --json`), only
  when the `tailscale` binary exists, with a short timeout and no console window; a stopped Tailscale
  (`NoState`) is simply no path. `COMMAND_BRIDGE_PUBLIC_URL`, when set, is added as `tailscale` for a
  `*.ts.net` host, `ngrok` for an ngrok host, else `tunnel`. Every tunnel path must be `https://`. The
  order is lan, ngrok, tunnel, tailscale. Detection is refreshed in the background every
  `PATHS_REFRESH_S` and never on a request's path.
- **FR2 — The server hands them out.** A driven app that lists the `paths` op gets
  `{"type":"native","op":"paths","paths":[{kind,url}, ...]}` right after `hello_ack` and again whenever
  the set changes. `GET /paths` returns the same list (key or token). `/notify/wait` carries `paths` too,
  so the orb-off connection (spec 036) learns a new address without voice running. `status` shows
  `paths`.
- **FR3 — The app stores every path.** Paths are stored per kind. A server's list replaces the entries
  of the kinds it names and keeps the others (a tunnel that is down right now may come back at the same
  address). A pairing link's `base` and `lan` are stored the same way. The 0.8.0 `base`/`lan` prefs are
  read once as the initial set, so an update in place needs no re-pair.
- **FR4 — Each path is validated.** `lan` only as `http://<RFC 1918 IPv4>:<port>` (spec 034); every
  other kind only as an `https://` origin. Anything else is dropped. Paths arrive only from a server
  that accepted this phone's device key, or from a pairing link (validated as before).
- **FR5 — The app tries them in order.** All paths are probed at once (`/status` with the device key,
  each with its own short timeout) and the first in order that answers 200 is used: home Wi-Fi, then
  ngrok, then any other tunnel, then Tailscale. If none answers, the first tunnel path is used (else the
  home one), so the page shows its error and the service backs off and retries as today. The service
  re-picks on every (re)connect and on every default-network change whenever it has more than one path;
  the activity re-picks on a network change too, and a page that fails to load tries the next path.
- **FR6 — Which path, quietly.** The page shows `home`, `ngrok`, `tailscale` or `tunnel` beside the
  version (`?path=`; only those values render).
- **FR7 — Version** 0.9.0 (versionCode 11), shared with specs 047 and 048.

## Acceptance criteria

- **AC1** `paths.parse_ngrok` picks the https tunnel to this port only; `paths.parse_tailscale_serve`
  finds the handler proxying to this port and builds `https://<host>` (port kept when not 443); a
  `NoState` / empty / malformed answer gives nothing; `paths.ordered` orders lan, ngrok, tunnel,
  tailscale, drops a non-https tunnel, and classifies an asserted URL by host (pytest, seen red when
  broken).
- **AC2** A native `hello` listing `paths` gets the `paths` directive after `hello_ack`; one not listing
  it does not; a change pushes it again; `GET /paths` needs the key; `/notify/wait` carries `paths`
  (pytest).
- **AC3** The app's path set: merges by kind, keeps an unnamed kind, drops an invalid entry (a public or
  https `lan`, an `http` tunnel), migrates `base`/`lan`, classifies a pair link's base by host, and
  orders lan, ngrok, tunnel, tailscale (Kotlin unit test).
- **AC4** The chooser: the first answering path in order wins; none answering falls back to the first
  tunnel, else home (Kotlin unit test).
- **AC5 (JJ, phone)** With one pairing: on home Wi-Fi the page shows `home`; on cellular with ngrok up
  it shows `ngrok`; after ngrok restarts on a new URL while the phone is connected on any path, the app
  reaches the new URL later without a re-pair.

## Out of scope

- Reaching a NEW tunnel URL the phone has never been told, from a network where no known path answers:
  the phone has nowhere to ask. A fixed address avoids it: ngrok's free static domain
  (`ngrok http 8765 --url <name>.ngrok-free.app`) or Tailscale Serve.
- Starting, stopping or configuring any tunnel. The tool still holds no tunnel credentials.
- Cleartext to any address other than the build-time `cb.lanHosts`.
