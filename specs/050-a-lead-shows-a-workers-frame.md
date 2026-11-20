---
id: "050"
title: Liaison mode is the way of working — a lead shows a worker's frame by copying it
status: done
blocked_by: ["037", "038"]
blocks: []
---

# Liaison mode is the way of working — a lead shows a worker's frame by copying it

## Overview

Specs 037/038 built liaison mode while it was an experiment. JJ, voice, 2026-10-14: *"since this
thing of you being a lead, and having agents under you who you communicate with, I think the
liaison experiment is no longer an experiment. It seems like we need to formalize all those
learnings into the actual command bridge guide. And tooling."*

The guide half is the agent-facing liaison-mode docs. This spec is the tooling half: the smallest changes that encode what agents still did by hand, and got wrong.

- **His page shows only a liaison's canvas** (spec 038: workers have no canvas). A frame a worker
  drew reaches him only once it is in the lead's lane folder. Agents did that three wrong ways: the
  worker wrote straight into the lead's folder (each edit moved the camera before 037), the lead
  re-drew it from memory (on 2026-10-08 a links card from memory sent him to the wrong page —
  *"I think you did it from memory"*), or a hand `cp` picked the wrong file when a stem had two
  extensions. JJ's ruling: *"They should write those frames on their canvas and you should take them
  from there, understand them ... and then move them to your canvas."*
- **The contract was only half in `describe`.** `liaison`'s notes say a worker's `say` is refused and
  names `brief --lane <liaison>`, but not how the lead delegates back, and `brief` still describes
  itself only as the voice-and-brains channel.

> **Completion rule:** not complete until every acceptance criterion is verified through pytest and
> pyright on the touched files.

## Functional requirements

- **FR1 — `canvas copy <frame> --from <lane> --lane <you> [--as <id>]`.** Copies one frame file from
  the source lane's folder into YOUR lane folder, byte for byte. `<frame>` is a frame id (the file
  stem) or a file name. A file op, no server needed: the canvas watcher renders the copy like any
  other new file. Overwriting the same file (same id, same extension) is a refresh and is allowed.
- **FR2 — Refusals carry their remedy** (`invalid_input`, exit 2): no `--lane` or `--from`, or the
  two are the same lane; no source folder; no frame by that id (remedy lists the source lane's frame
  ids); an id that matches two files in the source (name the file); a destination file with the same
  id but another extension, which would make a duplicate id (remedy `--as <new id>`).
- **FR3 — The result names the next step**: `{copied, id, from, to, path, next}`, where `next` is
  `point --lane <you> <id> --look`, then `say` — in liaison mode a copy, like any edit, never moves
  the camera.
- **FR4 — `describe` states the liaison contract without "experiment"**: `liaison`'s notes add the
  delegation direction (`brief --lane <worker> "[from <lead>] ..."`) and that a worker's frame
  reaches him through `canvas copy`; `brief`'s notes say it is also the liaison channel, both ways;
  `canvas` documents `copy`, `--from` and `--as`.
- **FR5 — A worker's refused `say` points at the canvas route too**: its `next` tells the worker to
  draw on its own canvas and name the frame in the brief, so its lead can copy it.

## Acceptance criteria

- **AC1** `canvas copy` copies by id and by file name, refreshes the same file, and `--as` renames
  the copy (pytest, through `cli.main`).
- **AC2** Each FR2 refusal returns `invalid_input` with a remedy and exits 2 (pytest).
- **AC3** `describe` documents `copy`/`--from`/`--as`; the describe contract tests stay green; the
  `liaison` and `brief` notes carry the `[from <lead>]` delegation and `canvas copy` (pytest).
- **AC4** A worker's refusal `next` names `canvas copy` (pytest).
- **AC5** `pyright` is clean on `command_bridge/cli.py` and `command_bridge/liaison.py` for the new
  code.

## Out of scope

- Copying a frame's sibling assets (an `.html` frame that loads a local image). A frame is one file
  today; when a multi-file frame appears, this verb grows a flag.
- Server-side enforcement that only a lead copies into its own folder. `--lane` is self-declared on
  every verb; the tool stays dumb.
