---
id: "020"
title: The drawing returns — draw, point, say, and hand the render back to verify
status: complete         # pending | in_progress | complete
blocked_by: []           # builds on 011 (deixis say --show), 017 (off-lane hand-raise/camera), 019 (legibility) — all shipped
blocks: []
---

# The drawing returns — draw, point, say, and hand the render back to verify

> **Implementer spec.** Refined from JJ's direct request (voice) against the codebase.
> Project node: Command Bridge (backlog item "Merge draw + cue + point + say + RETURN-THE-SCREENSHOT(S)
> into ONE command").

## Overview

Spec 011 already made **one command** that draws, points, and speaks: `say --show <frame>` with inline
`[point:<selector>]` marks sets the frame, arms the measured highlights, and speaks — and because it is a
`say`, off-lane it **raises a hand** and replays on switch-back. What is still missing is the **return
leg**: after the agent draws, it cannot *see what it drew*. To check that the frame rendered, is legible,
and that each highlight landed on the intended element, the agent must remember a **separate** `shot` and
read the PNG — a step it routinely skips, so mis-rendered frames and mis-targeted points reach JJ unseen.

This spec folds `shot` into that same command: a `say` that draws and/or points can, in the **same
invocation**, capture and **return the rendered screenshot(s) to the calling agent** — the drawn frame,
and one per highlight with that mark applied — so the agent verifies its own canvas output before it
matters. The motivation is reliability by design: make the verify step part of the draw, not a discipline
the agent has to remember. JJ: *"that command should return to the agent with the image ...
for them to validate and verify what they just drew ... a screenshot or a set of screenshots with the
pointing ... on a single command so that they don't have to remember to use it."*

> **Completion rule:** This spec is not complete until all acceptance criteria are verified through the
> testing methodology below (integration tests driving the real command path, plus a headless capture
> assertion). Build-only verification is insufficient. The agent must iterate until verification passes.

## Goals

- Make "draw it, point at it, say it, **and see what you drew**" a **single command**, so self-verifying
  a canvas frame is the default path, not a `shot` the agent must remember.
- Return the render **to the calling agent** in the command's own result — the frame as drawn, and, when
  the call carries highlights, one capture per highlight with that mark applied, so "did it render?" and
  "did the point land on the right element?" are both answerable from the return value.
- Keep the audio and the hand-raise unchanged: the say still speaks, still holds and raises a hand
  off-lane; the capture never blocks or delays the speech.
- Degrade **honestly** when there is no canvas to capture (no frame shown, canvas not shared): speak,
  skip the capture, and say why in the result.

## Requirements

### Functional Requirements

- **FR1** — A single `say` invocation that draws a frame (`--show`) and/or carries `[point:]` marks can,
  with one opt-in flag, **return the rendered screenshot(s)** of the resulting canvas in its own result —
  no separate `shot` command and no hand-carried file path.
- **FR2** — When the call carries one or more `[point:]` marks, the return includes **a set**: the base
  frame as drawn, plus **one capture per mark** with *that* highlight applied, so the agent can confirm
  each mark targets the intended element. When the call draws but carries no marks, the return is the
  single drawn-frame capture.
- **FR3** — Each returned capture is a rendering of **this lane's** canvas frame (the one just drawn or
  pointed into), captured the way `shot --lane` already renders a lane headlessly — so it is available
  even when the agent is **off-lane** and the live highlights have not fired for JJ yet (the capture
  applies the mark for the verification render; it does not require the clip to have played).
- **FR4** — The return carries, per capture: the selector it represents (or `frame` for the base draw),
  a reference the agent can read (a file path by default), and the frame's **legibility** reading
  (`min_font_px`, `readable`, `fit_scale`) from spec 019, so "too small to read" is caught in the same call.
- **FR5** — When capture is not possible (no canvas shared for the lane, nothing drawn and no target on
  the canvas, or the render fails), the command still **speaks** and still fires/args the deixis; the
  result states the capture was skipped **and why**. The audio and the hand-raise are never held hostage
  to the capture.
