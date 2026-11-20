---
id: "017"
title: Queue an off-lane camera move so switching to the lane replays it before the held clip
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 06dfdf0; AC1-AC5 pinned in tests/test_offlane_look_hold.py. Spec 022 later retired the look verb; the hold is reached through say --show. AC6 manual"
blocked_by: []
blocks: []
---

# Queue an off-lane camera move so switching to the lane replays it before the held clip

## Overview

A camera verb from a lane that is **not live** is refused today: `look` / `point` / `zoom` /
`cue` return `409 "lane <x> is not live — <live> has the floor"` and nothing moves
(`canvas/server.py`, the camera-verb handler). So an off-lane agent that has just drawn something
and wants JJ to see it **cannot pre-position the camera** — when JJ switches to that lane the camera
is wherever it happened to be, not on the frame the agent meant to show. Meanwhile a held `say` from
an off-lane agent already **queues** and replays the instant JJ switches to that lane.

This spec closes the gap: a **`look` issued from a non-live lane is HELD per lane** (not refused) and
**applied the moment that lane becomes live — before the lane's held clip plays** — so JJ lands
already looking at the frame the clip is about. It is the camera half of the held-clip mechanism the
tool already has for voice (spec 013 / lane delivery).

> **Completion rule:** This spec is not complete until all acceptance criteria are verified through
> the testing methodology below (a harness that drives the socket + a lane switch, plus JJ's manual
> confirmation for the one perceptual criterion). Build-only verification is insufficient; iterate
> until verification passes.

**Prompt (voice, 2026-09-11):** *"since this bug of focusing the camera doesn't work when you're not
the live lane, maybe it should be queued, so that whenever I switch to your lane that focusing camera
plays before your turn — queued in the same order as we do with the voice."*

## Goals

- An off-lane `look` is **not lost** — it applies when JJ next makes that lane live.
- The held camera move **fires before** the lane's held voice clip, so JJ arrives looking at the
  frame the clip talks about, not at a stale view.
- **Order is preserved** relative to the voice queue: a `look` issued before a held `say` applies
  before that clip plays.
- A **live-lane** `look` is unchanged — still applied immediately.

## Requirements

### Functional Requirements

- **FR1 — an off-lane `look` is HELD, not refused.** A `look` issued from a lane that is not live
  returns a **held** result (see Contracts) instead of `409`, and records the pending camera target
  for that lane. It names the live lane and states that the move will apply when JJ switches back.
- **FR2 — replay on lane-activate, before the clip.** When a lane becomes live (JJ switches to it),
  any camera move held for that lane is applied to the camera **before** that lane's held clips begin
  playing. The visual result: the frame is focused, then the voice starts.
- **FR3 — order preserved with the voice queue.** A `look` and a `say` held on the same lane replay
  in the **order they were issued**: a `look` issued before a `say` focuses first, then that clip
  plays. A `look` issued after a clip focuses after that clip.
- **FR4 — a later held `look` supersedes an earlier one with no clip between them.** Two consecutive
  held `look`s with nothing spoken between them collapse to the last one (the camera has one
  position); the earlier is dropped, not replayed.
- **FR5 — live-lane camera verbs unchanged.** A `look` (or `point`/`zoom`/`cue`) from the live lane
  still applies immediately, exactly as today. No latency added to the live path.

### Non-Functional Requirements

- **NFR1 — no audio drop, no change to the say contract.** The held-clip delivery (spec 013) is
  untouched; this adds a camera step ahead of it, it does not reorder or drop clips.
- **NFR2 — the single-source-of-truth for "who is live" is unchanged.** Holding and replaying is
  driven by the same lane-activate event that already drains held clips; no second notion of "live".

### Technical Constraints

- **TC1.** Only `look` is in scope for the hold. `point` / `cue` are **speech-synced** and only mean
  anything paired with a clip — they already ride the clip's schedule, so they replay when that held
  clip replays and need no separate hold. `zoom` is a live-only attention nudge and stays refused
  off-lane (KD2). If a later need appears, holding the others is a follow-up spec.
- **TC2.** The camera-verb handler already knows the live lane and already refuses off-lane; this
  spec changes that refusal for `look` into a hold + a replay hook on lane-activate. The lane-activate
  path that drains held clips is the insertion point.

## Key Decisions

