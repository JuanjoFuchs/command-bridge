---
id: "029"
title: Lanes follow herdr's order, keep a colour of their own, and a refusal hands over what it knows
status: in_progress
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in fbaf86b; AC1-AC7 pinned in tests. Outstanding: AC8 fails today, the roster has drifted: 29 hues, minimum pairwise deltaE 6.5 (hubble/procyon) against LANE_COLOR_MIN_DE 25, and no test checks the roster. AC9 manual"
blocked_by: []
blocks: []
---

# Lanes follow herdr's order, keep a colour of their own, and a refusal hands over what it knows

## Overview

Three asks from one voice stretch on 2026-10-08, all about the lane room being honest with him without
a teardown or an extra round trip.

1. **Order.** The lane strip lists lanes in the order they were registered (`lane add` appends). herdr
   shows the same agents left to right in pane order, and the two drift every time an agent is torn
   down and brought back: after Lyra's return the strip read `magnus, sirius, atlas, vega, phoenix,
   lyra` while herdr read `magnus, vega, sirius, atlas, phoenix, lyra`. The only way to move a lane
   today is to remove and re-add it, which kills that agent's watch.
2. **Colour.** A lane's colour comes from the roster (`COMMAND_BRIDGE_ROSTER`, `agents.<name>.hue`),
   falling back to its POSITION in the six-hue `LANE_HUES` palette. Root causes of the collisions he
   sees:
   - **The roster has near-duplicates.** Measured (CIE76 ΔE): phoenix `#e0a03a` vs sirius `#c9a227`
     **12.7**, magnus `#3b6fe0` vs castor `#6d5ee0` 18.8, kepler `#9a4fc4` vs castor 19.3. Phoenix and
     sirius ran side by side today and read as one amber.
   - **An unrostered lane takes a positional hue**, from a palette whose six entries were never checked
     against the roster, so it can land on a roster agent's colour (the Codex trial lane `astra`
     today), and the 7th unrostered lane repeats the 1st.
   - **The positional fallback moves when the set changes**: a lane's colour depended on who else was
     registered, the opposite of "blue is magnus".
