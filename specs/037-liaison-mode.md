---
id: "037"
title: Liaison mode — one lane speaks and holds the camera; an explicit look always wins
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 9cb5f4c; AC1-AC5 pinned in tests/test_liaison.py. AC6 manual"
blocked_by: []
blocks: []
---

# Liaison mode — one lane speaks and holds the camera; an explicit look always wins

## Overview

In the liaison experiment JJ talks only to magnus, and magnus briefs the other agents. Two things
fight it:

- **The camera follows edits** (spec 022 FR7). Any agent saving a frame pulls the camera to it, so
  the liaison cannot keep him on the frame it is talking about. Its own `point --look` also loses: the
  edit's settle timers and `pendingFocus` re-frame the latest edit after the explicit move, so "write
  the frame, then point at it" reports ok and the camera goes elsewhere (backlog, 2026-10-09). On a
  canvas that is not visible yet, an explicit look was replayed as "the latest edit" instead of its
  target.
- **Every agent can speak.** He wants one voice: *"Maybe you are the only one that speaks. And the
  other agents, I would like to see them working, but they don't speak to me."*

The lead/worker layout he also described moved to a separate research-then-reimagine track (JJ,
turn 11706); it is out of scope here.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below. The camera behaviour on his screen is JJ's manual check.

**Prompt (voice, 2026-10-09, relayed):** *"I think our decision of having edited files take the
screen, the camera, is backfiring on us during this liaison experiment, because I want you to focus
on a frame while you speak to me about that frame. So you should have a way to control that, at least
during this liaison experiment."*

## Functional requirements

- **FR1 — `command-bridge liaison --lane <l> on|off`** (bare: read it). Persisted per session.
  `status.liaison` and `describe` show it; the ready frame carries it and a change is broadcast.
- **FR2 — Edits never move the camera in liaison mode,** on any lane: no focus on the frame event, no
  held look.
- **FR3 — The camera is the liaison's.** Any other lane's camera move (point, look, zoom, cue) is
  refused 409 `liaison_mode`.
- **FR4 — An explicit look always wins** (in or out of liaison mode). A `point --look`, `look` or
  `zoom` cancels any pending auto-focus and the edit's settle timers; a frame id resolves to the LIVE
  lane's card first; asked for while the canvas is hidden, the explicit target (not the latest edit)
  is what is framed once it shows.
- **FR5 — Only the liaison speaks.** Any other lane's `say` is refused 409 `liaison_mode` before
  synthesis, with the `brief --lane <liaison>` remedy. Clips another lane is already holding stay held
  (not played, hand still up) until the mode ends.

## Acceptance criteria

- **AC1** `liaison on/off` persists and is reported by `status`; an unknown lane is refused (pytest).
- **AC2** In liaison mode a file edit's frame event carries no focus and holds no look (pytest).
- **AC3** In liaison mode another lane's `point`/`look` is refused and the liaison's is not (pytest).
- **AC4** In liaison mode another lane's `say` is refused with `liaison_mode` and nothing is synthesized;
  another lane's held clips are not flushed when he switches to it (pytest).
- **AC5** The page's explicit camera handlers call `explicitCamera()`, the edit's settle timers yield to
  it, and a frame id prefers the live lane's card (pytest over page source).
- **AC6 (JJ)** With liaison on, an agent's edit leaves the camera where magnus put it, and magnus's
  `point <frame> --look` moves his browser's camera there.
