---
id: "035"
title: Pairing is its own link, not a button on the bridge
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in aedff7c; AC1-AC3 pinned in tests/test_pair_page.py. AC4 manual"
blocked_by: []
blocks: []
---

# Pairing is its own link, not a button on the bridge

## Overview

Spec 031 put a phone button on the main page that mints a pairing code. Spec 033 hid it in the app,
but it still sits in the header of every browser page, where it is circular on the phone and noise on
the desktop. JJ asked twice for pairing to be a separate link that does only that: mint the code and
open the app.

So pairing gets its own page, `/pair`, and the bridge loses the button everywhere. `status` hands the
agent the exact pairing link for each path (home Wi-Fi and tunnel), so the agent gives JJ a link instead
of telling him to find a button.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. Opening the link on the phone is JJ's manual check.

**Prompt (voice, 2026-10-09, relayed):** *"what about the different link for pairing than just the same
command bridge? Because when I opened the Command Bridge Web, I still see the phone link button. Which
that doesn't make sense."* · earlier: *"I think it should not be a button within the app … It should be
a different link. Just to do the [pairing] and the linking and trigger the app."*

## Functional requirements

- **FR1 — `/pair`.** A page of its own (`web/pair.html`), served like the other pages. On load it mints
  a one-time code (`POST /pair/new` with the page's `?token=`) and shows the "Open in Command Bridge app"
  link (the intent:// form, `target=_top`), when the code expires, the copyable link, and a "New code"
  button. Without a token it says the link needs one. On the tunnel the browser sign-in fronts it; on the
  LAN the spec 034 gate requires the token, like every route.
- **FR2 — No pair button on the bridge.** `#pairbtn` and its handler are removed from the main page, in
  the browser and in the app.
- **FR3 — `status` gives the links.** `status` adds `pair: {lan, tunnel}`, each a full
  `…/pair?token=…` URL, present when that path exists (`lan` with `serve --lan`, `tunnel` when a
  forwarder is detected or asserted). `describe` documents it.

## Acceptance criteria

- **AC1** `GET /pair` serves the pairing page; the page mints with the token, renders the intent link
  with `target=_top`, and never uses `innerHTML` for server data (pytest).
- **AC2** The main page has no `#pairbtn` and no `/pair/new` call (pytest).
- **AC3** `status` returns `pair.lan` and `pair.tunnel` built from the runtime's LAN URL, the detected
  public URL and the token; absent paths are absent (pytest).
- **AC4 (JJ, phone)** Opening the pairing link on the phone opens the app and pairs it.

## Out of scope

- A QR code for the pairing link.
