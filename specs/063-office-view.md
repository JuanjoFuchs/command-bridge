---
id: "063"
title: The colony view (first called the office view) — the agents as workers at their machines, drawn in three.js
status: superseded
blocked_by: ["060"]
blocks: []
---

# The colony view (first called the office view) — the agents as workers at their machines, drawn in three.js

**Superseded** (JJ: *"render tokens not included inside of Command Bridge and replace that colony
view and remove all of that code from command bridge"*): the renderer, model and art live on in Tokens Not Included;
the `colony` tab shows that app through `/tni/`. Kept as the record of what was decided. `scripts/office_*.py` stay:
TNI's art is still built from them by `scratch/office/hd_art.py`, which redirects their output.

**Renamed** (JJ: *"we should rename it, right? The new colony view"*): the repo canvas's
toggle reads `sunflower · tree · colony`; a stored `office` still opens it. The file names (this spec,
`office/`, `scripts/office*.py`) keep the first name.

## Overview

The repo canvas shows where the agents work as dots and file edges. JJ wants the same truth as a place
he can glance at: each repo a room, each agent a worker in it, its pose its state. The art is ccpulse's
original style (ccpulse, February 2026): an Oxygen Not Included-inspired colony cutaway, rooms dug
into rock, tan tile walls, flat shading, ink outlines, green CRTs, workers in green jumpsuits.

JJ: *"three.js ... isometric views of offices"* (the ask) · *"ccpulse was born because
I was trying to do this on the terminal ... But since then Opus 5.5 came out, and also three.js became
really good ... I would like to maintain the Oxygen Not Included style, but with better graphics"*
· on a clay-toy render: *"it doesn't look like Oxygen Not Included ... everything is too bubbly,
too round. I actually liked the art that we generated originally with Codex"* · *"I just wanted a higher
quality of that"* · on original / Codex HD / procedural, side by side: *"Yes, the middle one is
the look"*. That was option A: **Codex Pro's art, placed and animated by three.js.**

## Functional requirements

- **FR1 — A third repo-canvas mode.** The sunflower / tree toggle (spec 046) gains `office`, remembered
  the same way. In office mode the repo canvas area shows the office; the agent tree (spec 060), the
  transcript and the agent-state strip (spec 052) are unchanged.
- **FR2 — One room per repo with a live agent.** A room is a repo at least one up lane is working in,
  read from the same agent → repo edges the repo canvas draws (CB's own `sessions/` and `scratch/`
  writes excluded, as there). Lanes up with no repo stand in a `no repo` room. Only up lanes show (JJ,
  *"only show me the agents that are up today"*). Rooms stack like the colony art: side by side,
  then floor under floor, a ladder between floors.
- **FR3 — Each worker's pose is its real state**, read through `crewState` (the strip's and the dots'
  own reading), so the office cannot disagree with them:
  - working → seated at a terminal, typing;
  - waiting on him (a held clip, a raised hand) → standing, hand up, a warning icon over the head;
  - idle → asleep at the desk, a zZ;
  - room changed → walking to the new room (along the floor, down or up the ladder).
- **FR4 — Identity.** Each worker has a stable look per lane (hair and skin from a fixed set, chosen by
  name) and a chest badge plus a floor name tag in the lane's colour. The repo's name is a green CRT title
  in the room, rendered as text by the page (generated art garbles text).
- **FR5 — The art.** Room backgrounds and worker sprite sheets come from Codex Pro image generation
  (a Codex account of its own) in the ccpulse style, keyed off a flat chroma background into transparent
  PNGs by a committed script, and served from `web/office/`. three.js places the sprites, flips and
  cycles their frames, and adds the motion (typing, a waving hand, a breathing sleeper, a bobbing icon,
  blinking LEDs). three.js is vendored in `web/vendor/three/`.
- **FR6 — The fixture.** `?mock=office` renders two rooms: command-bridge (one typing, one waiting) and
  ccburn (one asleep), and a worker mid-walk.

## Acceptance criteria

- **AC1** The pure model `officeModel(tree, rows, edges)` returns rooms by repo, workers by up lane, a
  pose per worker matching `crewState`, a `no repo` room only when needed, and stable looks per lane
  (`scripts/office.py`, a harness on a static server, like `repotree.py`).
- **AC2** `?mock=office` renders at 1920x1080 and 390x844, every room and worker on screen, no name tag
  overlapping another (screenshots in the handoff).
- **AC3** The toggle shows `office`, and switching to it and back leaves the sunflower and the tree
  unchanged (`repotree.py` passes).
- **AC4** The asset script turns the Codex sheets into the sprites the page loads, and fails on a sheet
  whose frame count or size is off.

## Status — the first live room

Built: FR1-FR3, FR5, FR6, and FR4's name tag in the lane colour. `scripts/office.py` passes AC1, AC2 and
AC4, and `repotree.py`, `lanestrip.py` and `crewstrip.py` pass (AC3). `tests/test_office_route.py`
covers the served files. The art is Codex Pro's (`assets/office/`, generated 16:02-16:10 from the
approved `room-hd.png`), keyed by `scripts/office_assets.py`.

Not yet:
- **FR4's chest badge.** The tag carries the lane colour; a badge needs a chest point per pose and frame.
- **More than three seated workers in one room** squeeze between the three desks. A wider room, or a
  second desk row, is the fix.
