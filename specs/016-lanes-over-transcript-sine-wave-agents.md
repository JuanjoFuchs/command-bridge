---
id: "016"
title: Lanes over the transcript, a bigger canvas, sine-wave agents
status: done
blocked_by: []
blocks: []
---

# Lanes over the transcript, a bigger canvas, sine-wave agents

## Overview

The meeting screen today puts the **agent orbs across the top** (a full-width strip in `#stage`),
the canvas in the centre, and the transcript down the right column. JJ wants three changes to that
one screen — and *only* that screen — worked out live on 2026-09-09 by sketching the layout on the
canvas and iterating the mockup with me:

> *"The main change to the command bridge is just moving the agents on top of the transcript and
> making the canvas bigger, right? And the agents with that style. Everything else is as it is,
> right?"*

The "style" is the third change, which came out of the same session:

> *"instead of right now the circle that we have, you know, that whenever I speak it grows and
> shrinks, maybe we can do that line be a sinusoidal line … so when the agent is speaking."* — and,
> after trying a separate waveform for himself: *"I don't like that we added an extra one for me …
> Maybe we should reuse the same agent's one, so it vibrates when I'm speaking or when the agent's
> speaking. And the one that vibrates is the one that I'm talking to or the one that is talking. So
> that's clear."*

So: **the agents move from the top strip into the right column, above the transcript; the canvas
grows to take the freed room; and each agent's grow/shrink orb becomes a per-lane sine wave that
animates for the live exchange** (his speech to that lane, or that lane speaking). The approved
mockup is on the canvas (`ui-redesign` frame, magnus lane) and was the last render JJ signed off:
*"Alright, I like this mockup."*

This is a **layout + presentation** change to the parent document. It is not a new capability: the
lane model, the SSE updates, the audio core, the canvas, and every voice control stay exactly as
they are.

> **Completion rule:** Not complete until every acceptance criterion below is verified through the
> testing methodology — the `?mock=meeting` full render for the layout, `scripts/layout.py`
> (extended to cover the `body.sharing` meeting layout, which it does not today) for geometry,
> `scripts/orbstate.py` for orb-state, and a `shot` of the live wide page. Build-only is
> insufficient; iterate until verification passes.

> **Testing method:** `?mock=meeting` renders the whole meeting screen from a fixture with no mic
> (`web/index.html` `MOCK_SCENARIOS`), screenshotted with `command-bridge shot --url …/?mock=meeting`
> — the deterministic loop for every layout change. `scripts/layout.py` asserts geometry at five
> viewports (must be **extended** to a `sharing` case — it is blind to the meeting layout today).
> `scripts/orbstate.py` guards the solo-orb state machine + golden. `scripts/lanestrip.py` sweeps the
> pure lane reducer. A real `shot` of the wide page with a drawn frame confirms the live result.

## Goals

- Give the **canvas the majority of the screen** — the working surface JJ actually looks at — by
  reclaiming the top orb strip's row.
- Make **which agent is in the live exchange obvious at a glance**, by moving the agents beside the
  transcript and giving the active lane a moving wave.
- Replace the orb's grow/shrink **circle** with a per-lane **sine wave** that reads as "audio", and
  that serves **both directions** of a lane's conversation from one element.
- Change **nothing else** — the voice controls, mic, mute, device pickers, transcript content, the
  canvas and its verbs, and the base (phone/voice) page all stay as they are.

## Requirements

### Functional Requirements

- **FR1 (lanes move to the right column, over the transcript).** In the meeting layout
  (`body.sharing`, wide screen), the per-agent lane row `#orbs` renders in the **right column, above
  the transcript `#log`**, as a stacked panel — not as the full-width top strip it is today. The
  right column becomes *lanes on top, transcript below*.
- **FR2 (a bigger canvas).** The canvas `#sharecanvas` takes the room freed by removing the top
  strip — it spans the main/left area for the full height of the content region, larger than today.
- **FR3 (agents in the sine-wave style).** Each agent renders as a **lane box**: its name, its state
  line (thinking · Ns / speaking / idle / hand up), and a **per-lane sine-wave activity line** in the
  lane's colour — replacing the coloured disc and its grow/shrink pulse.