- **KD1 — parallel the held-clip mechanism, don't invent a second one.** Hold at most one pending
  camera target per lane (the frame id + `--all` flag), keyed the same way held clips are, and drain
  it from the same lane-activate hook that drains clips, ordered ahead of the first clip.
- **KD2 — hold `look` only.** It is the verb JJ hit and the only camera move that is meaningful
  *without* a clip (pre-positioning). `point`/`cue` are clip-bound and replay with their clip;
  `zoom` stays live-only. This keeps the queue a single camera position, not a camera timeline.
- **KD3 — a bare-frame hold, not a full camera transform.** Hold the *intent* (`look <id>` or
  `look --all`), and recompute the actual camera on replay from the page's current viewport — so a
  window resized between the hold and the switch still frames correctly. Do not freeze pixel
  coordinates at hold time.
- **KD4 — ONE held position, resolved (folded back on implementation, 2026-09-11).** KD1/KD2 say the
  hold is *one camera position per lane, not a timeline*. FR3's prose and the original test-case row
  `look A · say · look B → focus A, play clip, focus B` described a THREE-position interleave, which
  is a timeline and contradicts KD1/KD2. The acceptance criteria never required it — **AC3 is one
  `look` + one `say` → look-then-clip**, and AC4 is the collapse. So the built model keeps a single
  held slot per lane: a new `look` overwrites the slot (a plain `say` does **not** pin an earlier
  look to itself), and on lane-activate that one held look fires once, ahead of the first held clip.
  The camera therefore lands on the LAST frame the off-lane agent asked for, which is what it would
  show if it were live. Holding a per-clip camera timeline (binding each look to the clip that
  follows it) is a deliberate follow-up if a real need appears — the same footing `point`/`cue` already
  have via their armed schedule. The test-case table below is corrected to match.
- **KD5 — the per-clip binding arrived (2026-10-27).** JJ, twice that afternoon: *"You didn't focus the
  frame, so I didn't understand what you were saying ... That issue has happened multiple times
  already."* `say --show <frame>` now stores the frame on the CLIP's header instead of this lane slot,
  and the page opens the canvas on it and looks before that clip's audio starts — on the live lane or
  on a switch-back replay. Each held clip carries its own frame. The lane slot above is kept for a bare
  `look` (`/canvas/look` without `clip`); an off-lane `point --look` is refused with code `off_lane`
  and a remedy naming `say --show`. Proof: `tests/test_say_carries_frame.py`.

## Contracts

- **CLI `look` from a non-live lane** returns (instead of `409`):
  ```json
  {"held": true, "id": "<frame or null>", "all": false, "lane": "magnus",
   "live_lane": "dexter", "reason": "off_lane",
   "next": "HELD — it focuses your frame when he switches to your lane, before your held clip."}
  ```
  A live-lane `look` returns its current success shape unchanged.
- **On lane-activate** (a switch to lane L that has a pending `look`): the server emits the same
  camera event `/look` already emits, to the page, **before** releasing L's held clips — so the page
  moves the camera, then plays.
- **No change** to: the `say` / held-clip contract, `status` fields, the SSE event set beyond the
  ordering of an existing `look` event ahead of held clips, or `point`/`cue`/`zoom`.

## Implementation Tasks

- [x] Hold a pending `look` (frame id / `--all`) per lane instead of returning `409`, and return the
  held result shape (FR1). — `canvas/server.py`: `_camera` routes an off-lane `/look` to
  `_hold_look`, which records `_look_held[lane] = {id, all, lane}` and returns
  `{held: true, id, all, lane, live_lane, reason: "off_lane", next: …}`; a typo'd frame id still
  404s exactly as the live `/look` does.
- [x] On lane-activate, apply the pending camera move before draining that lane's held clips (FR2/FR3),
  and clear it once applied. — `set_live` pops `_look_held[lane]` under the lock and `publish("look",…)`
  after the `switch` event; the voice server's `_set_lane` calls `set_live` **then**
  `_flush_lane_held`, so the look is emitted before any clip is released. Cleared on apply (popped).
- [x] Collapse consecutive holds with no clip between to the last (FR4). — a second `_hold_look`
  overwrites `_look_held[lane]`, so only the last position survives (the camera has one position, not
  a timeline — see KD4 below; the FR3 three-way test-case row is resolved there).
