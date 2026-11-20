---
id: "018"
title: A focused frame is fully visible, and the canvas ratio is exposed so agents author to it
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in ea38fff; AC4/AC5 pinned in tests/test_canvas.py, AC1-AC3 by scripts/framefit.py. Outstanding: FR4 vault guide note, AC6 manual"
blocked_by: []
blocks: []
---

# A focused frame is fully visible, and the canvas ratio is exposed so agents author to it

## Overview

When the camera focuses a single frame today, the fit makes the frame's **width** fill the viewport.
A frame that is much **taller than it is wide** then overflows vertically — its top and bottom fall
off screen and JJ cannot see the whole thing (`canvas/page.py`, the focus-fit path). He wants two
things so this stops happening: **(1)** a focused frame should be **fully visible**, and **(2)** the
**canvas's available aspect ratio should be exposed to agents** so they author diagrams that match
the canvas shape (a wide canvas → a wide diagram) rather than tall frames that never fit.

The viewport is already reported per lane by the page and surfaced in `status` (`_viewport`,
`_status`) — so the ratio is *almost* available already; this spec makes it explicit and makes the
focus-fit honor the full frame.

> **Completion rule:** This spec is not complete until all acceptance criteria are verified through
> the testing methodology below (a headless render at known viewport sizes, asserting the focused
> frame is fully within the viewport; plus JJ's manual confirmation). Build-only verification is
> insufficient; iterate until verification passes.

**Prompt (voice, 2026-09-11):** *"the camera focus sometimes focuses on a frame's width, but frames
that have a lot more height than width, by making the width fill up the canvas, do not allow me to
see the full height. I would prefer the frames followed the same ratio as the canvas — you should
have a way to measure that based on the size of the window where this is rendering — so the agents
are aware of that and can draw their diagrams following that same ratio."*

## Goals

- A focused frame is **fully visible** — no clipped top or bottom — at any real viewport size.
- The canvas's **available aspect ratio** is a value agents can read, so they can shape a diagram to
  the canvas instead of guessing.
- The long-document reading affordance (fit width, park at the top, pan down) is **preserved** for
  frames that genuinely cannot fit at a readable size — the fix targets diagrams, not documents.

## Requirements

### Functional Requirements

- **FR1 — a focused frame fits fully (contain).** `look <id>` frames the whole frame within the
  current viewport — bounded by the **more constraining** axis — so a tall frame shows its full
  height and a wide frame its full width. The frame is centered in the leftover space. This replaces
  the width-fills-viewport behavior for frames that would otherwise overflow.
- **FR2 — preserve the long-document fallback.** If containing the whole frame would shrink it below
  a readable size (a genuinely long document, not a diagram), keep the existing behavior: fit the
  width and park at the top so JJ pans down. FR1 wins whenever the whole frame fits at a readable
  scale; FR2 is the fallback only when it does not.
- **FR3 — expose the canvas aspect ratio to agents.** `status` reports the live lane's viewport
  **aspect ratio** (and the width/height it came from) as a first-class field, and `command-bridge
  describe` documents it, so an agent can read "the canvas is ~16:9 wide" and author to it. When no
  page is connected there is no viewport, and the field says so rather than guessing (today's
  `viewport: null` contract).
- **FR4 — author-to-ratio guidance (guide, not code).** The Command Bridge canvas guidance instructs
  agents to shape a frame toward the canvas ratio — a wide canvas gets a wide diagram — using the
  ratio from FR3. This is a change to the agent-facing canvas docs, recorded here so the behavior has
  one home; it is not an acceptance criterion of the code.

### Non-Functional Requirements

- **NFR1 — one measurement source.** The ratio agents read (FR3) and the ratio the fit uses (FR1) are
  the **same** measured viewport the page already reports — never a second, inferable value that can
  disagree.
- **NFR2 — no change to `set`/authoring surface.** Frames are still authored exactly as today
  (`--mermaid`/`--svg`/…); nothing forces a frame's own dimensions. The change is in the *fit* and in
  *exposing* the ratio, not in constraining what an agent may draw.

### Technical Constraints

- **TC1.** The viewport is measured by the page and pushed to the server (`_viewport[lane]`), which is
  the only honest source (a headless shot has a different viewport than his window). Do not infer it
  server-side.
- **TC2.** "Readable size" (the FR1/FR2 threshold) is a rendering judgment the page owns; keep the
  threshold with the fit logic, not in the CLI or server.

## Key Decisions

- **KD1 — fit-to-contain, with the document fallback, not letterboxed frames.** Do NOT pad every frame
  to the viewport ratio (letterbox bars look broken and change authored content). Instead, *fit* the
  whole frame and let agents *author* toward the ratio (FR1 + FR3 + FR4). This fixes the complaint
  without dictating frame geometry.
- **KD2 — ratio is a derived, reported field, not a new input.** It is `viewport.width /
  viewport.height` from the already-reported viewport, surfaced in `status`; agents read it, the tool
  does not accept it.

## Contracts

- **`status.canvas`** (the canvas half `command-bridge status` folds in, from `/canvas/status`) gains
  a `viewport` for the live lane:
  ```json
  "viewport": { "visible": [...], "partial": [...], "offscreen": [...],
                "width": 1280, "height": 680, "aspect": 1.88, "scale": 1.0 }
  ```
  with `aspect = width/height` (2 dp), and `viewport: null` unchanged when no page is connected. The
  existing `visible`/`partial`/`offscreen`/`scale` fields ride through untouched (NFR2); `width`,
  `height`, `aspect` are added.
  - **Folded back (measured 2026-09-11): `width`/`height` are the CANVAS's available area — the
    `#view` element = the window MINUS the ~40px meeting header — not the raw window.** That is the
    honest "available aspect" a frame must fit and author toward (FR3 says "the canvas's available
    aspect ratio"), and it is the SAME rect `zoomTo` fits to (NFR1). So a 1280×720 window reports
    `1280×680, aspect 1.88`, not the `720 / 1.78` a naive reading of the window would give. The
    example above is corrected to real numbers.
- **`command-bridge describe`** documents the `viewport.aspect` field (under `status.returns`,
  `canvas.viewport`) and that an agent should author a frame toward it.
- **`look <id>`** result shape is unchanged; only the resulting camera transform differs (contain vs
  width-fill). The contain-vs-fallback FLOOR is `READABLE` in `page.py`, **lowered 0.62 → 0.30**:
  measured with `scripts/framefit.py`, tall/wide diagrams and status boards contain at scale
  **0.42–0.52** while a genuinely long markdown document contains at **~0.07**, so 0.30 separates the
  two clusters with clear margin — the diagrams contain (FR1), the long document still falls back
  (FR2). This is the one "readable size" knob (TC2).
- **No change** to `set`, the frame content model, or the camera-verb off-lane behavior (that is
  spec 017).

## Implementation Tasks

- [x] Change the single-frame focus-fit to fit-to-contain (bounded by the tighter axis), centered
  (FR1), keeping the below-readable-size → fit-width-park-top fallback (FR2). — `canvas/page.py`
  `zoomTo` already contained-then-fell-back; the fix was the FLOOR. `READABLE` lowered 0.62 → 0.30
  (see the measured calibration in Contracts below). Contain + centering come from the existing
  `camFor`/`frameBox` (both axes, centered); the fallback branch is unchanged.
- [x] Add `aspect` (and surface `width`/`height`) to the reported/`status` viewport (FR3); document it
  in `describe`. — `page.py` `report()` now sends `width`/`height` (the measured `#view` rect);
  `canvas/server.py` `viewport_with_aspect()` derives `aspect = width/height` (2 dp) and both
  `_status` and `canvas/aio.py handle_canvas_status` surface it (null when no page); `cli.py` documents
  `status.returns["canvas.viewport"]`.
- [ ] Update the agent-facing canvas docs with the author-to-ratio guidance (FR4). —
  **OUT OF SCOPE for the implementer (a docs edit); the main agent owns it. Not a code AC.**
- [x] Extend the layout/shot harness to focus a tall frame at several viewport sizes and assert the
  whole frame is within the viewport. — `scripts/framefit.py` (new): renders `/canvas` at several
  viewports, focuses tall / wide / board / long-doc frames, measures each frame's box vs the
  viewport, and drives `/canvas/status` for the aspect + null cases and `describe` for AC5. A
  fast pure-suite guard for the derivation + null lives in `tests/test_canvas.py`.

## Acceptance Criteria

- [x] **AC1** — focusing a frame taller than the viewport shows its **full height** (top and bottom
  within the viewport). *(kittest-snapshot / integration: headless render at a known viewport, focus
  the frame, assert the frame's bounding box ⊆ the viewport.)* — `scripts/framefit.py` cases `tall`
  (400×1400 in 1280×720 → contained at scale 0.41, card top 80 / bottom 680 within view 40–720,
  centered horizontally) and `board` (520×1500 in 1280×800 → contained, full height, centered). Both
  were width-filled and overflowing before the floor change.
- [x] **AC2** — focusing a frame wider than the viewport shows its **full width**, centered.
  *(integration, same method.)* — `framefit.py` cases `wide` (1600×300, centered vertically:
  top/bottom gaps 208/209) and `widep` (1600×260 in 915×412, now contained-and-centered instead of
  parked at top).
- [x] **AC3** — a genuinely long document still fits width and parks at the top (fallback intact).
  *(integration: a tall markdown doc; assert fit-width + top-aligned.)* — `framefit.py` case `doc`
  (a 40-section markdown; contain-scale ~0.07 < the 0.30 floor → fit-width, parked at top, overflows
  the bottom).
- [x] **AC4** — `status` reports `viewport.aspect` (= width/height) for the live lane, and `null` when
  no page is connected. *(integration: drive with/without a client; assert the field.)* —
  `framefit.py` (viewport null with no client at startup; `viewport.aspect == round(width/height,2)`
  with a page connected) + `tests/test_canvas.py::test_canvas_status_reports_the_live_viewport_aspect_and_null_without_a_page`
  and `::test_viewport_with_aspect_derives_the_ratio_and_handles_the_no_page_case`.
- [x] **AC5** — `command-bridge describe` documents `viewport.aspect`. *(integration: grep the
  describe output.)* — `framefit.py` greps `describe`; `tests/test_canvas.py::test_describe_documents_the_viewport_aspect_field`.
- [ ] **AC6** — JJ focuses his status board and sees the whole thing, top to bottom. *(manual — the
  perceptual check.)* — **left for JJ (manual).** AC1's `board` case is the automatable proxy.

## Testing Approach

### Validation Steps
1. Headless render (the `scripts/layout.py` / shot harness) at several viewport sizes; `set` a tall
   frame, focus it, assert its box is fully inside the viewport (AC1); repeat wide (AC2).
2. A long markdown document → assert the fit-width/park-top fallback still triggers (AC3).
3. Drive `status` with and without a connected page; assert `viewport.aspect` and the `null` case
   (AC4); grep `describe` (AC5).
4. Manual: JJ focuses the live status board and confirms full visibility.

### Test Cases
| Input | Expected |
|-------|----------|
| focus a 400×900 frame in a 1280×720 viewport | full height visible, centered horizontally |
| focus a 1600×300 frame | full width visible, centered vertically |
| focus a very long markdown doc | fit width, parked at top (fallback) |
| `status`, page connected | `viewport.aspect` present (= w/h) |
| `status`, no page | `viewport: null` |

## Out of Scope

- Forcing a frame's authored dimensions or letterboxing frames to the ratio (KD1).
- Queuing an off-lane `look` — that is spec 017.
- Auto-reflowing an already-drawn diagram to a new ratio — agents author to the exposed ratio; the
  tool does not rewrite content.

## References
- `canvas/page.py` — the focus-fit path (FR1/FR2) and the viewport the page reports (FR3).
- `canvas/server.py` — `_viewport` / `_status` (where `aspect` is surfaced).
- `specs/015-a-canvas-he-can-draw-on.md`, `specs/016-lanes-over-transcript-sine-wave-agents.md` — the canvas + meeting layout this fits within.
- `specs/017-queue-off-lane-camera-moves.md` — sibling: makes the focus a lane-switch replays land off-lane too.
- The agent-facing canvas docs — where FR4's author-to-ratio guidance lands.
- The project notes.