- **FR4 (one wave per lane, shared both ways).** A lane's wave **animates ("vibrates") for the live
  exchange**: when JJ is speaking to that lane (the live lane) *or* when that agent is speaking. Idle
  lanes sit **flat**. There is **no separate waveform for JJ** — his voice drives the wave of
  whichever lane is live, because the moving lane is by definition the one he is talking to. The live
  lane's amplitude reuses the existing global mic level `--level`; a non-live agent that is speaking
  animates at a steady amplitude (see KD4).
- **FR5 (everything else unchanged).** The base phone/voice page, all voice controls (`#power`, mic,
  mute, device pickers, `#controls`), the transcript rows, the canvas iframe and its verbs, the mock
  mode, and the reload behaviour are untouched. This spec relocates and restyles the agent row and
  regrids the meeting layout; it adds no command and changes no server contract.

### Non-Functional Requirements

- **NFR1 (the single-painter rule holds).** Only `applyLaneOrbs` may paint `#orbs`; only `applyOrb`
  paints `#orb`; only `addRow` builds a transcript row. The wave is a pure function of the lane model
  + `--level`, painted through the existing painter — no handler writes a class or a wave outside it.
  *Why:* the orb once read "Thinking" with no clock because four handlers painted it independently
  (AGENTS.md), and this redesign must not reintroduce that.
- **NFR2 (no second render path).** The layout is expressed once, in `web/index.html`'s CSS + the
  existing reducers, and verified through `?mock=meeting` feeding the **real** `onMessage` — not a
  second fixture page that can drift (spec 003).
- **NFR3 (audio never blips).** Because this is a parent-document change it reloads with `target:
  page` (held while the channel is live); the change must not touch the AudioContext or the socket,
  so a reload is the only interruption and it waits for the next off (spec 013).

### Technical Constraints

- **TC1.** The meeting layout is class-gated on `body.sharing` **and** `@media (min-width:760px)`
  (`web/index.html` ~165–190); the base column layout below that width is out of scope and must keep
  passing `scripts/layout.py` unchanged.
- **TC2.** `--level` is **one global mic level** (one microphone), written once per frame
  (`web/index.html` ~2449). Per-lane *independent* live amplitude for several simultaneous human
  inputs does not exist and is not in scope — the live lane uses `--level`, other speaking lanes use
  a synthetic animation (KD4).
- **TC3.** `#orbs` is shown only with **≥2 agent lanes** (`laneOrbsView` `shown`); a solo session
  keeps the single `#orb`. The redesign changes where the row sits and how a lane paints, not that
  gate.

## Key Decisions

- **KD1 — the right column splits into lanes-over-transcript.** The current right column is the
  transcript alone; it becomes a vertical stack: the agent lanes on top, the transcript filling the
  rest below. Implemented by regridding the meeting CSS so `#orbs` lands in the right column above
  `#log` (a nested grid or an added row), and freeing `#stage`'s top row for the canvas.
- **KD2 — reuse `laneOrbsView`/`applyLaneOrbs`, restyle the row.** The per-agent data, state
  derivation, hue, waiting badge, and elapsed clock already exist in `laneOrbsView` (pure) /
  `applyLaneOrbs` (`web/index.html` ~2008 / ~2128). Keep that reducer/painter; change the **DOM/CSS
  of a lane box** (disc → wave) and its **container placement**, not the model.
- **KD3 — the wave is an inline SVG sine path, amplitude-driven by CSS.** Each lane box holds a small
  SVG sine `path`; a flat baseline at rest, and a CSS transform (scaleY) or amplitude variable driven
  by `--level` on the live lane makes it "vibrate". No canvas/JS-per-frame redraw per lane — the wave
  is a static path whose amplitude is a CSS variable, the cheapest thing that reads as audio.
- **KD4 — the live lane uses `--level`; a speaking non-live agent uses a steady pulse.** The moving
  lane is the live exchange, and its amplitude is the real mic level (`--level`) whether JJ or the
  agent is talking. An agent speaking on a lane that is **not** live (a background agent) animates its
  wave at a fixed amplitude from its `agentState==speaking`, since there is no per-lane level signal.