- [x] Leave the live-lane path and `point`/`cue`/`zoom` untouched (FR5/TC1). — the hold branch is
  gated on `path == "/look"`; every other camera verb from a background lane still `409`s, and an
  armed `cue` is still allowed. The live-lane `/look` is unchanged.
- [x] Extend a harness to drive: draw off-lane → `look` off-lane → switch lane → assert the camera
  moved before the clip released. — `tests/test_offlane_look_hold.py` drives the canvas ops + a real
  `server._set_lane` switch, records the canvas `look` and the voice audio header on ONE merged
  timeline, and asserts the order.

## Acceptance Criteria

- [x] **AC1** — a `look` from a non-live lane returns `held: true` (not `409`) and records the target.
  *(integration: drive the socket with two lanes, issue `look` off-lane, assert the response + server
  state.)* — `test_offlane_look_hold.py::test_an_off_lane_look_is_held_not_refused` (and the 404
  companion for a typo'd frame).
- [x] **AC2** — after switching to a lane that has a held `look`, the page receives the `look` camera
  event **before** the lane's first held clip is released. *(integration: assert event ordering on the
  SSE / delivery path via the harness.)* — `test_the_held_look_is_emitted_before_the_lanes_first_held_clip`
  (merged timeline: `[("look", bg), ("clip", "here is the board")]`) + `test_the_held_look_delivers_on_the_canvas_sse_stream`
  (the look reaches a real SSE subscriber).
- [x] **AC3** — a `look` then a `say`, both held off-lane, replay as look-then-clip in that order on
  switch-back. *(integration.)* — same test as AC2 (one `look`, one held `say`, order asserted).
- [x] **AC4** — two held `look`s with no clip between them apply only the last. *(integration.)* —
  `test_two_held_looks_with_no_clip_between_apply_only_the_last` (the store collapses to `b`, one look fires).
- [x] **AC5** — a live-lane `look` still applies immediately, and `point`/`cue`/`zoom` are unchanged.
  *(integration + existing camera tests stay green.)* — `test_a_live_lane_look_still_applies_immediately`
  + `test_point_zoom_and_a_plain_cue_stay_refused_off_lane`; `test_canvas.py` stays green.
- [ ] **AC6** — JJ switches to a lane an off-lane agent pre-positioned and lands **looking at that
  frame, with the clip starting after**. *(manual — the one perceptual check; automatable ordering is
  AC2, but "it reads right" is his.)* — **left for JJ (manual).**

## Testing Approach

### Validation Steps
1. Drive two lanes over the real socket (a `scripts/channel.py`-style harness): make lane A live,
   `set` a frame on lane B, `look` it from lane B → assert `held`.
2. Switch the live lane to B → assert the `look` camera event is emitted before B's held clip release.
3. Order + supersede cases (AC3/AC4) through the same harness.
4. Regression: live-lane `look`/`point`/`cue`/`zoom` unchanged; held-clip delivery unchanged.
5. Manual: JJ pre-positions off-lane on one lane, switches to it, confirms he lands on the frame then
   hears the clip.

### Test Cases
| Input | Expected |
|-------|----------|
| `look <id>` from a non-live lane | `held: true`, target recorded, no `409` |
| switch to that lane | camera focuses `<id>`, THEN held clip plays |
| `look A` then `say` then `look B`, held | on switch: focus B (last held position), then play clip — see KD4 |
| `look A` then `look B`, held, no clip between | on switch: focus B only |
| `look <id>` from the live lane | immediate, unchanged |

## Out of Scope

- Holding `point` / `cue` (clip-bound; replay with their clip) or `zoom` (live-only) — TC1/KD2.
- A camera *timeline* (multiple positions replayed as an animation) — one held position per lane.
- Any change to the say/held-clip contract itself (spec 013).
- Authoring frames to fit the viewport — that is spec 018.

## References
- `specs/013-live-ui-updates-without-audio-drop.md` — the held-delivery-on-lane-activate mechanism this parallels.
- `specs/006-adaptive-meeting-layout.md` — the live-lane / camera-refused-off-lane model.
- `specs/011-speech-synced-deixis.md` — `point`/`cue` are clip-bound (why they stay out of the hold).
- `specs/018-frames-mimic-the-canvas-ratio.md` — sibling: makes the frame a `look` focuses fully visible.
- The project notes.
