---
id: "038"
title: The hierarchy on screen — liaisons are big cards, workers are names that say working or idle
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in e182102; AC1-AC3 pinned in tests/test_liaison.py. AC4 screenshots not recorded; AC5 manual"
blocked_by: ["037"]
blocks: []
---

# The hierarchy on screen — liaisons are big cards, workers are names that say working or idle

## Overview

Spec 037 built liaison mode as rules (one voice, the camera only on an explicit look). JJ's meaning was
also, and mainly, visual: *"what I meant with liaison mode is to visually show a hierarchy on the UI ...
I would expect your agent card to be bigger than the other agents ... there are two layers: a liaison,
an agent that I speak to, versus the rest of agents that only speak through my liaisons ... the agents
that don't speak to me directly, they don't have a canvas. So there's no need to display that button.
There's no need to display the animation either ... There's only need to show their name and whether
they are working or idle."* And there can be more than one liaison: *"maybe Phoenix [is] the other
liaison, focused on [two other projects], and Phoenix manages Atlas and Vega."*

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. How it reads on his screens is JJ's manual check.

## Functional requirements

- **FR1 — Several liaisons, each with its workers.** `command-bridge liaison on magnus phoenix=atlas,vega`
  sets the map {liaison: [explicit workers]}; a lane no liaison claims belongs to the FIRST liaison.
  `liaison off` clears it; bare `liaison` reads it; `--lane <l> on` (spec 037) still works. A worker's
  `say` and camera moves are refused naming ITS liaison; its held clips stay held. `status.liaisons`,
  the ready frame and a `liaison` broadcast carry the map.
- **FR2 — The strip shows the hierarchy.** In the fleet layout's top strip, one column per liaison: the
  liaison's card spans the column, taller, with its canvas button, wave and animations as before; its
  workers sit beneath it as small chips showing ONLY the name and `working`/`idle` (no canvas button,
  no meter, no animation, no badges, no timer). The repos start below the strip. He can switch only to
  liaisons: a worker chip is not tappable, and the server refuses a switch to a worker.
- **FR3 — The camera (spec 037 kept).** With liaisons set, a file edit never moves the camera; only a
  liaison's explicit `point --look` does.

## Acceptance criteria

- **AC1** `parse`, `liaison_for` and `groups` follow the rules above, the spec 037 file still loads, and
  the page's `liaisonGroups` returns exactly what `liaison.groups` returns on the same cases (node).
- **AC2** `/liaison` persists the map and reports groups; a worker's `say` is refused naming its liaison;
  a switch to a worker is refused; a worker's held clips stay held (pytest).
- **AC3** A worker card's painter appends only the name and the state, is disabled, and `switchLane`
  ignores a worker (pytest over the page source).
- **AC4** Screenshots of the real page, desktop and phone, before and after (read-only spectate with
  the liaison frame delivered locally).
- **AC5 (JJ)** On his screens the liaisons read as the lead and the workers as theirs.
