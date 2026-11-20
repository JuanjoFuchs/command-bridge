---
id: "057"
title: watch waits on a server push instead of polling
status: done
blocked_by: ["056"]
blocks: []
---

# watch waits on a server push instead of polling

## Overview

After spec 056 the biggest remaining source of file operations was every agent's `watch` loop. Each
one polls `/status` once a second (five times a second while he talks), and `store.watch` re-reads the
turn log every 100 ms between those polls: ~120 file operations a second per watching agent in its own
process, ~740 a second across eight lanes (measured live, read-only, 2026-10-15), plus the server's
side of every request.

JJ, 2026-10-15 15:32-15:33, restating the proposal: *"the agents would still open a watch command, and
either have it wait foreground or backgrounded. What we're changing is the mechanisms within that
watch command, which right now is a loop, and your change proposes a push from the server. Right."* ·
*"Yes, we should definitely do that."*

## Functional requirements

- **FR1 — The contract does not move.** `command-bridge watch` keeps its flags, its return shape, every
  return reason (`turns`, `quiet`, `control`, `lane`, `ambiguous`, `context`, `idle`, `superseded`,
  `ceiling`, `server_restarting`, `no_server`, and the up-front refusals) and its semantics. `describe`
  gains one note.
- **FR2 — The server pushes `/status`.** `GET /status/stream` (Server-Sent Events, token-checked like
  `/status`) sends the snapshot at once, then again whenever it changes: the server recomputes ONE
  shared snapshot immediately after anything it broadcasts to pages, otherwise every 0.2 s while any
  speech signal is up and every 1 s when none is, and sends it to every subscriber only if it changed.
  Fields that move on their own (`uptime_s`, `frames_received`, `audio_seconds`, `lane_unanswered`,
  `canvas`) do not count as a change. A keepalive resends the snapshot every 5 s.
- **FR3 — The loop waits on the push.** While the stream is up, the loop takes `live` from the latest
  pushed snapshot instead of requesting `/status`, blocks on the next push instead of sleeping, and
  reads the turn log only when the pushed `last_turn_id` has moved past what it has read. Its decision
  logic is the same code as before. The pre-reply fast path (no wait) keeps its one direct `/status`.
- **FR4 — Fallback.** If the stream cannot be opened (an older server, no server) or drops (a restart,
  a crash, a network error), the loop continues as the polling loop it was, so a restart still ends in
  `server_restarting` exactly as today.

## Acceptance criteria

- **AC1** Every existing watch test passes unchanged; they run the polling path (no stream).
- **AC2** Against a real in-process server over the push: `turns`, `quiet`, `control` (mute),
  `lane` (switch away), `superseded`, `context`, and a server shutdown mid-wait reach the same reasons
  as the polling path, and no `/status` request is made while waiting (pytest).
- **AC3** The stream sends the snapshot on connect, pushes on a change, does not push on a change to
  an ignored field, and refuses a bad token (pytest).
- **AC4** Measured on an isolated server (scratch dir, port 8799, no voice) with 8 real `watch`
  processes, one per lane, over 20 s: **before** (polling, spec 056 already in) server 209 + watchers
  387 = **596** OS operations/s; **after** (push) server 38 + watchers 2 = **40**/s.
- **AC5** Full suite (2 known `test_lane_corpus` failures), pyright on the touched files.
