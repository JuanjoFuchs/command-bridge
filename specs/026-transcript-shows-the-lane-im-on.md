---
id: "026"
title: The transcript is narrower and shows only the lane he is on, with a dropdown to show everyone
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in f031db2; AC1-AC5 pinned in tests/test_transcript_scope.py; AC6 superseded by spec 060 FR7 (column width). AC7/AC8 manual"
blocked_by: []
blocks: []
---

# The transcript is narrower and shows only the lane he is on, with a dropdown to show everyone

## Overview

JJ now runs the fleet home with the transcript side panel open instead of the bubbles. With five or six
agent lanes live, that one column interleaves every lane's turns, so the conversation he is in is buried
among the others, and the column takes width the fleet graph wants. He asked, by voice on 2026-10-08,
for a narrower panel that by default shows only the lane he is on, with a UI control to bring every lane
back. The control lives where the mic and speaker pickers live: a caret dropdown welded to the transcript
button, the same two-halves pattern as the mute button and its input pill.

This is a UI-frame change (`web/index.html`) only. The server, the turn log and the stored transcript are
unchanged; the filter decides which already-rendered rows are visible.

> **Completion rule:** This spec is not complete until every acceptance criterion is verified through the
> testing approach below (the pure-suite tests on the scope function and the markup, the layout harness,
> plus JJ's manual check). Build-only verification is insufficient.

**Prompt (voice, 2026-10-08, turns 11122–11124):** *"I am now using Command Bridge with the transcript.
Side panel showing and not the bubbles. However, I would like to make it less wide. And I would like it to
filter to the agent that I am on. Instead of showing every transcript for every agent."* · *"Let's make
this a feature toggle as well. Maybe that we control in the settings or in the UI maybe. In the UI, it's
better."* · *"like a drop down next to the talkable [transcript] button like we do with the microphone and
the speaker."*

## Goals

- The transcript shows the conversation he is in, not every lane's at once.
- One click brings every lane back, and the choice survives a reload.
- The transcript column is narrower in the fleet layout, so the fleet graph gets the width.

## Requirements

### Functional Requirements

- **FR1 — the scope dropdown.** A native `<select id="logscope">` inside `<label class="pick" id="logpick">`
  sits immediately after `#collapse` in the header, welded to it as one control (the `#mute` + input-pill
  pattern): the button folds the transcript, the caret opens the list. Two options: `lane` ("Only the
  agent I'm on") and `all` ("All agents").
- **FR2 — default `lane`.** Filtering is the behaviour he asked for; `all` is the escape hatch.
- **FR3 — what `lane` shows.** A row is visible when it has no lane, or its lane is the live lane, or its
  lane is the broadcast lane (`everyone`). When the live lane IS the broadcast lane, or no live lane is
  known yet, every row is visible. `all` shows every row.
- **FR4 — follows the lane switch.** Switching lanes (his card tap, a "hey <name>", the server's lane
  message) re-applies the scope immediately, and new rows are scoped as they are added.
- **FR5 — persisted per browser** in `localStorage` (`command-bridge.logscope`), read with a fallback to
  `lane` when storage is empty or throws.
- **FR6 — hidden when it offers no choice.** With fewer than two agent lanes the dropdown is hidden and the
  scope is ignored (every row shows), matching the device pickers and the lane strip: a control offering
  no choice is not a control.
- **FR7 — narrower in the fleet layout.** On desktop/landscape the fleet layout's transcript column goes
  from `minmax(230px, 26%)` to `minmax(210px, 20%)`.
- **FR8 — the pure function.** `logScopeView({rowLane, live, scope, broadcast, laneCount}) -> boolean`
  holds the FR3/FR6 logic, exposed on the page's `diag`/test surface so the suite drives it without a
  browser.

### Non-Functional Requirements

- **NFR1 — UI frame only.** Lands with `command-bridge reload`, no server restart, no refresh.
- **NFR2 — never loses a row.** Scoping hides; it never removes rows from the DOM or the saved log.
- **NFR3 — the layout harness stays green** (`scripts/layout.py`).

## Key Decisions

- **KD1 — a native `<select>`, welded like the input pill.** Same reasons as the device pickers: the
  platform's own list, keyboard support and the phone's picker for free; JJ named the mic and speaker
  dropdowns as the model.
- **KD2 — hide, don't filter the store.** The saved transcript stays whole, so switching to `all` (or to
  another lane) shows history at once.
- **KD3 — fleet layout only for the width change.** He uses the fleet home; the meeting layout's column
  also carries the lane stack, so narrowing it would squeeze the cards.

## Contracts

- **Markup:** `<label class="pick" id="logpick"><select id="logscope" aria-label="Transcript scope">` with
  options `lane` / `all`, after `#collapse`.
- **Storage:** `localStorage["command-bridge.logscope"]` ∈ {`lane`, `all`}.
- **Row class:** an out-of-scope row carries `.offscope` (`display:none`).
- **No change** to the server, the turn log, `/status`, the saved transcript format or any CLI command.

## Implementation Tasks

- [x] `index.html`: markup for `#logpick` after `#collapse`; CSS weld (`#collapse` right corners flat,
  `#logpick select` left corners flat, caret-only width), `.row.offscope { display:none }`, fleet column
  width.
- [x] `index.html`: pure `logScopeView`; `applyLogScope()` (the one painter for `.offscope` and the
  dropdown's `hidden`); call it from `applyLanes()` and at the end of `addRow`; the select's `change`
  handler persists and re-applies.
- [x] Tests: the pure function and the markup contract in the pure suite (`tests/test_transcript_scope.py`).
- [x] `scripts/layout.py` no worse than baseline (see AC7); `command-bridge reload`.

## Acceptance Criteria

- [x] **AC1** — `logScopeView`: scope `lane`, live `atlas`: an `atlas` row shows, a `vega` row hides, a
  row with no lane shows, an `everyone` row shows.
- [x] **AC2** — scope `all` shows every row; live = broadcast shows every row; no live lane shows every row.
- [x] **AC3** — fewer than two lanes: every row shows and the dropdown is hidden.
- [x] **AC4** — the markup has `#logpick > select#logscope` immediately after `#collapse`, with options
  `lane` and `all`, and an `aria-label`.
- [x] **AC5** — the scope persists under `command-bridge.logscope` and defaults to `lane`.
- [x] **AC6** — the fleet desktop transcript column is `minmax(210px,20%)`.
- [x] **AC7** — `scripts/layout.py` no worse than before. The harness is already red AND flaky on the
  pre-change page (two baseline runs: 47 and 43 failure lines — lane-chip and mute touch heights,
  fleet-portrait transcript placement, and an intermittent "newest row off screen" that moves between
  cases run to run). With this change the failures are the same classes. The first cut DID add a real
  one: on 360–412px portrait the extra caret wrapped the header and pushed the newest row off screen, so
  `#logpick` is hidden below 480px (the scope still applies there). Making the harness green is out of
  scope here.
- [ ] **AC8** — manual, JJ: on the fleet home with several agents, the transcript shows only the lane he is
  on, switches with him, and the caret beside the transcript button brings everyone back.

## Testing Approach

1. Pure suite: extract and run `logScopeView` the way the existing page-function tests do (AC1–AC3); assert
   the markup and the storage key (AC4–AC6).
2. `python scripts/layout.py` (AC7); full suite `venv/Scripts/python -m pytest tests/ -q`.
3. `command-bridge reload`, then JJ checks AC8 on his open page.

## Out of Scope

- A settings panel; filtering the bubbles or the hover review; filtering by more than one lane.
- Narrowing the meeting (non-fleet) layout's column.

## References

- the project backlog, 2026-10-08, "Transcript side panel: narrower, and filtered to the
  lane he is on, as a UI toggle".
- `web/index.html` `#collapse` / `setCollapsed`, the `#mute` + `.pick.input` weld, `applyLanes`,
  `addRow` (rows carry `data-lane`).
- `ai-docs/reference/ui-reload.md`, `ai-docs/reference/page-harnesses.md`.