- **On a phone** the rooms are small (about 300 px wide); a closer crop of the room art would help.
- **Walking** follows the floor and the ladder, but a room someone has just left disappears at once,
  so the walk starts from where it was.

## Revision 1 — rooms are kinds of work, repos and commands are machines

JJ saw the first build live on his phone (relayed by magnus, dictation corrected):

> *"It took a while to render ... it's the organization that doesn't make sense. So how about this? A
> repo is a mainframe, and the way the agents work on a repo is they stand in front of the mainframe and
> fix it. They don't sit at a computer; they fix the mainframe. And the rooms are different things ...
> another room with the commands, like git or [...] or whatever other commands, Python, the same way we
> visualize it in the sunflower view ... whenever the agents are going to run a command, they walk to the
> other room, which might mean climbing down the ladder ... then they go back to working on the mainframe.
> Another room is their sleeping quarters, with beds in the same style as Oxygen Not Included ... And
> another room where they can go and have coffee, their cafeteria. So whenever the agents are idle,
> they're free to go to sleep or to the cafeteria."*
>
> *"These rooms will need to have doors, in the same style as Oxygen Not Included. And I would like the
> names to be on top of the agents ... The rooms don't need to have names. The mainframes and the computers
> are the ones that have names on top of them, like Oxygen Not Included."*
>
> *"I would like to pan around and be able to zoom into the different rooms. And each agent, its hair or
> its clothes, should follow the agent's colours. Maybe not its hair."* · *"it's hard to read the agents'
> names ... we need to work on making the walking and climbing animations better."*
>
> *"I wouldn't want my agents sitting in front of a computer. The agents physically work on stuff"* ·
> on a machine per command family: *"Wow, yes, amazing, I love it"*

**These replace FR2-FR4:**

- **FR2′ — Four rooms, unlabelled, joined by ONI-style doors and a ladder:**
  - the **machine hall**, one mainframe per repo an up lane works in;
  - the **workshop**, one machine per command family;
  - the **sleeping quarters**, a cot per agent;
  - the **cafeteria**, a coffee machine and a table.
- **FR3′ — Where a worker is, and what it does, from the sunflower's own data.** A lane's newest activity
  decides: a repo file touch (read, edit, write; CB's `sessions/` and `scratch/` excluded) puts it at that
  repo's **mainframe, fixing it**; a command puts it at that command family's **machine, operating it**.
  An **idle** lane goes to bed or to the cafeteria (picked per lane and idle stretch, so it doesn't
  flip-flop). **Waiting on him** raises a hand wherever the worker stands. Moving between machines or rooms
  is a **walk** through the doors and up or down the ladder.
- **FR4′ — Labels like ONI's.** Each mainframe carries its repo's name above it, and each machine its
  command family's. Each worker's name sits **above its head**, big and high-contrast enough to read at
  390 px. The rooms carry no names. A worker's **clothes are in its lane colour**: the jumpsuit is
  recoloured on the GPU, and the hair stays natural.
- **FR7 — Pan and zoom** over the whole colony: drag and wheel on the desktop, drag and pinch on a phone,
  and a double-tap to fit all.
- **FR8 — Load fast on a phone.** The art ships as WebP at the size it's drawn, and the page draws a first
  frame before the full set has loaded.
- **FR9 — Motion that reads.** An 8-frame walk with feet on the floor, a climb cycle with hands on the
  rungs, a door that opens as a worker reaches it, and easing between spots.

**The machines** (JJ, on the proposal), as the sunflower's command boxes map:

| Command family | Machine | Worker pose |
|---|---|---|
| a repo's files | its **mainframe** | fixing (wrench) |
| `git` | an **archive press** (filing drawers + a stamping press) | pulling the lever |
| `rg`, `grep`, `find`, Grep, Glob | a **library** of filing cabinets | rummaging |
| `python`, `node`, `pytest`, scripts | a **workbench** / fabricator | hammering |
| `curl`, WebFetch, WebSearch | a **radio antenna** | fixing (tuning) |
| deploy, publish, `gh release` | a **launch pad** with a lever | pulling the lever |
| `herdr` | a **switchboard** | rummaging (patching) |
| `command-bridge` | a **broadcast station** (mic, ON AIR) | fixing |
| anything else | a **gear contraption** | hammering |

**What the ONI references showed** (the 8 official Steam screenshots and the wiki's building art, read
16:35): rooms are open spaces between thin tile slabs with notched brackets, not boxed frames; ladders
are vertical wooden shafts through the slabs; cots stand in a row, and a barracks is a room of them;
doors are tall, narrow two-panel units set into a wall (pneumatic mesh, or a hazard-striped airlock with a
status light); lights are hanging bulbs; the duplicants wear varied colours. Kept: the open rooms, the
ladder shafts, the cot rows, the door shapes, labels above buildings, varied colours per worker. Not
taken: ONI's own assets or its UI. The art is ours, in the approved ccpulse style.

## Out of scope (for now)

- Clicking a worker (a lane switch or a name) — the tree already does it.
- Briefs as workers walking a note to each other — the tree's lines carry briefs (spec 060).
- Token or cost overlays (ccpulse's ONI-style "overlay views").