- **KD5 — no separate "you" element.** Rejected in review. His voice is global input to the live
  lane, so it is represented by the live lane's wave, not a persistent bar.
- **KD6 — extend `layout.py` to cover the meeting layout.** `scripts/layout.py` today sets no
  `body.sharing` case, so the new right-column arrangement would ship with zero geometry coverage.
  Add a `sharing` viewport/case that asserts: lanes render in the right column (not a top strip), the
  canvas occupies the main area, the transcript is below the lanes and its last row is on screen, and
  nothing overflows.

## Contracts

The redesign changes presentation only; these are the surfaces it touches.

- **Meeting grid (CSS, `web/index.html` ~165–190).** The `body.sharing` + wide grid is re-expressed
  so: `#head` spans the top; the **canvas** takes the main/left area for the full content height; the
  **right column** stacks `#orbs` (lanes) above `#log` (transcript). `#stage`'s current full-width
  row2 no longer holds the orb strip in meeting mode.
- **Lane box (`applyLaneOrbs`, `web/index.html` ~2128–2192; CSS ~279–368).** A lane button keeps its
  `data-lane`, `--lane-c` hue, `.nm` name, `.stat`/`.lanetimer` state line, and `.hand` waiting
  badge, and **replaces the `.disc` + scale pulse with a sine-wave element** whose amplitude is
  driven by a CSS variable (`--level` on the live lane, a fixed value when a non-live lane is
  `speaking`, flat otherwise).
- **`?mock=meeting` (`web/index.html` ~3877).** The `meeting` scenario is kept/updated so a
  screenshot of `?mock=meeting` shows the new layout — lanes in the right column, a big canvas, a
  visible wave on the live lane.
- **No change** to: the SSE event set, `agent_state` frames, the turn schema, any CLI command,
  `page.py` (the canvas iframe), or the reload contract.

## Implementation Tasks

Ordered so the first testable slice is the new layout under `?mock=meeting`, then the wave, then the
harness coverage.

- [x] **T1 — regrid the meeting layout.** Move `#orbs` into the right column above `#log` and give
  the canvas the enlarged main area, in the `body.sharing` + wide CSS. Verify with a `?mock=meeting`
  shot. *(Done: the canvas spans rows 2–4 of the left column for the full content height; `#stage`
  (the lane stack) sits row 2 / col 2, `#log` row 3 / col 2. No DOM reparenting — `#controls` already
  lives in the header at runtime, so `#stage` was free to move to the right column.)*
