---
id: "034"
title: Home-network mode — the app reaches the PC over Wi-Fi, the tunnel is the fallback
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 1146242; AC1-AC6 pinned (tests/test_home_network.py, ProtocolTest); FR7 superseded by spec 049. AC7/AC8 manual"
blocked_by: []
blocks: []
---

# Home-network mode — the app reaches the PC over Wi-Fi, the tunnel is the fallback

## Overview

On 2026-10-09 ngrok's free plan hit its data cap (`ERR_NGROK_725`): new connections are refused and
the phone cannot reach the bridge. Tailscale is not an option on this PC: it breaks a corporate VPN
on the same machine even with `--accept-dns=false`. At home the phone and the
PC share a Wi-Fi network, and the app captures the microphone natively, so it does not need the secure
context a browser page does. JJ: *"ok, let's go with local network first then."*

So the server can ALSO listen on the home Wi-Fi, and the app prefers that path when it works and falls
back to the tunnel when it doesn't, on its own, as he moves between networks.

This PC has more than one network: Wi-Fi at home, Ethernet on the corporate network when docked, a
VPN adapter, Hyper-V and Tailscale virtual adapters. **Only the Wi-Fi adapter's private
address is ever bound.** Never `0.0.0.0`, never a VPN, virtual or Ethernet adapter.

The tunnel had a browser sign-in in front of every route. The LAN has nothing in front of it, so on the
LAN listener **every route needs the device key or the token**, including the pages and the canvas,
which are open on loopback today. There are two exceptions, both limited to peers on the
Wi-Fi subnet: `/pair/exchange`, whose one-time code is itself the credential (spec 031), and the page's own libraries
under `/vendor/`, which are published code.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. What only the phone on his Wi-Fi can show is JJ's manual check.

**Prompt (relayed, 2026-10-09):** *"ok, let's go with local network first then."*

## Functional requirements

- **FR1 — `serve --lan`.** Opt-in. The server keeps listening on `--host` (127.0.0.1 by default)
  exactly as now, and ALSO on the Wi-Fi adapter's private IPv4 address, on the same port. The address is
  found, not configured: an adapter that is up, whose physical medium is native 802.11, and whose
  address is RFC 1918 (not link-local). No such adapter means `serve --lan` refuses to start with
  `{error, code: "no_lan", remedy}` rather than binding anything else.
- **FR2 — Nothing anonymous on the LAN.** A request that arrives on the LAN address is refused (403,
  `{error, code: "lan_auth", remedy}`) unless the peer is on the Wi-Fi subnet AND it carries a valid
  device key (header or cookie) or the token (query, Bearer, or the page cookie the server
  sets after a successful `?token=` request so a browser page's sub-requests carry it). Only
  `/pair/exchange` and a GET under `/vendor/` (the page's libraries) are exempt from the key/token, and still require a
  subnet peer. Requests on the loopback listener are unchanged.
- **FR3 — `status` shows the LAN URL.** The runtime file records the LAN address; `status` adds
  `lan: {url, ip}` (the URL without the token, like the tunnel's), and the serve banner prints it.
- **FR4 — Pairing carries the LAN address.** `/pair/new` returns `lan` when the server is on the LAN,
  and the pairing link carries `lan=<https://ip:port>` and `pin=<sha256>`, the fingerprint of the server's own
  certificate, beside `base=<https tunnel>`. Either address may be absent (a page opened over the LAN has no tunnel
  base), never both. The app accepts a `lan` only as `https://` to an RFC 1918 IPv4 address with a port and a valid
  pin, and exchanges the code at the LAN address when present.
  A link without a `base` keeps the tunnel base already stored.
- **FR5 — The app picks the path.** With both stored, the app probes the LAN address (`/status` with
  its key, ~1.5 s timeout) and uses it if it answers 200, else the tunnel. The service re-picks on every
  (re)connect, and drops and reconnects when the phone's default network changes (Wi-Fi ⇄ cellular), so
  it moves between paths without his help. The page re-picks the same way, and a LAN page that fails to
  load falls back to the tunnel.
- **FR6 — Nothing in clear text but loopback.** The network security config is a fixed file: clear text only to
  loopback (an emulator's host included), everything else TLS. No address is built into the app. It trusts the home
  listener by the pin learnt at pairing, only for a private IPv4 address, and refuses any other `lan`.
- **FR7 — Which path, quietly.** The page shows `home` or `tunnel` beside the version under the title
  (`?path=home|tunnel`, only those two values rendered).
- **FR8 — Windows Firewall.** Inbound TCP on the port must be allowed on the Wi-Fi network. Adding a
  rule needs an elevated prompt, which the agent does not have, so the exact command is handed to JJ:

  ```powershell
  Set-NetConnectionProfile -InterfaceAlias "Wi-Fi" -NetworkCategory Private; New-NetFirewallRule -DisplayName "Command Bridge (home Wi-Fi)" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8765 -LocalAddress 192.0.2.42 -RemoteAddress LocalSubnet -InterfaceAlias "Wi-Fi" -Profile Private
  ```

  The first half is needed because Windows has his home Wi-Fi on the **Public** profile, where a
  Private-only rule never applies. (An existing broad "python.exe, any port, any profile" allow rule may
  already let the port through; this narrow rule is what it should be.)
- **FR9 — Update in place.** `versionCode` 5, `versionName` 0.5.0.

## Acceptance criteria

- **AC1** The LAN address chooser picks the up, 802.11, RFC 1918 adapter and never an Ethernet, VPN,
  virtual, link-local or down one; with none it returns nothing (pytest, seen red when broken).
- **AC2** On the LAN listener a request without key/token is refused, with the token or a valid device
  key is served, from a peer outside the subnet is refused even with the token, and `/pair/exchange`
  is reachable from a subnet peer without a token; on the loopback listener nothing changes (pytest).
- **AC3** `/pair/new` on a LAN server returns `lan` and the links carry it (pytest).
- **AC4** The app parses a link with `lan` only, `base` only, and both; refuses a public or `http`
  `lan`, one with no valid pin, a missing port, and a link with neither (Kotlin unit test).
- **AC5** The path chooser prefers a reachable LAN and falls back to the tunnel (Kotlin unit test).
- **AC6** The network security config's only clear-text domains are loopback and the emulator's host (read in the file).
- **AC7 (this PC)** After `serve --lan`, from this PC: the LAN URL answers `/status` with the token and
  with a freshly paired test key (revoked afterwards), and refuses without either.
- **AC8 (JJ, phone)** On his Wi-Fi the app shows `home` and talks; on cellular it shows `tunnel`;
  switching networks moves it without his help.

## Out of scope

- A microphone in a phone BROWSER over the LAN (no secure context; the app is the LAN client).
- Discovering the PC without pairing (mDNS).
