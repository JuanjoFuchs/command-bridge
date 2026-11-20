---
id: "055"
title: Fewer file operations (watchdog, one registry entry per lane, herdr every 5 s), and background jobs count as work
status: done
blocked_by: ["052", "054"]
blocks: []
---

# Fewer file operations, and background jobs count as work

## Overview

Spec 054 cut `serve` from ~22,600 to ~2,300 file operations a second (live, measured after the
14:43 restart, a page connected). JJ, 2026-10-15 14:47-14:49, approved three further steps, and on
the dependency: *"Yes, I would use watchdog too. I don't know why we chose not to."*

And at 14:50, on the strip and the cards: *"I see Atlas as idle. But I don't think it's idle. It's
executing something and waiting for that to finish."* herdr said `done`, and atlas had three shells
running in the background (its session log shows two real jobs launched 18:45 UTC and ending 18:52, plus a
backgrounded `command-bridge watch`).

## Functional requirements

- **FR1 — `watchdog` is a dependency** (pyproject, requirements.txt, `doctor`'s dependency check).
- **FR2 — The canvas watcher scans when told to.** A watchdog observer (ReadDirectoryChangesW on
  Windows) on the canvas root wakes the existing scan: on a change event (coalesced 50 ms), every
  `POLL` (0.2 s) while a change is settling, and otherwise every `FALLBACK_POLL` (5 s), the net for a
  path that delivers no events. The scan, debounce, hash-diff and ignore rules are unchanged, and no
  event ingests anything by itself. No watchdog, or an observer that dies: poll at `POLL` as before.
  The first scan (the seed) runs in `start()`, so a file created right after start is never mistaken
  for one already on screen.
- **FR3 — One registry entry per lane.** Registering a lane deletes that lane's older registrations
  (panes that are gone). `command-bridge fleet prune` does the same for every lane at once, for a
  registry that piled up before. On 2026-10-15: 160 files for 17 lanes, 143 removed.
- **FR4 — herdr at most every 5 s** (`HERDR_STATUS_TTL_S`), however often the activity broadcast runs.
  (The broadcast already runs only while a page is connected.)
- **FR5 — A background job of its own is work.** The session log's `bg_work`: a backgrounded Bash job
  or async subagent still running (no task-notification yet, within `_BG_PENDING_MAX_S`). A job that
  only listens (`... watch` / `... wait` subcommands such as `work_watch.py watch` or
  `agent-mail wait`, `tail -f`, `Get-Content -Wait`, `command-bridge watch`) is not work, and no
  longer counts in `work_pending` either. On the card, herdr idle/done plus `bg_work` reads as working.
- **Not done: the session-log pass on watchdog.** Its remaining cost after FR3 is ~570 operations per
  2 s pass, and the logs live under several Claude config folders; not a clean win.

## Acceptance criteria

- **AC1** A new frame lands by notification; an idle folder is scanned at most once in 1.5 s; without
  watchdog it polls at `POLL`; a dead observer falls back to `POLL` within `FALLBACK_POLL` (pytest,
  real observer on a temp folder). The idle check was seen red with the interval forced to `POLL`.
- **AC2** `prune_registry` keeps the newest entry per lane and leaves non-registry files; registering a
  lane supersedes its older panes and leaves other lanes alone (pytest).
- **AC3** herdr is asked once per TTL (pytest).
- **AC4** `bg_work`: a running background job is work; listeners are not; a finished job is not
  (pytest, the atlas case). The card: herdr done/idle plus `bg_work` → working (`crewstrip.py`).
- **AC5** `coldstart.py --verify --brief`: a fresh wheel install's `doctor` is ok with watchdog.
- **AC6** Measured: live 2,336 ops/s before (pid 51796, page connected). Modelled after: watcher
  ~20/s idle (101 ops per scan, every 5 s), fleet pass 574 ops per 2 s (~287/s, from 1,471 before the
  prune), herdr ~710 ops per call every 5 s (~142/s) → **~450 ops/s**. The live figure needs a restart.
