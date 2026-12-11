---
id: "070"
title: A turn a background watch took and nobody read comes back, on the next foreground watch or the next say
status: draft
blocked_by: ["028", "029"]
blocks: []
---

# A turn a background watch took and nobody read comes back

## Overview

A watch counts his turns as read the moment it hands them over. A background watch hands them to an output file, and
the agent may never open it: a completion notice that lands mid-turn looks like every other, so the agent re-arms and
moves on. His turn 28389, "I want you to increase your effort to high", went this way: a background watch took it and
printed it to a file; a foreground watch two seconds later found it consumed and came back quiet; the lead answered
only his previous turn. His words: *"I think you have ignored my request to switch your thinking effort to high."* ·
*"Check the turns because I did say it. Was it ignored?"* The server cannot see a file being read, so the fix stands
where the agent acts: the next foreground watch and the next say.

## Functional requirements

- **FR1 — Background watches unchanged.** A background watch reads and returns turns as before; it says it is
  background on its open and on every `/consumed`, which also names the turn ids it handed over.
- **FR2 — Unseen.** The server keeps, per lane, the ids of turns a background watch handed over that nothing has shown
  the agent read. A foreground watch's `/consumed` clears the ids it handed over.
- **FR3 — A foreground watch hands them back.** Its open is answered with `redeliver_since` (the earliest unseen id
  minus one); it reads again from there, and every turn up to where it started is marked `redelivered: true`. A
  background watch is never told: its result could go unread again.
- **FR4 — The say gate.** A say on a lane with unseen turns is refused `unread_turns` with their full text, read from
  the turn log, marked `from_background_watch`, which counts as reading them (spec 029 FR9). A say carrying
  `--seen <cursor>` at or past them clears them and passes; one short of some is refused with those. The worst case
  is one refusal, never a lost turn and never a wake.
- **FR5 — The reply carries it.** Every watch result with turns has `next_say`: `say --lane <you> --seen <cursor>
  "<your reply>"`, so an agent that read the result and answers with it pays nothing.
- **FR6 — Survives a graceful restart, ids only.** The unseen ids are kept with the briefs in the restart file; never
  his words.

## Acceptance

- A background watch consumes turns 1 and 2: they are unseen. A foreground watch then opens: it is told to read
  again from 0, and returns 1 and 2 marked redelivered, and they are no longer unseen.
- A background watch that opens is never told to read again.
- A say with no `--seen` while 1 is unseen is refused with turn 1's text, and the next say passes.
- `--seen 1` with 1 and 2 unseen is refused with 2 only; `--seen 2` passes and clears both.
- Unseen ids survive a graceful restart, and the restart file holds no turn text.
- The 28389 shape reads red on `scripts/unread_watch_context.py`, which lists every turn printed to a watch output no
  later tool call read.
- `describe` documents `--seen`, `next_say` and `redelivered`.
