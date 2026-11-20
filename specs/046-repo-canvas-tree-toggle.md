---
id: "046"
title: The repo canvas can draw each repo as a tree, behind a toggle
status: done
blocked_by: []
blocks: []
---

# The repo canvas can draw each repo as a tree, behind a toggle

## Overview

The repo canvas (the fleet view, spec 021) draws each repo as a box of file dots seated on a
sunflower (golden-angle) spiral, each dot a pie of which agents touched the file. On 2026-10-13 JJ
shaped a TREE alternative across mocks v3 to v7 (`sessions/dev.canvas/magnus/repo-tree-*.svg`; the
last one, `repo-tree-v6.svg`, is captioned "v7: v3 tighter, horizontal labels, one file being
touched"). On 2026-10-14 he said he prefers the sunflower but wants both, to live with them:

> "if we build it, I would like a toggle in the UI as well to switch from the sunflower pattern to
> the tree view pattern. So I can live with it for a few days and see which one I like the most."

His rules for the tree, verbatim from the 10/13 turns:

- "a tree that spawns from the middle. So the middle would be the repo root ... whenever an agent
  touches a file, I not only see the file, but also all the folders and sub-directories spawning
  from the repo root."
- "I would only like to display the files that have been touched. Using the same logic we have for
  the canvas repo. Using the same pie charts."
- "the folders have to be dots as well and those dots should still follow the logic of the pie chart
  ... what folders or subfolders have been touched by what agents, by the sum of files within them."
- "just one file as the one that's currently being touched ... the only one that has its label. With
  the whole path of folders also showing labels ... the line that traces from the root to the file to
  have a brighter color than the other lines."
- "a bit more compact ... all the labels are displayed horizontally ... the highlight is not that
  yellow; the unhighlighted should be grayish, fading into the background; the highlighted should be
  grayish white."

Presentation only: the page lays the same `lane_activity` data out differently. No server change,
no model.

## Functional requirements

- **FR1 — Toggle.** A small two-option control on the repo canvas (sunflower | tree), shown only
  while the repo canvas is (body.fleet, canvas not open). **Sunflower is the default.** The choice is
  remembered per viewer in `localStorage` (`command-bridge.repoLayout`), every access in try/catch:
  storage that throws or is empty falls back to sunflower and the toggle still works for the session.
  Switching re-lays the canvas at once (no reload, no wait for the next 2s broadcast).
- **FR2 — Same boxes, same files.** In tree mode every repo, command and no-repo box is still a box
  packed by the existing skyline packer; it holds exactly the files the sunflower would (same stale
  windows, same hidden repos). File dots keep their pies, sizes, dirty ring, age fade, hover and the
  agent edges into them.
- **FR3 — Radial tree from the root.** The box centre is the repo root. Every touched file hangs off
  the folders on its path, relative to the repo root (the git root's basename segment; for command
  and no-repo boxes, the files' common directory). A chain of folders with a single sub-folder and no
  file collapses to one node labelled `a/b/c/` (mock v7). Files are leaves on a ring whose radius is
  the smallest that keeps neighbouring dots apart; folders sit on inner rings at their depth.
- **FR4 — Folders are pies.** A folder dot is a pie of which agents touched the files under it, by the
  sum of their touches, drawn smaller than file dots and outlined so it reads as a folder. The root is
  the same pie, outlined brighter.
- **FR5 — One highlighted path per repo.** The most recently touched file in each box is the one
  "being touched": it and every folder on its path are labelled, horizontally, and the links from the
  root to it are grayish-white (`#c9ced8`) and thicker; every other link is a gray that fades into
  the background (`#3a404c`). No other file or folder is labelled in tree mode.
- **FR7 — Hover lights a path (2026-10-14, 17:22).** JJ: "when I hover over one of the dots, on the
  tree view specifically, I want also to highlight the path to the root, not only the line to the
  agents that touched the file." In tree mode, hovering a file or folder dot lights ITS path to the
  root (same colours and labels as FR5) in place of that box's default path, and the agent lines
  light as before (for a folder: the lines into every file under it). Leaving restores the default.
  Sunflower is unchanged.
- **FR8 — Rings as tight as their content (2026-10-14, 17:14).** JJ: "the distance between the
  different depths ... is too big ... we waste too much space on just space." Each ring sits at the
  smallest radius that clears the ring inside it and keeps its neighbours apart; a crowded ring
  staggers into up to three close rows. No ring may sit farther out than either rule requires.
- **FR6 — No overlap.** No two dots in a tree overlap, and labels are kept inside their box
  (shortened with an ellipsis when they do not fit).

## Acceptance criteria

- **AC1** `scripts/repotree.py` sweeps the pure layout (`diag.fleetTreeLayout`) over fixtures (mock
  v7's shape, flat, deep chain, one file, 80 files, command box, mixed no-repo roots) and asserts:
  every file seated, no two dots overlap, chains collapsed, folder pies equal the sum of their files,
  exactly one highlighted leaf (the newest) whose ancestors are exactly the labelled nodes.
- **AC2** A negative control: the same checks run against doctored layouts and must report them.
- **AC3** In the real page (static server, `?mock=fleet`, a richer `lane_activity` delivered through
  the page's own handler): the toggle is on screen with sunflower pressed by default; clicking tree
  re-seats the dots on the tree; the choice survives a reload; with `localStorage` throwing the page
  still renders, defaults to sunflower and toggles.
- **AC4** The harness starts no command-bridge server (the live session on 8765 is untouched).
- **AC5** The toggle adds no overflow: `repotree.py` asserts layout.py's claim (body scroll size within
  the viewport) at desktop and phone width with the toggle on screen. (`layout.py` itself crashes in
  its 3-lane cases on HEAD before this change — its fixture's transcript rows are gone when MEASURE
  reads them — so it cannot speak for this spec until that is fixed; its solo cases stay green.)