- [x] **T2 — the lane box becomes a wave.** Restyle a `.laneorb` (via `applyLaneOrbs`'s DOM + CSS):
  name + state line + an inline-SVG sine wave in the lane hue, replacing the disc. Flat at rest.
  *(Done, meeting-layout-only: the disc is kept in the DOM but `display:none`d in `body.sharing`; the
  new `.wave` (`display:none` on the phone/voice page) shows there instead. The lane card is a grid —
  name left, state right, wave beneath.)*
- [x] **T3 — the wave vibrates for the live exchange.** Drive the live lane's wave amplitude from
  `--level`; animate a non-live `speaking` lane at a fixed amplitude; idle lanes flat (FR4/KD4).
  *(Done and DOM-verified: live lane `scaleY(clamp(0, --level*1.5, 1))` — 0.5→0.75, 0.2→0.3, 0→flat;
  any `.speaking` lane runs `cb-wave-amp` + `cb-wave-scroll`; idle lanes `scaleY(0)`.)*
- [x] **T4 — extend `scripts/layout.py`** to a `sharing` meeting case (KD6) and update the
  `?mock=meeting` scenario if needed; keep `orbstate.py`/`lanestrip.py` green (re-bless the golden
  only if `orbView` output legitimately changed — it should not). *(Done: layout.py grew a `meet`
  case at the wide viewports (canvas is the majority-width, full-content-height left region; lanes in
  the right column above the transcript; last row on screen; no overflow) and had a pre-existing crash
  fixed (it referenced the retired `#verbose`). `?mock=meeting` now sets `body.sharing` itself.
  Golden UNCHANGED — this is presentation. lanestrip.py had two stale assertions repaired.)*
- [x] **T5 — retire the top-strip remnants** only as needed: the legacy `#lanes` chip strip stays
  hidden as today; ensure no dead top-strip geometry remains in meeting mode. *(Done: `#stage` no
  longer spans both columns as a top strip — it is the right-column lane panel; layout.py asserts no
  overflow and the correct column/row placement.)*

## Acceptance Criteria

- [ ] **AC1** — in `body.sharing` at ≥760px, the agent lanes render in the **right column above the
  transcript**, and NOT as a full-width top strip. *(integration: `?mock=meeting` shot; layout.py
  `sharing` case.)*
- [ ] **AC2** — the canvas occupies the enlarged main/left area for the full content height, larger
  than the pre-redesign centre panel. *(integration: `?mock=meeting` shot + layout.py measures the
  canvas box.)*
- [ ] **AC3** — each lane box shows its name, its state line, and a **sine-wave** activity line in
  the lane colour — no coloured disc. *(integration: `?mock=meeting` shot.)*
- [ ] **AC4** — the **live** lane's wave amplitude tracks `--level` (moves while audio flows); an
  idle lane's wave is flat; a non-live `speaking` lane animates. *(integration via `scripts/channel.py`
  driving the real socket / `--level`; plus `manual` by ear/eye on the live page.)*
- [ ] **AC5** — the base phone/voice page and all voice controls are unchanged: `scripts/layout.py`'s
  existing (non-sharing) assertions still pass, and `scripts/orbstate.py` is green. *(integration.)*
- [ ] **AC6** — the transcript still fills the rest of the right column and its newest row is on
  screen; rows still render via `addRow` unchanged. *(integration: layout.py `sharing` case.)*

## Testing Approach

### Validation Steps
1. `?mock=meeting` render + `command-bridge shot --url …/?mock=meeting` (and `--color-scheme dark`):
   assert lanes-right, big-canvas, wave-on-live visually and via the DOM the mock builds (T1–T3).
2. Extend `scripts/layout.py` with a `body.sharing` case and run all five viewports: right-column
   lanes, canvas box, transcript last-row-on-screen, no overflow (AC1/AC2/AC6/KD6).
3. `scripts/orbstate.py` and `scripts/lanestrip.py` stay green; re-bless a golden ONLY if a reducer's
   output legitimately changed (it should not — this is presentation) (AC5).
4. `scripts/channel.py` for the `--level`-driven wave through a real socket; a `manual` look on the
   live wide page with a drawn frame to confirm `body.sharing` and the vibration by eye (AC4).

### Test Cases
| Input | Expected |
|-------|----------|
| `?mock=meeting`, wide | lanes in the right column above the transcript; big canvas; live lane's wave visible |
| Base viewport (no `sharing`) | unchanged; `layout.py` non-sharing assertions pass |
| `--level` rising on the live lane | that lane's wave grows in amplitude; others flat |
| A non-live lane goes `speaking` | its wave animates at a fixed amplitude |
| Solo session (1 agent) | the single `#orb` still shows; `#orbs` hidden (TC3) |

## Out of Scope

- **The canvas drawing feature** — that is spec 015 (done); this spec only enlarges the canvas
  region, it does not touch the canvas page or its verbs.
- **Per-lane independent live audio amplitude** for several simultaneous human inputs — there is one
  microphone and one `--level` (TC2); multi-source levels are a later spec if ever.
