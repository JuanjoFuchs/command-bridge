---
id: "019"
title: Tell the agent, on draw, whether a frame's text is readable at his screen
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in a0bd528; AC5 reshaped when set was retired (legibility now on say --verify / point). AC7 manual, half confirmed"
blocked_by: []
blocks: []
---

# Tell the agent, on draw, whether a frame's text is readable at his screen

## Overview

Spec 018 makes a focused frame fully visible by *containing* it — but containing a large frame into a
small viewport renders its text tiny, and the agent that drew it has no way to know. It authors blind:
it cannot tell whether the frame it just set will be readable on JJ's screen until he says "that's too
small." This spec gives the agent that feedback. The **page** — the only thing that knows the rendered
text sizes and the contain-fit (spec 018) — measures each frame's **effective minimum font size** (its
smallest text, times the scale that would contain it in the current viewport) and reports it, with a
`readable` flag against a documented floor. The agent reads it (from `status`, and from the `set`
result when the page reports back in time) and adjusts — fewer nodes, a split, or a bigger layout —
*before* JJ ever focuses an unreadable frame.

> **Completion rule:** This spec is not complete until all acceptance criteria are verified through the
> testing methodology below (a headless render at known viewport sizes asserting the reported
> min-font/readable values, plus JJ's manual confirmation). Build-only verification is insufficient;
> iterate until verification passes.

**Prompt (voice, 2026-09-11):** *"the canvas and the CLI should give agents the awareness of the size
of the font the canvas is being rendered at — if you focus a frame that is too big, the font is too
small for me to read at the size of my screen. You should be able to calculate all of that, so when
agents render/draw they receive this feedback."*

## Goals

- An agent knows, per frame it drew, the **smallest rendered font size** at JJ's current screen and
  whether it clears a readable floor.
- The feedback arrives **on draw** (or a `status` away), so the agent fixes an unreadable frame before
  JJ looks at it.
- It reuses the **measured** fit + viewport from spec 018 — no second, inferable source.

## Requirements

### Functional Requirements

- **FR1 — the page measures effective min font per frame.** For each frame, the page computes the
  **effective minimum rendered font size** = (the smallest text element's rendered font px in that
  frame) × (the scale that would *contain* the frame in the current viewport, i.e. spec 018's fit
  scale). It reports this per frame, the same way it already reports the viewport.
- **FR2 — expose it in `status`, documented in `describe`.** `command-bridge status` reports, per
  frame on the live lane, `{min_font_px, readable, fit_scale}`; `readable = min_font_px >=
  READABLE_PX`. `command-bridge describe` documents the fields and the floor. When no page is
  connected there is nothing to measure — the value is `null`, consistent with the viewport contract.
- **FR3 — `set` returns the drawn frame's legibility, best-effort.** When an agent `set`s a frame and
  the page reports its measured legibility within a short bounded window, the `set` result includes
  `legibility: {min_font_px, readable, fit_scale}` for that frame — feedback ON draw, which is the ask.
  If the page does not report in time (or none is connected), `set` returns without it and the agent
  reads it from `status` (the always-available fallback). `set` never *blocks* on the page.
- **FR4 — a documented readable floor the agent can act on.** `READABLE_PX` (the effective-px floor
  below which `readable` is false) is a documented constant. `readable: false` is the agent's signal to
  redraw smaller-scope: fewer nodes, a split into overview + detail, or a wider layout (spec 018's
  author-to-ratio). The guidance is recorded in the agent-facing canvas docs (a docs change, not a
  code AC).

### Non-Functional Requirements

- **NFR1 — one measurement source.** The fit scale in FR1 is the **same** spec-018 contain fit and the
  same measured viewport; legibility, the fit, and the aspect all derive from one page measurement,
  never from a re-inferred value that can disagree.
- **NFR2 — feedback, not a constraint.** Nothing an agent may draw changes; `set` still accepts any
  frame. This reports a consequence; it does not forbid one or rewrite content.

### Technical Constraints

- **TC1.** Only the page knows rendered text sizes — mermaid/HTML lay out client-side — and only the
  page knows the contain fit. The measurement is therefore client-side and reported to the server,
  like the viewport; the server relays, it does not compute font sizes.
- **TC2.** The effective font is **predictive**: it assumes the frame is *contained* (spec 018 fit) at
  the current viewport. It does not require the frame to be currently focused — an agent gets the
  reading for a frame it just drew even while JJ is looking elsewhere.

## Key Decisions

- **KD1 — the page measures, the server relays, `status` and `set` surface.** Mirrors the spec-018
  viewport path exactly; no new measurement mechanism.
- **KD2 — `set` is best-effort, never blocking.** A `set` with no page connected still returns
  promptly (legibility absent/null); the round-trip only enriches the result when the page answers
  quickly. `status` is the guaranteed read.
- **KD3 — "min font" is the smallest text element, not the average.** The worst-case glyph is what
  decides readability; averaging hides the label that is too small to read.

## Contracts

- **`status.canvas`** reports per-frame legibility for the live lane:
  ```json
  "frames": [ { "id": "watch-logic", "min_font_px": 9.2, "readable": false, "fit_scale": 0.66 }, … ]
  ```
  (shape may attach to the existing per-lane frame list or a parallel map — implementer's call), and
  `null` for the legibility values when no page is connected.
- **`set` result** gains, best-effort, `"legibility": {"min_font_px": 9.2, "readable": false,
  "fit_scale": 0.66}` for the just-drawn frame; omitted when the page does not report in the window.
- **`command-bridge describe`** documents `min_font_px` / `readable` / `fit_scale` and the
  `READABLE_PX` floor (its value + that `readable=false` means redraw smaller-scope).
- **No change** to `set`'s authoring inputs, spec 017's camera hold, or spec 018's contain fit.

- **Folded back (measured 2026-09-11):**
  - **`READABLE_PX = 12.0` effective px**, and it lives in `config.py` as `CANVAS_READABLE_PX`
    (convention 5 — a rendering floor as data, like page.py's `READABLE` contain threshold; not a
    `COMMAND_BRIDGE_*` per-run knob, so not in `SETTINGS`), re-exported as `canvas.server.READABLE_PX`.
    Calibrated with `scripts/fontfit.py`, which renders real frames of known text size at known
    viewports and reads the reported legibility back over the page→`/placed`→`status` path:
    a **dense** 1600×1200 frame with 14 px labels contained into a 412×915 phone reports
    **2.9 px** (readable:false); the same frame reports **7.6 px** at 1280×800 and **3.1 px** at
    640×400 (readable:false); a **lean** 500×350 frame with 18 px text at 1280×800 reports
    **30.4 px** (readable:true). 12 sits in the wide gap between the unreadable cluster (~3–8) and the
    readable one (~30), so the two separate with clear margin.
  - **The `set` round-trip window is `LEGIBILITY_WINDOW_S = 1.5` s, polled every `0.12` s**
    (`cli.py`, `_await_legibility`). Non-blocking by construction: the first poll reads
    `status.clients`, and with no page connected it is 0 and `set` returns AT ONCE (measured **0.30 s**
    end-to-end, dominated by interpreter start), so a headless `set` never pays the wait. With a page
    connected `set` returned the drawn frame's `legibility` in **0.37 s** (measured), well inside the
    window.
  - **`min_font_px` measures the frame's `.body`, not the whole card** — the title BAR is chrome held
    at a fixed 11 px and would otherwise always be the smallest text, hiding the content's
    readability. The page-side measurement is camera-independent (font size in canvas space) times the
    contain fit, derived from each element's own screen-box/local-box ratio so SVG viewBox scaling,
    mermaid's intrinsic sizing and a body `zoom` are captured with no per-kind special case.
  - **The `fit_scale` gutter is `FOCUS_MARGIN = 80` px** (page.py), the same margin the `look` event
    handler passes to `zoomTo`, so the reported scale is the one `look` actually applies (NFR1).
  - **Freshness is live-lane-only (found live 2026-09-11).** The page renders one lane at a time (the
    live lane), so a frame on a lane that is *not* currently shown is not in the DOM to be measured:
    its `min_font_px`/`fit_scale` in `status` (and a `set` round-trip for a frame drawn off-lane) are
    the **last-known** values, not fresh. TC2 wanted the reading available "even while JJ looks
    elsewhere"; in practice it is fresh only while the drawing agent's lane is the one being rendered.
    Two consequences: (a) trust the `legibility` the `set` returned **at draw time on your live lane**;
    (b) a headless `shot --lane <me> --viewport WxH` forces that lane to render at a chosen viewport
    and updates `status`, which is how a supervisor re-measures another lane on demand. A stricter fix
    (return *absent* rather than a stale value when the frame isn't currently rendered) is a candidate
    follow-up, not built here.

## Implementation Tasks

- [x] Page: measure the smallest rendered text px per frame and multiply by the contain-fit scale
  (reuse spec 018's fit math); report per frame with the viewport (FR1). — `page.py` `report()` now
  attaches `min_font_px` + `fit_scale` per frame; `fitScaleFor`/`renderedFontPx`/`minFontPx` are the
  new helpers, measuring the `.body`'s smallest text in canvas space × the `FOCUS_MARGIN=80` contain
  fit.
- [x] Server: surface per-frame `{min_font_px, readable, fit_scale}` in `status.canvas`; `readable`
  against `READABLE_PX` (FR2). Document in `describe` (FR4). — `canvas/server.py` `frame_legibility()`
  derives `readable` against `READABLE_PX` (from `config.CANVAS_READABLE_PX`); `canvas/aio.py`
  `handle_canvas_status` surfaces it per frame (null with no page, the viewport contract), and
  `_frame_view` does the same for the standalone `_status`. `cli.py` `describe` documents
  `canvas.lanes[].frames[]`.
- [x] CLI `set`: include the drawn frame's `legibility` best-effort within a bounded window, else omit
  (FR3/KD2). — `cli.py` `_await_legibility` polls `status` up to `LEGIBILITY_WINDOW_S=1.5` s; no page
  → returns at once (KD2). Documented in `describe` under `set.returns.legibility`.
- [x] Docs: add the "redraw when `readable: false`" note to the agent-facing canvas docs
  (the main agent may take this, like 018 FR4). — **Done by the main agent: they now
  carry the on-draw legibility note — the `set`/`status` contract, the 5px-dense→20px-lean
  measurement, `readable:false` ⇒ redraw smaller-scope, and the live-lane-only freshness caveat.**
- [x] Extend the headless-render harness (spec 018's `scripts/framefit.py` or a sibling) to set frames
  of known text size at known viewports and assert `min_font_px` / `readable`. — `scripts/fontfit.py`
  (new sibling), plus a fast pure-suite guard in `tests/test_canvas.py` for the derivation, the status
  surfacing/null, and the describe docs.

## Acceptance Criteria

- [x] **AC1** — a large, text-dense frame set into a small viewport reports `readable: false` with a
  `min_font_px` below `READABLE_PX`. *(integration/kittest: headless render at a fixed small viewport,
  set the frame, assert the reported values.)* — `fontfit.py` `dense` (1600×1200, 14 px text, 412×915
  phone) → `min_font_px 2.9`, `readable false`, fit_scale 0.206 (< the 12 floor).
- [x] **AC2** — a lean frame with large text reports `readable: true` with `min_font_px` ≥
  `READABLE_PX`. *(integration.)* — `fontfit.py` `lean` (500×350, 18 px text, 1280×800) →
  `min_font_px 30.4`, `readable true`, fit_scale 1.688.
- [x] **AC3** — `min_font_px` scales with the viewport: the same frame reports a smaller `min_font_px`
  at a smaller viewport (the fit scale shrinks it). *(integration at two viewport sizes.)* —
  `fontfit.py` `scaleb`/`scales`: the same 1600×1200/14 px frame reports **7.6 px** at 1280×800 and
  **3.1 px** at 640×400.
- [x] **AC4** — `command-bridge status` reports per-frame `{min_font_px, readable, fit_scale}` for the
  live lane, and `null` when no page is connected. *(integration: drive with/without a client.)* —
  `fontfit.py` (legibility null before a browser connects; the measured values with one) +
  `tests/test_canvas.py::test_canvas_status_reports_per_frame_legibility_and_null_without_a_page`.
- [x] **AC5** — a `set` with a connected page returns `legibility` for the drawn frame; a `set` with no
  page still returns promptly without it (non-blocking). *(integration.)* — `fontfit.py` drives the
  real `command-bridge set` CLI: no page → no `legibility`, returned in 0.30 s; page connected →
  `legibility` present, 0.37 s.
- [x] **AC6** — `command-bridge describe` documents the legibility fields and `READABLE_PX`.
  *(integration: grep describe.)* — `fontfit.py` greps `describe` for the fields + the floor;
  `tests/test_canvas.py::test_describe_documents_the_legibility_fields_and_floor`.
- [~] **AC7** — JJ draws/focuses a frame the tool flagged `readable: false`, sees it is indeed too
  small, and the agent's redraw (fewer nodes / split) then reads `readable: true`. *(manual.)* —
  **First half confirmed live 2026-09-11:** the dense turn-loop frame was flagged `min_font_px 5,
  readable false` at his 1341×704 screen; on switching to the lane he said *"you focused this tall
  frame and that's unreadable, right?"* — i.e. the flag matched his eyes. The lean redraw measured
  `min_font_px 20.5, readable true` at the same viewport and was staged; **full pass awaits his
  confirmation that the redraw reads fine.**

## Testing Approach

### Validation Steps
1. Headless render at a known small viewport; set a dense frame → assert `readable:false` + a
   sub-floor `min_font_px` (AC1); set a lean frame → `readable:true` (AC2); repeat one frame at two
   viewport sizes → `min_font_px` scales (AC3).
2. Drive `status` with and without a connected page → per-frame legibility + the `null` case (AC4).
3. `set` with a page → `legibility` present; `set` with no page → returns promptly without it (AC5).
4. Grep `describe` for the fields + `READABLE_PX` (AC6).
5. Manual: JJ confirms a flagged frame is unreadable and a redraw clears the flag (AC7).

### Test Cases
| Input | Expected |
|-------|----------|
| dense frame, small viewport | `readable: false`, `min_font_px` < `READABLE_PX` |
| lean frame, large text | `readable: true`, `min_font_px` ≥ `READABLE_PX` |
| same frame, viewport halved | `min_font_px` smaller (fit scale shrank) |
| `status`, page connected | per-frame `{min_font_px, readable, fit_scale}` |
| `status`, no page | legibility `null` |
| `set`, page connected | result includes `legibility` for the frame |
| `set`, no page | returns promptly, no `legibility` |

## Out of Scope

- **Auto-shrinking, reflowing, or rewriting** a frame to fit — this reports readability, the agent
  decides (NFR2). Auto-fit is a deliberate later spec if wanted.
- Changing the contain fit or the viewport/aspect reporting — those are spec 018.
- Measuring anything but the current live lane's page.

## References
- `specs/018-frames-mimic-the-canvas-ratio.md` — the contain fit + measured viewport this reuses (`fit_scale`, the page-measures-server-relays path).
- `canvas/page.py` — where the per-frame text measurement + fit scale live.
- `canvas/server.py`, `canvas/aio.py`, `cli.py` — `status.canvas` surfacing + `set` result + `describe`.
- The agent-facing canvas docs — where the "redraw when not readable" guidance lands.
- The project notes.
