---
id: "056"
title: A /status call costs ~14 file operations, not ~82
status: done
blocked_by: ["055"]
blocks: []
---

# A /status call costs ~14 file operations, not ~82

## Overview

After specs 054/055 were restarted live (15:13, pid 42648) the server still did ~2,200 non-read/write
I/O operations a second with a page connected. The coordinator asked what they actually are.

**Measured, on an isolated server** (scratch dir and HOME, port 8799, voice off), adding load in phases:
idle 46/s; plus 8 agents polling `/status` at 1 Hz (what an agent in `watch` does) 647/s; plus one page
websocket 1,119/s. So the remainder is mostly `/status`, which every `watch` loop requests once a
second (five times a second while he talks), not the canvas or the fleet.

One `TunnelState.snapshot()` cost **82** file operations: `store.log_path` ran `os.makedirs(exist_ok=True)`
(~20 operations) and was resolved three times per snapshot (`last_turn_id`, `pending_turns`,
`lane_unanswered`); `config._in_source_checkout` stat'ed `pyproject.toml` / `.git` each time; and
`TurnDetector.describe` checked its model file twice.

## Functional requirements

- **FR1** `store.log_path` creates a directory once per process, not on every call.
- **FR2** `config._in_source_checkout` remembers a yes per `ROOT` (a checkout cannot stop being one);
  a no is still asked each time.
- **FR3** `TurnDetector.describe` checks the model file once per call.

## Acceptance criteria

- **AC1** `log_path` twice on one directory calls `os.makedirs` once (pytest; seen red first).
- **AC2** Re-measured: one snapshot 82 → **14** operations; the isolated server with 8 pollers
  647 → **231**/s; with a page as well 1,119 → **629**/s. Full suite and pyright as before.

## Not file operations, and not cut here

The rest of each request (~9 operations) is the HTTP request itself on the socket (accept, receive,
send, close: AFD calls, not file opens, so nothing Defender's file scanner inspects), and the page's
audio websocket is socket I/O too. The `watch` CLI processes that poll `/status` also read the turn
log in their own processes; that load is theirs, not the server's, and reducing it means a push
instead of a poll, a design change.