- **The base phone/voice layout** and any voice control — unchanged (FR5).
- **The legacy `meeting.py` / `/meeting` page** (spec 006's older separate page) — the live meeting is
  `body.sharing` in `index.html`; `meeting.py` is not touched.
- **A dark/light redesign of colours or new lane hues** — the existing palette and theming carry over.

## Refinements after completion (2026-09-10)

Iterated live with JJ the day after 016 shipped. Recorded here so a future reader is not misled by the
parts of the spec these SUPERSEDE (KD3/KD4, FR5, AC6), which describe the first cut.

- **The lane wave became a real oscilloscope, not a CSS-scaled static path (supersedes KD3/KD4).** KD3
  specced "a static path whose amplitude is a CSS variable" driven by `--level`; in use that read as a
  featureless bar. It is now a per-frame mirrored spiky waveform drawn in JS through one `drawBars`
  with a centre-weighted Hann envelope: his voice from an AnalyserNode on the mic (`micBars`), a
  speaking agent from a synthetic shape (`synthBars`). The processing states share one sweep and differ
  only by DIRECTION (thinking ping-pong, transcribing L→R, synthesizing R→L). The single-painter rule
  (NFR1) still holds — one painter off the lane model, just richer.
- **His-voice wave is speech-gated and AUTO-NORMALIZED (new).** A client VAD gate (`heVoicing`) keeps
  it flat on ambient noise; a rolling-peak normalizer + a gamma lift (`MIC_FILL_GAMMA=0.4`) make it
  fill the row at his real (quiet) mic level, matched to the agent's — a fixed gain could not win a mic
  this quiet ("*my microphone is so low it barely moves the waveform*" → "*I like the waveform what it
  is*"). `web/index.html` `micBars` / `drawWaves`; floors `MIC_NORM_FLOOR`/`WAVE_NOISE_FLOOR` sit low
  because his real byte-domain signal is far below the fake-mic harness range that first hid this.
- **The selected/live lane is unmistakable (new).** JJ: "*make it more obvious what agent I am on.*"
  The live card carries the lane hue three ways — a filled tint, a near-full-hue 2px ring, an outer
  glow — with the others recessed.
- **A thinner top bar, more canvas (supersedes FR5's "`#power` unchanged").** The header wasted
  vertical space and the UI had too much border padding ("*the top bar … taking too much space*", "*too
  much padding all around … in the border*"). `#head` is now a `1fr|auto|1fr` grid so the wordmark is
  screen-centred, `#power` shrank 44→36px, and the body gutter + header gap were trimmed — the canvas
  grows to ~91% of the desktop height. `scripts/layout.py` ALL PASS at every viewport incl. meeting.
  JJ: "*this looks much better.*"
- **The `raise` command was removed (one-command design).** Only the explicit `raise` verb is gone
  ("*the raise command doesn't make sense, only say*"); the held-say hand plumbing stays. The Command
  Bridge guide's canvas-verb list was corrected to match.

Two changes from the same session are NOT 016 and live only in their commits + code comments
(candidates for their own specs if they grow):

- **Transcript persistence** — the transcript is saved to `localStorage` (his turns AND agent replies,
  both via `addRow`, capped at 200, id-idempotent) and replayed on load, so a reload / power-toggle no
  longer wipes it ("*whenever I hard refresh or toggle the power button, the full transcript is
  lost*"). This supersedes **AC6**'s "rows still render via addRow unchanged": `addRow` now also
  records the row and dedupes by id. Client-only — no server round-trip, survives an offline reopen.
- **Cache-busting reload** — a pushed `reload` used a plain `location.reload()`, which honoured the
  HTTP cache and showed a stale page until a manual hard-refresh. `hardReload()` now navigates to a
  fresh `?_v=` URL (token preserved), so a pushed UI change lands with no hard-refresh. This touches
  spec 013's reload contract (still held while the channel is live).

## References

- `specs/006-adaptive-meeting-layout.md` — the current meeting reflow this spec re-grids.
- `specs/003-one-server-one-page.md` — one page, one render path (NFR2), the `?mock=` machinery.
- `specs/013-live-ui-updates-without-audio-drop.md` — the `page`-target reload held while live (NFR3).
- `specs/015-a-canvas-he-can-draw-on.md` — the canvas whose enlargement this frames; JJ sketched 016
  *using* 015.
- The project notes: the redesign vision and the wireframe renders.
- The approved mockup: the `ui-redesign` frame on the magnus canvas (v5), and JJ's verbatim sign-off.
