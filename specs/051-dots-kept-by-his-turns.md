---
id: "051"
title: Repo-canvas dots are kept by his last 50 turns or the last hour
status: done
blocked_by: []
blocks: []
---

# Repo-canvas dots are kept by his last 50 turns or the last hour

## Overview

A repo file dot stayed on the repo canvas for 24 hours (`fleet.build_board(hours=24)` and the page's
`F.STALE_S`). JJ, voice 2026-10-14, 17:20: "the sunflower view is better when we have a lot of dots,
but the tree view is not so forgiving on that ... maybe instead of being fixed time, it should be
amount of turns from me. How many turns ago." Measured on that day's data (385 dots): 8h kept 383,
1h 134, the last 50 of his turns 96 (27 minutes at that pace). His decision, 17:32: "why would it be
different for the tree view than the sunflower? I would expect that rule to apply to either."

So a repo file dot stays while it was touched within his last `FLEET_RETAIN_TURNS` (50) addressed
turns OR the last `FLEET_RETAIN_MIN_S` (3600 s), whichever reaches further back. Counting his turns
means a quiet evening never wipes the board; the hour floor means a burst of talking never erases an
agent's long background job inside half an hour.

Same day, the duplicate dot: one file reached the page under two spellings (`D:\a\b` and `D:/a/b`)
and drew two dots.

## Functional requirements

- **FR1 — The cutoff.** `retain_since = min(wall of his N-th most recent addressed turn, now -
  MIN_S)`, N = `config.FLEET_RETAIN_TURNS`, MIN_S = `config.FLEET_RETAIN_MIN_S`. Fewer than N turns
  in the log: the earliest one stands in for the N-th. No turns at all: `now - MIN_S`. "His turns" are
  the session turn log's `addressed` turns across every lane, timed by their `wall` stamp.
- **FR2 — The server computes it, the page applies it.** Every activity payload (the ready frame,
  the `lane_activity` broadcast, `/fleet/state`) carries `retain_since` (epoch seconds). The turn log
  is tailed incrementally, never re-read whole per broadcast.
- **FR3 — Both views.** Sunflower and tree drop a repo file touched before `retain_since`; its age
  fade runs over the same window. A payload without `retain_since` (an older server) keeps the 24h
  rule. Non-repo files keep their own 1h rule. Command boxes follow the repo rule.
- **FR4 — One spelling per file.** fleet.py records a touched path in one canonical form: separators
  normalised and the drive letter upper-cased for a Windows path, so `\` and `/` spellings, and `d:` vs
  `D:`, are one file and one dot.
- **FR5 — Config as data.** Both numbers are named constants in `config.py` with their reason;
  `describe` states the rule.

## Acceptance criteria

- **AC1** `retain_cutoff` is pure and tested: N-th turn vs the hour floor (each side winning), fewer
  than N turns, no turns.
- **AC2** The turn-wall tail reads only appended bytes and keeps the last N walls (test).
- **AC3** `canon_path` merges `\`/`/` and drive-letter case, leaves POSIX paths alone (test), and a
  session log touching one file under two spellings yields one file entry (test).
- **AC4** `repotree.py`: with `retain_since` in the payload, a file touched before it is not drawn in
  either view, and one after it is.
- **AC5** pytest and pyright clean on what was touched.