3. **Refusals (028 follow-up).** A `unread_turns` refusal hands over the turn text but leaves the read
   cursor alone (spec 007's design), so the agent's next `say` is refused again (`refusal_repeat: 1`)
   until it runs a separate `watch`, a round trip spent re-fetching text it already holds. A
   `user_speaking` refusal returns nothing of what he has said so far, though the server has already
   transcribed it.

> **Completion rule:** not complete until every acceptance criterion is verified through the testing
> approach below (pure-suite tests plus JJ's manual check). Build-only verification is insufficient.

**Prompt (voice, 2026-10-08 16:02):** *"Whenever we bring up lanes, I would like to make sure that the
order of the lanes in Command Bridge follows the order of the lanes in herdr."* · *"I think we might
need tooling on Command Bridge to be able to move lanes without tearing them down, right? And same with
the colors. I would like the colors of the lanes in Command Bridge to be unique to which agent … unique
to each agent, or to a set of agent responsibilities, even though I know we might be constrained on
colours in Claude Code, but that should not constrain Command Bridge."* · *"If the say rejects something
because I am still speaking, whatever has already been transcribed should be returned on that rejected
say. Why force you to another watch?"*

## Goals

- Reorder lanes live, with nothing lost: no watch, brief, held clip or cursor disturbed.
- herdr's launcher keeps Command Bridge's lane order equal to the pane order, automatically.
- Every lane in the room has a colour of its own, stable for that agent's NAME across restarts,
  re-adds and whoever else is up; Command Bridge's palette is its own, not Claude Code's.
- A refused `say` is recoverable by saying again: no extra `watch` for text already handed over.

## Requirements

### Functional Requirements

**Order**
- **FR1 — `lane order <name> <name> ...`.** Puts the listed lanes first, in that order; unlisted lanes
  keep their relative order after them. The default lane may go anywhere. An unknown name is refused
  (`unknown_lane`), a duplicate is refused (`bad_order`), both with `{error, code, remedy}`, and nothing
  changes on a refusal.
- **FR2 — live and lossless.** The new order is published to the page the same way `lane add` publishes
  (`_set_lane(..., why="order")`); the live lane, watching lanes, held clips, pending briefs and cursors
  are untouched.
- **FR3 — persisted.** Written with the lane set (`<session>.lanes.json`) on the change, and restored on
  start, including the default lane's position (today the default is always re-created first).
- **FR4 — herdr keeps it in step (vault).** `scripts/herdr-grid.ps1` calls `command-bridge lane order`
  with the row's pane order (pane name → agent) after it boots an agent and after `-Even`. Best-effort:
  a failure warns and never fails the launch.

**Colour**
- **FR5 — one resolved map from the server.** The server sends `lane_colors` covering EVERY registered
  lane (ready frame and every lane message): the roster hue for a roster agent; for any other lane a hue
  assigned once and persisted by name in `<session>.lane_colors.json`.
- **FR6 — an assigned hue is distinct.** It is picked from Command Bridge's own wide palette as the
  candidate farthest (CIE76 ΔE) from every roster hue and every previously assigned hue, so it can never
  collide with an agent that is not up right now either. Stable per name thereafter.
- **FR7 — clashes are reported, never silently repainted.** The `lane` responses carry
  `color_clashes`: pairs of REGISTERED lanes whose colours are closer than `LANE_COLOR_MIN_DE`. The
  roster stays the source of truth for a roster agent's colour (repainting it by order would break "blue
  is magnus"); the fix for a roster clash is the roster.
- **FR8 — the roster itself is made distinct (vault).** The near-duplicate roster hues are replaced so
  every roster pair is at least `LANE_COLOR_MIN_DE` apart.

**Refusals**
- **FR9 — a refusal that hands over the text counts as reading it.** When a `unread_turns` refusal
  carries the full text of EVERY unread turn for the lane (nothing truncated by
  `UNREAD_ON_SAY_MAX`), the server advances that lane's read cursor exactly as a `watch` delivering them
  would (cursor, per-lane cursor, persistence, the `consumed` broadcast, the lane now holding turns), and
  the payload says so (`marked_read: true`, `cursor`). The agent folds them in and says again; no
  `watch`. When truncated, today's behaviour stands (`marked_read: false`, `remedy` is the watch).
- **FR10 — `user_speaking` returns what he has said so far.** The refusal carries `partial`: the
  committed pieces of the in-progress turn, or the live partial preview, or `""`. It is a preview, not a
  turn: the finished turn still arrives through `watch`, so nothing is marked read.
- **FR11 — `describe` and the CLI `next`** say both in the same commit (Convention 3).

### Non-Functional Requirements

- **NFR1 — no model.** Ordering is a list operation; colour is arithmetic on hex values.
- **NFR2 — colour never stops the server.** A bad roster or colour file degrades to the palette.

### Technical Constraints

- **TC1.** `LaneRegistry.reorder(names)` holds the order rule (pure, testable).
- **TC2.** A pure `colors.py`: `delta_e(a, b)`, `resolve(lanes, roster, assigned) -> (colors,
  assigned)`, `clashes(colors, min_de)`. The server only wires it.
- **TC3.** `LANE_COLOR_MIN_DE` lives in `config.py` with the reason.

## Key Decisions

- **KD1 — reorder is its own verb, not remove + add.** Remove kills the agent's watch and drops its
  holds; JJ asked to move lanes "without tearing them down".
- **KD2 — per agent, not per role.** He offered either; the roster already ties one hue to one agent and
  one role, so per-agent satisfies both. Role-keyed palettes are out of scope.
- **KD3 — the roster wins for roster agents; clashes are reported.** A server that re-hued a roster
  agent to avoid a neighbour would make its colour depend on who else is up, which is the bug being
  fixed.
- **KD4 — FR9 reverses spec 007's "say never advances the cursor" for the full-text case only.** 007's
  reasons were that an agent ignoring `unread` would lose the turns and that the divider would jump on a
  reply. The first no longer holds: an agent that receives the full text has read it exactly as much as
  from a watch, and 028 made the refusal the normal path, not a mistake. The second does not apply: a
  refusal is not a reply, and the divider moving on a delivery is what it does for `watch`.

## Contracts

- `command-bridge lane order magnus vega sirius atlas phoenix lyra` →
  `{"lane", "lanes": [...new order...], "default_lane", "broadcast", "watching_lanes", "colors",
  "color_clashes"}`.
- Refusal (`unread_turns`) gains `marked_read: bool` and, when true, `cursor`.
- Refusal (`user_speaking`) gains `partial: str`.

## Implementation Tasks

- [x] `lanes.py`: `LaneRegistry.reorder` (TC1).
- [x] `server.py`: `/lane` action `order` (FR1-FR3); restore order on start; resolved `lane_colors` on
  the ready frame and lane messages; `colors`/`color_clashes` on `/lane` replies (FR5, FR7); FR9 and FR10
  in `handle_say`.
- [x] `colors.py` (TC2); `store.py`: read/write `<session>.lane_colors.json`; `config.py`
  `LANE_COLOR_MIN_DE`.
- [x] `cli.py`: `lane order` parser and `describe`; refusal `next` text and `ERROR_CODES` (FR11).
- [x] Vault: `scripts/herdr-grid.ps1` (FR4: `Set-BridgeLanes` orders after add/remove; `-Even` only
  reorders via `Set-BridgeOrder`, never adds or removes); `scripts/agent-roster.json` hues (FR8: sirius
  `#e0e07b`, dexter `#4545d3`, castor `#45d345`; minimum pair now ΔE 26.5).
- [x] Tests: `tests/test_lane_order_colors.py`; refusal cases in `tests/test_say_speaking.py`;
  `test_say_refusal.py`, `test_say_refusal_repeat.py` and `test_watch_cursor_clamp.py` updated for FR9
  (the repeat memo and the watch-then-say loop now run in the truncated regime, where they still apply).

## Acceptance Criteria

- [x] **AC1** — `reorder`: listed first in order; unlisted keep relative order; default can move;
  unknown → `unknown_lane`; duplicate → `bad_order`; a refused reorder changes nothing.
- [x] **AC2** — `/lane order` persists the order, publishes a lane message, and leaves live lane,
  watching lanes, held clips and cursors unchanged.
- [x] **AC3** — a restart restores the persisted order including the default lane's position.
- [x] **AC4** — `resolve`: roster agents get their roster hue; an unrostered lane gets a hue at least
  `LANE_COLOR_MIN_DE` from every roster and assigned hue; the same name gets the same hue on a second
  call and after a reload of the assigned map; adding another lane never changes an existing lane's hue.
- [x] **AC5** — `clashes` reports a pair below the threshold and nothing above it.
- [x] **AC6** — FR9: a full-text refusal advances the lane cursor to the log head and a retried `say`
  succeeds without a watch; a truncated refusal leaves the cursor alone.
- [x] **AC7** — FR10: a `user_speaking` refusal carries the committed pieces' text, else the partial
  preview, else `""`.
- [ ] **AC8** — the live roster's minimum pairwise ΔE is at least `LANE_COLOR_MIN_DE`. *Unticked
  2026-11-13: it held at build (minimum ΔE 26.5), but the roster has since grown to 29 hues and 13 pairs
  are under 25 (closest hubble/procyon, 6.5). magnus decided the floor at 15:52:42: a minimum ΔE of 15,
  re-colouring only hubble, altair, alcor and antares and keeping every lead's colour; orion/vela (22.5)
  already clears that floor. Nothing checks the roster, which is how it drifted.*
- [ ] **AC9** — manual, JJ: after a restart onto this build, the strip matches herdr left to right, every
  orb's colour is distinct, and a reply refused while he talks does not cost the liaison a second call.

## Testing Approach

1. Pure suite: registry, colour functions, the `/lane` endpoint with the aiohttp test client, and the
   `say` refusal paths (AC1-AC7). Roster check as a script over the roster file (AC8).
2. Full suite `venv/Scripts/python -m pytest tests/ -q`; `pyright` on touched files.
3. Live after a graceful `stop --restart` + `serve` (magnus restarts; never while he is talking): AC9.

## Out of Scope

- Colours keyed by role or responsibility set (KD2).
- The meeting page (`meeting.py`), which keeps its positional palette.
- Reordering from the page by drag.

## References

- `specs/019-*` (lanes survive a restart), `specs/028-a-clip-never-starts-while-im-speaking.md`.
- `command_bridge/config.py` `lane_colors()` / `roster_path()`; `web/index.html` `laneHue`.
- Vault `scripts/agent-roster.json`, `scripts/herdr-grid.ps1`.
