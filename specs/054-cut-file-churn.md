---
id: "054"
title: serve stops churning the disk
status: done
blocked_by: []
blocks: []
---

# serve stops churning the disk

## Overview

Deneb measured the live `command-bridge serve` at about 27,000 file operations a second, which kept
Microsoft Defender (MsMpEng) busy on the laptop. JJ, 2026-10-15 14:32: *"And we definitely should cut
our own churn ourselves."*

**Measured before changing anything** (2026-10-15):
- The live pid, read-only (`psutil` io_counters over 10 s): **22,609 non-read/write operations a
  second** (opens, stat queries, directory enumerations), against 245 reads and 75 writes a second.
- Each periodic path called on the real data in a separate process, counting that process's own
  operations:

| Path | Cadence | Ops per call | Ops/s |
|---|---|---|---|
| Canvas watcher scan (18 lane folders, 410 files, `iterdir` + `stat` + `is_file` per file) | 5/s | 3,321 | 16,605 |
| Fleet activity pass (160 registry entries naming only 18 session logs; each log opened per entry, its subagent folder globbed and every transcript stat'ed) | 0.5/s | 41,409 | 20,704 |

## Functional requirements

- **FR1 — The watcher lists with `os.scandir`.** On Windows a directory entry carries its size, mtime
  and type from the listing, so a scan is one enumeration per lane folder and no per-file stat. The
  200 ms poll, the settle debounce, the hash diff and every behaviour stay as they were.
- **FR2 — One read per distinct log per pass.** `build_board` reads a session log once however many
  registry entries (panes) name it; every row still gets the activity.
- **FR3 — A log that has not grown is not opened.** The tail reader stats it once and opens it only
  when its size changed since the last pass.
- **FR4 — Subagent transcripts are listed with `os.scandir`** for the same reason as FR1.

## Acceptance criteria

- **AC1** A watcher scan of 60 frame files makes no `os.stat` call, and still sees an edit, a new file
  and a deletion (pytest).
- **AC2** Five registry entries naming one log cause one read, and five rows (pytest).
- **AC3** An unchanged log is not reopened; once it grows, it is, and the new line is counted (pytest).
- **AC4** Each test was seen red against the code before the change.
- **AC5** Re-measured the same way: watcher 3,321 → **101** ops per scan (16,605 → **505**/s); fleet
  pass 41,409 → **1,471** ops per pass (20,704 → **736**/s); modelled total 37,310 → **1,241**/s.
  The live pid needs a restart to confirm.

## Out of scope

- Native change notifications (ReadDirectoryChangesW / watchdog): not a dependency, and the watcher's
  docstring explains why polling is the one engine. After FR1 a scan is ~100 operations.
- Pruning the 160 stale registry entries: reading them costs ~1,000 operations per pass; whose
  registry they are, and when an entry is dead, is a separate decision.
- `herdr pane list` (spec 052) spawns one short process per 2 s activity broadcast.
