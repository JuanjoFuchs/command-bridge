---
title: Security model
description: The trust boundary, why it sits on the WebSocket handshake rather than HTTP middleware, and the two mistakes borrowed from VoiceMode's CVE so we don't repeat them.
applies_to: command_bridge/security.py, command_bridge/server.py
read_before: changing auth, adding an endpoint, or exposing the server beyond loopback
---

# Security model

This server can **turn on a microphone**. Treat every exposure decision as if the failure mode
is "a stranger listens to the room", because it is.

## Two layers, both mandatory

1. **Network layer — who can reach the socket.** An IP allowlist over CIDRs. Loopback always
   allowed; anything else opt-in via `COMMAND_BRIDGE_ALLOW_CIDRS`. For the phone that means the Tailscale
   CGNAT range `100.64.0.0/10`, which is only routable inside your tailnet.
2. **Application layer — who can open a session.** A shared token, compared in constant time,
   required on the WebSocket handshake.

Neither is sufficient alone. The allowlist is coarse (any device on the tailnet passes) and the
token is a bearer secret (it leaks if the URL leaks).

## The allowlist decides on the DIRECT TCP PEER

`X-Forwarded-For` is attacker-controllable. It is honored **only** when the direct peer is
itself inside `COMMAND_BRIDGE_TRUSTED_PROXIES`, which defaults to empty — meaning the header is ignored
entirely and the peer address decides.

When a trusted proxy *is* configured, walk the forwarded chain **right to left**, skipping hops
that are themselves trusted; the first untrusted address is the real client. The leftmost
entries are the ones an attacker writes.

