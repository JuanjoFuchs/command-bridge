---
id: "031"
title: Pair the phone app once from a link, with a one-time code, and let it through the tunnel by its own key
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in a077231; AC1-AC6 pinned (tests/test_pairing.py, ProtocolTest); FR6 superseded by 035. AC7 manual"
blocked_by: []
blocks: []
---

# Pair the phone app once from a link, with a one-time code, and let it through the tunnel by its own key

## Overview

Spec 030's app could not connect. Found live 2026-10-09 10:40: JJ installed the APK, pasted the page
URL and got `400`. The app's requests never reached the server (no join in ngrok's log), because the
tunnel runs with `--oauth google` and a native HTTP client cannot do a browser sign-in. The page
token was never the problem; the app never got past ngrok's door.

So the app needs (1) a credential of its own and (2) a way through the tunnel that does not need a
browser.

- **Pairing, once.** The page he already opens (behind the Google sign-in AND the token) offers "Pair
  phone app". The server mints a **one-time pairing code**: random, short-lived, single use. The page
  shows a link the app owns: `commandbridge://pair?base=<https origin>&code=<code>`. Tapping it opens
  the app, which exchanges the code for a long-lived **device key** and stores it privately. The code
  is dead after that one use, or when it expires.
- **The device key authenticates the app** on every request (`X-CB-Device: <key>`), in place of the
  page token. The server stores only a hash of each key, keyed by a device id, and can list and
  revoke them.
- **Through the tunnel.** An ngrok Traffic Policy applies Google OAuth to every request EXCEPT one
  carrying `X-CB-Device` or targeting `/pair/exchange`. Those skip the sign-in and are judged by the
  server alone, which is why the server must be a real gate for them (a valid key; a valid, unused,
  unexpired code; a lockout on repeated bad codes).

**The tradeoff, stated:** anyone can add an `X-CB-Device` header and so skip ngrok's sign-in. What that
reaches is what the server serves without a credential (the page's HTML and vendored JS, which carry
no secret) plus `/pair/exchange`. Everything that matters (the socket, `/status`, `/say`, the APK)
still needs the token or a valid device key. The Google sign-in stays the gate for browsers.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. Pairing on his real phone is JJ's manual check.

**Prompt (voice, 2026-10-09 ~10:40, relayed):** *"the app handles some sort of address that it can open,
so we can do a one-time handshake instead of having me paste a URL into the application. I open a link
prefixed with whatever protocol this application can open, and it does the handshake and does
everything."* · *"this could be after the ngrok sign-in"* · *"make sure that linking thing uses just a
one-time key that is no longer valid after that initial pair."*

## Functional requirements

- **FR1 — Mint.** `POST /pair/new` (token-gated, like `/status`) returns a pairing code (≥128 bits of
  randomness), its expiry (10 minutes), and two links: `commandbridge://pair?base=…&code=…` and the
  Chrome `intent://pair?…#Intent;scheme=commandbridge;package=dev.commandbridge.companion;end` form,
  which Chrome on Android opens more reliably than a bare custom scheme. `base` is the https origin
  the page was opened on.
- **FR2 — Exchange, once.** `POST /pair/exchange` with `{code, name}` needs no token; the code is the
  credential. A valid, unused, unexpired code returns `{device_id, device_key}` and is consumed. A used,
  expired or unknown code is refused (`{error, code, remedy}`, 403). After 10 bad codes within 10
  minutes, exchange is locked for 10 minutes (429).
- **FR3 — Device keys.** Random (≥256 bits), one per paired device, stored only as a SHA-256 hash with
  id, name, created and last-seen, in the session directory (`<session>.devices.json`). Checked in
  constant time.
- **FR4 — A device key is a credential.** Every token-gated route and the WebSocket accept a valid
  `X-CB-Device` header in place of the token (the peer allowlist still applies).
- **FR5 — Revoke.** `command-bridge devices` lists paired devices (never the keys); `command-bridge
  devices --revoke <id>` deletes one, effective on the next request (the file is re-read). Server-free,
  like `audit`. `describe` documents it; errors carry `{error, code, remedy}`.
- **FR6 — The page.** A "Pair phone app" control, shown only on a page holding the token, that asks for
  a code and shows the link (tap on the phone, or copy).
- **FR7 — The app.** Handles `commandbridge://pair`, exchanges the code, stores `base` and the device
  key privately, and from then on connects with `X-CB-Device`. The pasted-URL path stays as a fallback.
- **FR8 — The tunnel.** `ops/ngrok-policy.yml`: OAuth (Google, three allowed emails) for every request
  unless it carries `x-cb-device` or targets `/pair/exchange`.

## Acceptance criteria

- **AC1** A minted code exchanges once; the second exchange of the same code is refused. (pytest)
- **AC2** An expired code is refused. (pytest, clock injected)
- **AC3** 10 bad codes lock exchange; a good code is then refused with 429 until the lock lifts. (pytest)
- **AC4** A route and the WebSocket check accept a valid device key and refuse a wrong or revoked one.
  (pytest)
- **AC5** `devices` lists without keys; `--revoke` removes the device and its key stops working. (pytest)
- **AC6** The app parses `commandbridge://pair?base=…&code=…` into an https base and a code, and refuses
  a non-https base or a missing code. (Kotlin unit test)
- **AC7 (JJ, phone)** Open the page, tap "Pair phone app", tap the link: the app pairs and connects with
  no URL pasted; tapping the same link again fails.

## Out of scope

- Expiring device keys on a schedule (revoke is manual).
- Pairing a browser; the browser keeps the Google sign-in plus token.