- **FR6** — The verify capture is **opt-in** — a plain deixis `say` (spec 011) that does not request it
  behaves exactly as today. Requesting it on a `say` that neither draws nor points is a no-op capture
  with a stated reason (nothing of this lane's to shoot beyond the ambient frame), not an error.

### Non-Functional Requirements

- **NFR1** — Additive: `say` without the new flag is byte-for-byte unchanged (the spec-011 path and the
  plain path both untouched). This adds a leg; it does not reshape `say`.
- **NFR2** — The capture runs **after** the draw/arm and **off the speech path**, so it never delays when
  audio starts or when a held clip is queued; a slow or failed capture degrades to FR5, never to silence.
- **NFR3** — Captures are **local** and ephemeral (a scratch location the agent reads, not a durable
  asset); no capture, path, or image leaves the machine (nothing of a voice session leaves it).

### Technical Constraints

- **TC1** — Builds on shipped contracts only: the deixis `say`/`--show`/inline-`[point:]` (spec 011),
  `shot --lane` headless lane rendering (spec 002), the off-lane camera/hand-raise (spec 017), and the
  `set` legibility reading (spec 019). It composes them; it does not re-implement synthesis, capture, or
  the canvas.
- **TC2** — Command surface stays consistent with spec 005: `describe` documents every new flag, default,
  unit and return field authoritatively, and the describe-contract test stays green.
- **TC3** — Dumb-tool discipline holds: the tool renders pixels and returns them; it holds no model and
  makes no judgment about whether the render is "good" — it hands the image back and the **agent** judges.

## Implementation Tasks

- [ ] Add the opt-in verify flag to `say` (name/spelling the implementer chooses to fit the existing
      flag style; documented in `describe`), gated so its absence leaves spec 011 / plain `say` untouched.
- [ ] After the draw/arm completes and off the speech path, render the resulting lane frame headlessly
      (reuse the `shot --lane` path), producing the base-frame capture with its legibility reading.
- [ ] For each `[point:]` mark in the call, produce a capture with that highlight applied to the same
      frame (the set of FR2), each labelled with its selector.
- [ ] Attach a `verify` object to the `say` result carrying the captures (path + selector + legibility)
      and, on any skip, the reason (FR4/FR5).
- [ ] Honest degradation: no canvas / nothing to shoot / render failure → speak + arm deixis as normal,
      `verify.captured=false` with reason; never block audio (FR5, NFR2).
- [ ] Document every new flag and return field in `describe`; keep the describe-contract test green.

## Acceptance Criteria

### Core
- [ ] **AC1** — One documented `say` invocation that draws a frame and requests verify returns, in its
      own result, a readable capture of the drawn frame — no separate `shot` call. *(integration)*
- [ ] **AC2** — A `say` carrying ≥2 `[point:]` marks and requesting verify returns a **set** of captures:
      the base frame plus one per mark, each labelled with its selector. *(integration)*
- [ ] **AC3** — Each returned capture carries a legibility reading (`min_font_px`, `readable`,
      `fit_scale`); a deliberately dense frame reports `readable=false` in the same call. *(integration)*
- [ ] **AC4** — Verify works while the agent is **off-lane**: the captures are produced from the lane's
      frame even though the live highlights have not fired for the viewer. *(integration)*
- [ ] **AC5** — Each per-mark capture actually shows *that* target highlighted and not the others
      (the pointed element carries `.pointed` in that capture; a different mark's capture does not).
      *(integration — headless, extends `tests/deixis_visual_check.py`)*

### Degradation & regression
- [ ] **AC6** — With no canvas shared / nothing drawn, the command still speaks and arms deixis; the
      result reports `verify` skipped with a reason; audio is unaffected. *(integration)*
- [ ] **AC7** — A `say` that does not request verify (including every spec-011 deixis call and every
      plain `say`) is byte-for-byte unchanged. *(integration/regression)*
- [ ] **AC8** — The capture runs off the speech path: a forced capture failure still speaks and still
      raises a hand off-lane. *(integration)*
- [ ] **AC9** — Every new flag and return field is in `command-bridge describe`; the describe-contract
      test stays green. *(unit)*

## Testing Approach

### Validation Steps
1. Drive the real `cmd_say` path (as `tests/test_deixis.py` does — HTTP boundary stubbed, not a
   re-implemented helper) with `--show` + verify against a fixture canvas that owns its frame; assert a
   base capture comes back with a legibility reading.
2. Add ≥2 marks; assert the returned set = base + one per mark, each selector-labelled.
3. Toggle canvas-shared off / draw nothing; assert speech + armed deixis unchanged and `verify` names
   the skip.
4. Headless: for a two-mark call, assert each per-mark capture has the intended target `.pointed` and the
   other not (extends `deixis_visual_check.py`).

### Test Cases
| Input | Expected |
|-------|----------|
| `say --show chart.mmd "revenue [point:#q3]Q3" --verify` | speaks "revenue Q3"; `verify.captures` = [frame, #q3], each with a path + legibility; #q3 capture shows #q3 pointed |
| Same, dense frame | `verify.captures[frame].readable == false` in the same result |
| `--verify` while off-lane | captures still returned (rendered from the lane frame); say held + hand raised |
| `--verify` with no canvas shared | speaks; `verify.captured == false`, reason stated; audio unaffected |
| `say "plain turn"` (no verify) | identical to pre-spec `say` |

## Usage Examples

```bash
# Draw a chart, point at a bar as you name it, and get the render back to check — one command.
command-bridge say --lane magnus \
  "Revenue climbed in [point:#bar-q3]Q3." --show chart.mmd --verify
# → result.verify.captures: [{selector:"frame", path:"…/frame.png", legibility:{…}},
#                            {selector:"#bar-q3", path:"…/bar-q3.png", legibility:{…}}]
# the agent reads those PNGs, confirms it rendered + the mark landed, then trusts the clip it just sent.
```

## Out of Scope

- A standalone `set --verify` / `point --verify` for silent (non-speech) draws — this spec puts the
  return leg on the deixis `say` (the "show + tell + verify" path the draw-then-raise-a-hand rule points
  at). A silent-draw verify can reuse the same capture leg in a later slice if wanted.
- Returning captures **inline as base64** rather than by path — path-by-default keeps the result small;
  an inline option is a later call if the reader can't reach the scratch path.
- Any change to synthesis, the deixis timing/measurement (spec 011), the canvas verbs, consent (spec
  007), or the turn model.
- The agent's *judgment* of the capture — the tool returns the image; deciding "redraw smaller" is the
  agent's, per the guide.

## Findings — implementer (2026-09-16)

**Built.** `say --verify` (`command_bridge/cli.py`): after the draw/arm and off the speech path,
`_attach_verify`/`_capture_verify` headlessly render this lane's canvas — reusing `shot.capture`
(spec 002) — and attach a `verify` object to the say result. Each `[point:]` mark (parsed with
`canvas.cue.parse`, the same parser `cue` itself uses — not a second regex) gets its OWN capture,
each a separate headless render rather than one page screenshotted N times, so a bad selector on one
mark cannot leave a stray highlight in another mark's picture. `shot.capture` gained a `point`
parameter (URL-encoded — a selector routinely starts with `#`, which is a URL fragment marker and
was silently dropped before encoding), and `canvas/page.py`'s shot-mode block gained the matching
`?point=<selector>` handler: it calls the page's own local `point()` function directly, the same
trick the page already used (but no caller ever wired up) for `?look=` — never through the live
`/point` verb, so it never trips that verb's live-lane-only 409 and never touches `_point[lane]` or
fans an SSE event anyone else could see. That local-apply trick is what makes FR3 (verify off-lane,
without the clip having played) possible at all.

`--show` now also places its frame when `--verify` alone is present with no marks (previously the
frame placement was gated strictly on `deixis`, so a markless `--show` was a silent no-op) — needed
for FR2's "draws but carries no marks" case. Gated on `verify_wanted` specifically, not widened
unconditionally, so every call this flag does not touch is unaffected (NFR1/AC7).

Legibility is read ONCE per call — via the existing `_await_legibility` (spec 019), keyed to the
`--show` frame's id — and copied onto every capture in the set, since font size does not change with
which mark is pointed; there is no per-mark re-measurement to fabricate. When the call carries marks
but no `--show` (pointing at a frame drawn by an earlier call), the frame id is unknown from this
call alone, and `legibility` is simply omitted rather than guessed. Captures land in a fresh
`tempfile.mkdtemp(prefix="cb-verify-")` directory (NFR3: local, ephemeral, never durable).

**Per-AC status:**
- **AC1/AC2** — `test_verify_returns_the_base_frame_plus_one_capture_per_mark` drives the real
  `cmd_say` with two marks and `--show`; asserts the returned set is exactly
  `["frame", "#q3", "#q4"]` in order, each with a `path`, and that the underlying `shot.capture`
  calls asked for exactly `["", "#q3", "#q4"]` — no separate `shot` call anywhere in the path.
  `test_verify_with_marks_but_no_show_still_captures_against_the_existing_frame` covers FR2's other
  half (marks alone, no `--show`, matching spec 011's own no-`--show` example).
- **AC3** — `test_a_dense_frame_reports_unreadable_in_the_same_verify_call`: a stubbed
  `readable: false` legibility reading rides the capture in the SAME call.
- **AC4** — `test_verify_still_captures_while_the_agent_is_off_lane`: a `held_off_lane` say still
  returns `verify.captured: true` with both captures, alongside the untouched `deixis.armed`.
- **AC5** — **PASS, verified live on the real `magnus` lane (JJ-authorized) after a
  fix.** See "Live verification and the bug it found" below for the full account: the first
  implementation captured the WHOLE canvas rather than the just-drawn frame, and its per-mark
  highlight silently never applied on a busy lane. Both are fixed; a second live run confirms the
  base capture is focused on the drawn frame and each per-mark capture shows only its own node lit.
  `tests/deixis_visual_check.py`'s extended AC5 section (a fixture-driven, stubbed-server headless
  check) still stands as the fast/CI-adjacent proof of the same mechanism; the live run above is the
  proof against the real, busy production lane the stubbed fixture cannot reproduce.
- **AC6** — `test_verify_skips_honestly_with_no_canvas_reachable` (no server →
  `verify.captured: false` + reason, audio unaffected), plus
  `test_verify_is_a_stated_no_op_when_the_call_neither_draws_nor_points` (FR6's distinct no-op
  reason, and asserts the render is never even attempted) and
  `test_verify_skips_when_the_clip_was_refused` (a refused clip never reaches a capture attempt).
- **AC7** — `test_plain_say_synthesizes_verbatim_and_never_touches_the_canvas` now also asserts
  `"verify" not in out`; the full pre-existing spec-011 suite (12 cases) stays green unmodified.
- **AC8** — `test_a_forced_capture_failure_still_speaks_and_still_raises_a_hand`: `shot.capture`
  forced to fail still leaves `held_off_lane`/`deixis.armed` untouched — the capture cannot take the
  audio or the arm down with it.
- **AC9** — `test_verify_flag_and_return_field_are_documented` plus the pre-existing dynamic
  contract test `test_cli_surface.py::test_describe_documents_every_flag_the_parser_accepts` (which
  would fail on any undocumented flag, `--verify` included) both green.

**A required companion fix, not scope creep:** `tests/test_say_refusal.py::
test_no_flag_anywhere_on_say_disables_the_check` asserts a CLOSED set of flags on `say`, by design —
any new flag must be given a written "deliberate look" arguing it cannot bypass the unread-refusal
check. `--verify` needed that look added (structural: `_attach_verify` checks
`UNREAD_REFUSAL_CODE` FIRST and short-circuits to a stated skip on exactly that code, so it can only
ever annotate a refusal that already happened, never run a capture against one) and the set updated
to include it; the test now passes.

**Also extended** `tests/test_deixis.py` with a per-mark partial-failure test
(`test_a_bad_mark_selector_sinks_only_that_one_capture`) — not a numbered AC, but the direct
consequence of TC3/FR5's "degrade honestly, per item" design: a bad selector on one mark reports
`{selector, error}` on that entry alone, and does not sink the base frame or the other mark.

**Live verification and the bug it found (JJ-authorized on the real `magnus` lane).**
A first pass shipped `?point=<selector>` firing once at a fixed fraction of `settle`, and never
passed `look=` to `shot.capture` at all. Live testing on `dev`/`magnus` (a real lane already
carrying four other frames) exposed two compounding failures the stubbed unit suite — a fresh,
single-frame fixture — could not catch:

1. **Every capture showed the whole canvas fitted, not the drawn frame.** `FR3` requires "a
   rendering of THIS lane's canvas frame"; without a `look`, the page's default view on a lane that
   already has content is a whole-canvas fit.
2. **`.pointed` never appeared on either mark's capture, and the two PNGs were pixel-identical.**
   The root cause was NOT the `?point=` wiring — it was (1) above, compounding: `findEl` resolves a
   bare selector against the FOCUSED frame first (`"the focused frame, before anything else on the
   canvas"` — the page's own documented rule) and only falls back to the whole stage when nothing is
   focused. With no `look`, `focused` stayed `null`, so `A`/`B` were searched for across the WHOLE
   busy canvas — on a two-node mermaid diagram whose bare ids don't collide with anything else on
   `magnus`, that search simply found nothing, so `point()` was a no-op both times. On a lane where a
   collision DOES exist, the same gap would light the WRONG frame's node instead — silent success at
   the wrong target, worse than the failure actually observed.

**The fix** (`command_bridge/shot.py`, `command_bridge/canvas/page.py`, `command_bridge/cli.py`):
- `shot.capture` gained a `look` parameter (URL-encoded, passed as `?look=`), and `_capture_verify`
  now passes `look=<the --show frame's id>` on EVERY capture in the set — base and every per-mark —
  not only fixing FR3's framing but also setting `focused` in the page, which is what correctly
  scopes each mark's resolution to the frame just drawn.
- Both `?look=` and `?point=` in `page.py`'s shot-mode block now POLL for their target (checking
  every 100ms) rather than firing once at a fixed fraction of `settle`, bounded generously (`settle
  * 2`, matching `shot.capture`'s own two-wait-window behavior with no `wait_selector`) — a mermaid
  diagram on a busy lane can still be laying itself out at the old fixed offset, and a fixed-time
  shot at a not-yet-rendered target found nothing and never retried. `VERIFY_SETTLE_MS` moved from
  1500ms to 2500ms to give the poll a realistic window on a busy canvas.

**Re-verified live after the fix**, same lane, same command shape JJ's own test used:
```
command-bridge say --session dev --lane magnus --verify \
  --show <2-node mermaid: A["Alpha step"]-->B["Beta step"]> \
  "Testing... [point:A]the alpha step, then [point:B]the beta step."
```
`verify.captures` returned `[frame, A, B]`, each with a path and
`legibility: {min_font_px: 33.9, readable: true, fit_scale: 2.116}`. Reading the three PNGs
directly confirmed: `frame.png` shows ONLY the just-drawn two-node diagram, focused (not the whole
5-frame canvas); `A.png` shows "Alpha step" with the orange `.pointed` outline and "Beta step"
plain; `B.png` shows the reverse. FR3 and AC5 both hold against the real, busy production canvas.
The test frame (and a second, unrelated leftover named `verify-test` found already on `magnus` from
an earlier live probe) were both removed afterward (`command-bridge remove <id> --lane magnus`);
`magnus` was confirmed back to its original three frames. `command-bridge reload --session dev` is
how `page.py` reaches a running server — it re-imports and reloads only the canvas iframe (`target:
"canvas"`), not the whole voice page, so this cost no audio interruption.

**Unrelated, pre-existing failures observed in the full suite** (confirmed via `git stash` — present
identically without this change): `tests/test_lane_corpus.py::
test_a_single_lane_session_routes_every_recorded_turn_exactly_as_today` and `::
test_the_wake_gate_itself_is_untouched_by_the_lane_layer` both fail against the current recorded
corpus (one real turn now resolves to a refusal). Not touched by this spec.

## References

- Project node: Command Bridge — backlog "Merge draw + cue + point + say + RETURN-THE-SCREENSHOT(S) into
  ONE command", and the guide rule draw-then-raise-a-hand this makes automatic.
- Spec `011-speech-synced-deixis` — the one command this extends (draw + point + say); the `deixis`
  result this adds a `verify` sibling to.
- Spec `002-screenshot-harness` — `shot --lane` headless lane rendering, the capture path this reuses.
- Spec `017-queue-off-lane-camera-moves` — off-lane hand-raise + held-focus (why verify must work off-lane).
- Spec `019-font-legibility-feedback-on-draw` — the legibility reading returned per capture.
- The written rules for specs, which this spec follows.