> **Why this is spelled out.** `mbailey/voicemode` shipped the naive version and it became
> [GHSA-2qvv-vjq9-g5r4](https://github.com/mbailey/voicemode/security/advisories/GHSA-2qvv-vjq9-g5r4),
> CVSS 8.6: sending `X-Forwarded-For: 127.0.0.1` bypassed the allowlist and reached every
> endpoint **including microphone recording and transcription**. We are re-implementing their
> fixed rule, not rediscovering their bug.

## Auth lives on the WebSocket handshake, NOT in HTTP middleware

The audio channel is a WebSocket. ASGI/HTTP middleware conventionally short-circuits on
`scope["type"] != "http"` and passes WebSocket and lifespan scopes straight through — which
means a middleware-only design leaves **the microphone channel completely unauthenticated**
while looking secure.

VoiceMode's `IPAllowlistMiddleware` and `TokenAuthMiddleware` both open with exactly that
early-return. It may be harmless in their deployment; it would be a hole in ours.

**Rule: every WebSocket connection re-checks both the peer CIDR and the token before the first
audio frame is read.** No exceptions, no "the HTTP layer already did it."

## A request names this server

`_host_gate` runs before every other check and every handler, the voice socket's handshake included. The `Host` must be
a loopback name, the address the connection came in on, the name `serve --host` was given, or a front that leads here:
`COMMAND_BRIDGE_PUBLIC_URL`, every `tailscale serve` address and every ngrok tunnel to this port (`hostnames.py`).
Anything else is a 403 `unknown_host` with its remedy, and a `host_refused` line in the timing log.
`X-Forwarded-Host` is not read here.

A refusal of his own front would shut his phone out, so the rule leans the other way where it can: a front is learned
and kept while the process lives, a name nobody knows makes the server look at the tunnels again before it answers (at
most every 3 s), and the settings file is read again then, so a new tunnel or public URL needs no restart.

The voice socket also needs its `Origin` to be this server's own when there is one. The phone app sends none.

## What tells or changes anything asks for a key

`_key_gate` lets a route answer without a key only to a program or page on this machine (`security.direct_local`: a
loopback peer, a loopback name, no proxy header). From anywhere else it needs the token, a paired phone's device key, or
a page's cookie. The exceptions are `KEYLESS`: the bare pages, `/health`, the pages' signatures and pairing, whose
one-time code is its key. `/vendor/` is libraries, and `/tni/` asks by itself. A route added later asks by default, and
`tests/test_key_on_every_route.py` walks all of them against a reviewed list.

`cb_page` is the cookie a page gets when it is opened with the token, or when its voice socket connects. It is HttpOnly
and `SameSite=Strict`, and `Secure` behind https. It is a random value
of this process, never the token, void when the server stops, and it opens `PAGE_CALLS` only: the canvas and its feed, the transcript page and drawing. Speaking,
listening, briefing, pairing and stopping ask for the token or a device key themselves.

The home Wi-Fi keeps its stricter rule (`_lan_gate`): there the bare pages need a key too, and the same cookie is one.
A library under `/vendor/` needs only a device on the Wi-Fi: an animated frame, in its sandbox, has no key to send.

## The colony tab's proxy is token-gated even on loopback

`/tni/` forwards to Tokens Not Included, which binds 127.0.0.1 because it shows file names from private repos. This route asks a local caller too. A frame's sub-requests can't carry a token, so the first
request's `?token=` becomes the `cb_tni` cookie: HttpOnly, SameSite=Strict, `Path=/tni/`, and read only under that
prefix, so it opens nothing else. A paired phone's device cookie works as everywhere. The token and `session` are
stripped before forwarding, and the upstream is a fixed base with the path appended, so no request picks the host.

## A live frame's own files open on the LAN by a key in their path

A live frame runs in an iframe sandboxed to `allow-scripts`, so its document has an opaque origin. Its page load is
started by the canvas and carries the page's cookie, but its own requests for its sibling files (a `layout.js`) are
cross-site to the browser, and no `SameSite=Strict` or `Lax` cookie rides on them. So the canvas builds the
frame's src as `/canvas/live/<lane>/<frame>/@<session>/~<key>/<page>`, and
relative URLs inherit the session and the key (a `?session=` on the page's src is not inherited by its sibling files).
`live.frame_key` is an HMAC-SHA256 of the token over the session, lane and frame, each length-prefixed, 32 hex, never
the token; the session in the path is the one the key is checked against. A server with no token builds the path with
the session alone.

What it opens, and nothing else: a GET of that one frame folder's web files, from a peer inside the Wi-Fi subnet (the
same `Gate` as the token), compared in constant time; the handler still serves only web types inside the folder (no
manifest, data or action script, no traversal) and refuses another frame's key. No key is stored, so a new token voids
every one. It is never logged (`_refusal_stamp` writes the path with any `~<key>` masked), and every live-frame response
sends `Referrer-Policy: no-referrer`, so a page that loads an outside URL can't carry its key out. Only the server can
mint one: it needs the token, which a frame can't read.

## The gatherer's sunflower is gated like `/fleet/state`

`GET /fleet/gatherer` fetches the agent-state gatherer's `/entities` (127.0.0.1:8792, file names from private repos)
and maps it to lanes for the `sunflower ²` tab. It runs `_check` on every request, as `/fleet/state` does; the colony's
`cb_tni` cookie does not open it. The upstream is the fixed `/entities` on `COMMAND_BRIDGE_GATHERER_URL`: nothing of
the request, token included, goes to the gatherer.

The tab's lines between agents come from the gatherer's `/events` stream, followed by ONE server task
(`_gatherer_follow`) into a bounded ring (500 message events). `/fleet/gatherer` only reads that ring, mapped to lane
names (who to whom and the channel, never text), behind the same `_check`. The upstream is the fixed `/events` on the
same base, with only a `Last-Event-ID` the server keeps, or on a first connect a `since` it computes from the
fixed `/entities` (a bounded replay so a restart keeps the command dots' last ends): nothing of any request goes to
the gatherer. A replayed line between agents is history and never reaches a page (only those under 15 s old do).

The board itself (`fleet.cached_board`: the repo canvas, the cards, `command-bridge fleet`) reads the same fixed
`/entities` by default (TNI spec 005 stage 2, `COMMAND_BRIDGE_FLEET_SOURCE`), synchronously, with no proxy handler, so
an `HTTP_PROXY` in the environment never carries those file names off the machine. Nothing of any request reaches it;
what the page gets is still gated as `/fleet/state` and the socket are. The AC8 comparison log
(`<session dir>/.agent-fleet/compare.jsonl`) holds file paths and stays local.

## Token comparison

Use `hmac.compare_digest`. A plain `!=` on a secret is timing-attack shaped. This is cheap to
get right and embarrassing to get wrong.

## What is deliberately NOT here

- No user accounts, no OAuth, no roles. One operator, one machine.
- No transcript egress. Turns are written to a local file and nowhere else.
- **No built-in tunnel.** The server binds a local port and stops there. Reaching it from a phone
  is the operator's choice of transport, and the tool deliberately holds no credentials for any
  of them — see below.

## Exposure is the operator's choice, and they are not equivalent

An earlier version of this document claimed "no public exposure path. There is no Funnel/ngrok
mode and adding one is a design change." **That was true of the code and false about how the tool
is used**, which is the worse kind of wrong in a security document: it described an absent
feature as a guarantee. The tool has been run over ngrok. Nothing in it stopped that, and nothing
was supposed to — binding a local port is where its responsibility ends.

What actually differs is who can decrypt your speech in transit:

| Transport | TLS terminates at | Reachable from |
|---|---|---|
| `localhost` | nowhere, no TLS needed | the machine itself |
| **Tailscale Serve** | **your device** — WireGuard end to end | your tailnet only |
| ngrok / Cloudflare Tunnel | **the vendor's edge** | the public internet, gated by whatever auth you configure |
| LAN IP | — | nothing: not a secure context, so the browser grants **no microphone at all** |

**Tailscale Serve is the recommended path and the only one with no third party in the audio.**
A tunnel vendor terminates TLS, which means the plaintext of every word you say and every reply
exists, however briefly, on a machine you do not control. That may be an acceptable trade — it
was, here, on a network where Tailscale could not run — but it is a trade, and a tool that
carried the vendor's credentials would be making it on your behalf.

### The phone app's paths (spec 049)

The app is paired ONCE and then handed every address the server can be reached on (home Wi-Fi, ngrok,
another asserted tunnel, Tailscale Serve), on every connect and whenever they change, so a new tunnel
URL needs no re-pair. What keeps that safe: the list arrives only over a connection the server already
authenticated with the phone's device key (the socket, `/paths`, `/notify/wait`) or from a pairing link;
the app accepts a `lan` path only as `https://<RFC 1918 IPv4>:<port>`, trusted by the pin of the server's own
certificate it learned at pairing, and every other path only as `https://`; clear text is limited to loopback; and the
device key is required on every path. The server only DETECTS paths (ngrok's local API, `tailscale serve status`, the
asserted `COMMAND_BRIDGE_PUBLIC_URL`); it never starts or configures one.

If you do expose it publicly, the shared token is the ONLY thing between the internet and a live
microphone. Put real authentication in front (ngrok's `--oauth` with an email allowlist, or
Cloudflare Access), because the CIDR allowlist cannot help you: a tunnel forwards from localhost,
so every request arrives from an allowed peer by construction.
