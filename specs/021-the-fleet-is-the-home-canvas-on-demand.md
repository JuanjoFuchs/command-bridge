---
id: "021"
title: The fleet is the home — agent cards cluster, canvas on demand
status: complete
blocked_by: []          # builds on 016 (meeting layout), 015 (draw canvas), 017 (off-lane focus/hand) — all shipped
blocks: []
---

# The fleet is the home — agent cards cluster, canvas on demand

## Overview

Command Bridge today is **canvas-first**: spec 016 put the agent orbs in the right column above the
transcript and gave the **canvas the whole centre**. That optimises for the moment an agent is
*showing* JJ something — but most of the time no agent is drawing, so the centre sits empty or holds
a stale frame, and the only way to know what six agents are doing is for each of them to *tell* him,
by voice or by keeping a canvas board current. With a fleet of agents that does not scale: his
attention is the scarce resource, and narration competes for it.

Alongside this we built an **objective fleet view** — a standalone vault tool (`scripts/fleet.py` +
its `serve` dashboard) that reads what every agent is actually doing from **git and the harness
session logs** (files read/edited/written, per-lane, git-aware, no self-reporting) and draws it as a
force-directed graph: agent cards clustered in the centre, each repo an activity satellite orbiting
the agent that touches it most, read/write/edit shown as animated chevron flow, recency and git
status as colour. Watching it live, JJ named the gap it fills:

> *"this agent fleet thing should be the default view for Command Bridge, maybe with the transcript
> on the right."* … *"I have noticed that not all the agents need to explain stuff all the time."* …
> *"this agent fleet view is what Command Bridge was missing."*

This spec **inverts the meeting screen**: the objective fleet view becomes the **default/home**, and
the canvas becomes a **focused detail you pull up on demand**, not the always-on centrepiece. The
existing agent cards are not thrown away — they *become* the fleet:

> *"the agent cards from Command Bridge with the waveform and the animations and the statuses and the
> countdown, like everything, those are the agent cards that now, instead of being on a grid on the
> right, cluster on the center."*  ·  *"the transcript now gains full height on the right, but less
> width."*  ·  *"I switch between the agents that are now in the middle clicking on their agent
> cards."*

The canvas rule is the sharpest decision, and JJ corrected it explicitly so it is captured exactly:

> *"no agent should [auto-]focus [the canvas]. The Canvas only opens and focuses whenever I click on
> that agent's lane, and only if the agent has something to show me, and has something to point at."*
> — and *"I open it to see it with a button within the agent card."*

So: **the canvas never surfaces on its own.** It opens and focuses **only** when JJ clicks an agent
(its card / a button on the card), and **only if that agent has something to show** — a non-empty
canvas with something to point at. This is a deliberate walk-back of spec 017's auto-focus-on-hand
for the *canvas surface* (the hand-raise still signals; it no longer commandeers the screen).

This is a **layout + interaction** change to the one meeting screen, plus folding the fleet data
engine into Command Bridge. The lane model, the SSE updates, the audio core, and every voice control
stay exactly as they are.

> **Completion rule:** Not complete until every acceptance criterion is verified through the testing
> methodology below — `?mock=fleet` full render for the layout, `scripts/layout.py` (extended to the
> fleet layout) for geometry, `scripts/orbstate.py` for card/sine-wave state, and a `shot` of the
> live wide page. Build-only is insufficient; iterate until verification passes.

> **Testing method:** `?mock=fleet` renders the whole home screen from a fixture with no mic
> (`web/index.html` `MOCK_SCENARIOS`), screenshotted via `command-bridge shot --url …/?mock=fleet` —
> the deterministic loop for every layout change. `scripts/layout.py` asserts geometry at five
> viewports (extended with a `fleet` case). `scripts/orbstate.py` guards the card sine-wave/status
> state. A real `shot` of the wide page with a live lane confirms the result.

## Goals

- Make **ambient, objective awareness of the whole fleet** the default — one glance answers "what is
  everyone doing" without any agent narrating, because it is read from logs/git, not self-reported.
- Reclaim the centre from an always-on canvas: the canvas becomes a **focused detail on demand**.
- Keep the **agent cards** (spec 016's sine-wave/status/countdown) as first-class — they *are* the
  fleet's centre cluster and double as the lane switcher.
- Change **only presentation and interaction**; do not touch the lane model, audio, SSE, or the
  voice contract.

## Requirements

### Functional Requirements

- **FR1 — Fleet is the default view.** On the wide/meeting screen, the home layout is the fleet
  graph: agent cards clustered in the **centre**, objective activity **satellites** around them, and
  the transcript on the right. The canvas is **not** in the centre by default.
- **FR2 — Agent cards are the centre cluster.** The existing agent cards (sine-wave that animates for
  the live exchange, status, turn countdown — spec 016) are positioned by the fleet layout in the
  centre. They keep every current behaviour; they gain a position in the graph and the interactions
  below.
- **FR3 — Objective activity satellites.** Each repo an agent touches is a cluster of file nodes
  orbiting the **agent that touches it most**; file read/edit/write is shown as **animated chevron
  flow** on the connecting edges (into the file for write/edit, out for read), git status as the dot
  fill (committed / uncommitted / not-in-repo), and recency as label fade + a recency gradient inside
  each cluster. All of it is **objective** — derived from git + the session logs, never self-reported
  (the `fleet.py` engine, folded in). Nothing may enter the central agent zone.
- **FR4 — Transcript full-height, narrower.** The transcript takes **full height** on the right in a
  **reduced width** column (freed by removing the always-on canvas).
- **FR5 — Click a card to switch lanes.** Clicking an agent card in the centre makes it the live lane
  (replacing the tab/orb switcher). The live card's sine wave animates per the existing rule.
- **FR6 — Canvas strictly on demand, user-initiated.** The canvas opens and focuses **only** when JJ
  clicks an agent (its card, or a dedicated button on the card), and **only if that agent has
  something to show** (a non-empty canvas with a pointable frame). Today the surface **auto-shows**
  whenever any lane has a frame (`body.sharing`) and the camera **auto-focuses** on a new frame, on a
  lane switch, and on a held off-lane `look` — **all of that is removed or gated to the click** (the
  concrete paths are named in Contracts). A card **indicates** when its agent has something to show,
  so a click is known to reveal a canvas; clicking an agent with nothing to show just switches to it.
  Closing the canvas returns to the fleet home.
- **FR7 — The hand still signals, it no longer commandeers.** An off-lane agent that draws still
  raises its hand (spec 017's signal), surfaced on its card in the fleet — but a drawn frame no longer
  forces the canvas onto the screen (today any frame flips `body.sharing` and shows the iframe). JJ
  chooses when to open it (FR6). (Note: the hand-raise itself does not move the camera today; this
  spec keeps that.)

### Non-Functional Requirements

- **NFR1 — Presentation only.** The lane model, `/events` SSE, the audio core, consent, the turn
  model, and every voice verb are unchanged. This reshapes one screen and adds the click/open
  interactions; it adds no capability to the voice loop.
- **NFR2 — Local-only, objective.** The fleet data stays on the machine and is derived from git + the
  local session logs; no self-reported state and nothing leaves the box. The standalone `fleet.py serve` dashboard remains the proving ground until this lands.
- **NFR3 — No second render path.** Fold the fleet view into the existing one-page UI + `?mock=`
  machinery (spec 003), rather than embedding the separate dashboard as an iframe that can drift.
- **NFR4 — Settle then freeze.** The force layout must settle and **stop** (no perpetual wobble); it
  re-heats gently only when the node set changes (a new file/agent/repo) or activity moves a recent
  file — proven behaviour from the standalone tool.

### Technical Constraints

- **TC1 — Reuse shipped contracts.** Builds on the meeting layout (016), the draw-canvas (015), and
  off-lane focus/hand (017). It composes and *re-scopes* them; it does not re-implement the canvas,
  the cards, or the lane model.
- **TC2 — The fleet data engine.** The objective per-lane activity comes from the `fleet.py` model
  (git-root/dirty detection + incremental session-log tailing + the lane↔session registry). Folding
  it in must preserve its efficiency (incremental tailing, ~1s refresh) — a full re-read per poll is
  not acceptable (measured 42s → 0.1s in the standalone tool).
- **TC3 — Command surface (spec 005).** Any new flag/return is documented in `describe`; the
  describe-contract test stays green.

## Key Decisions

- **KD1 — Fleet-first inversion.** The objective fleet view is the home; the canvas is on-demand
  detail. Rationale: with a fleet, passive objective awareness beats per-agent narration for the
  scarce resource (attention). *"not all the agents need to explain stuff all the time."*
- **KD2 — The agent cards ARE the fleet nodes AND the lane switcher.** One artifact, three jobs:
  show live voice state (016), position in the objective graph, and switch lanes on click.
- **KD3 — Canvas is strictly user-initiated and content-gated (the correction).** Never auto-focus;
  open only on a click to an agent that has something to point at. Refines 017 for the canvas
  surface. Rationale: JJ decides what takes his screen, not the agents.
- **KD4 — Transcript full-height, narrower.** The conversation stays primary and always visible; the
  reclaimed width goes to it, not back to the canvas.
- **KD5 — Objective, not self-reported.** Activity is read from git + logs so the home view is
  trustworthy without any agent choosing to report — the property that made the standalone tool land.

## Contracts

Interfaces the feature adds/changes. The exact integration points below are grounded in the codebase
(see *Findings — implementer*); the finer *how* the implementer still derives from `command_bridge/`.

- **Fleet data → the page's WebSocket state (not the SSE).** The parent page (`web/index.html`) takes
  its live state from the **voice WebSocket `/ws`**: a `ready` frame on connect plus `_broadcast_json`
  messages (`lane`, `agent_state`, `lane_waiting`, …). The **canvas SSE `/events` is not the page's
  data channel** — it feeds the canvas iframe. So the objective per-lane activity is a **new
  `lane_activity` map added to the `ready` frame and a new broadcast type**, consumed in the page's
  `onMessage` dispatch and rendered through the existing single-writer card path (`laneOrbsView`
  reducer → `applyLaneOrbs` painter).
- **The activity is DERIVED, server-side.** `store.py`'s JSONL turn log has **no files-touched / git
  field today**. A server module derives per-lane activity — files (path, read/edit/write counts,
  last-touch, git repo + dirty), per-agent counts, last-commit — from git + the harness session logs
  (the `fleet.py` engine folded in), keyed by lane via the lane↔session registry. Assembled beside the
  existing per-lane maps on `TunnelState` and emitted on the `ready`/broadcast seam; incremental (~1s),
  never a full re-read per poll (measured 42s → 0.1s).
- **Home layout (`?mock=fleet`).** The default wide layout under `body.sharing`: centre fleet graph
  (agent cards `#orbs` + activity satellites), right **full-height, narrower** transcript (`#log`).
  This re-allocates the spec-016 grid (today: big canvas left, lanes+transcript stacked right). A new
  `fleet` key in `MOCK_SCENARIOS` renders it with no mic via the real `onMessage` path.
- **Click-to-switch (already exists — reuse).** Clicking a lane card already switches: `tapLaneOrb`
  (delegated on `#orbs`) → `POST /lane {action:"switch", name}` → `_set_lane` → `set_live` + the
  `lane` broadcast. No new switch path; the change is the cards' new **positions** (the graph) and the
  canvas-open gating.
- **Canvas-open trigger (new — none exists today).** Today the iframe is shown purely by
  `body.sharing` (any lane has a frame) with **no manual open control**. This adds a **client control
  (card / card button) that opens + focuses the canvas, gated on the agent having a pointable frame**,
  and **decouples the surface from `body.sharing`** (hidden by default; shown on the open action).
- **Auto-focus paths to remove/gate (named).** In the canvas iframe (`canvas/page.py`) the redesign
  removes or gates to the click: (1) **first-frame auto-fit** (the `frame` SSE handler's
  `if lane===live && cards.size===1 → fit(false)`), (2) **auto-camera on lane switch** (`switch`
  handler → `useLane` restoring a parked camera), and (3) the **held off-lane `look`** replayed by
  `set_live` (`canvas/server.py`, `_look_held` / `_hold_look`, spec 017). The **`raise` handler stays
  as-is** (it already does not move the camera).
- **Card "has-something-to-show" indicator.** The card exposes whether its agent's canvas is
  non-empty / has a pointable frame (from the canvas frame map + legibility, surfaced via
  `/canvas/status`), so the UI can mark an openable canvas; the spec-017 hand also surfaces here.

## Implementation Tasks

- [ ] **Derive per-lane activity server-side** (a new module or extension of `store.py`): git repo/dirty
      per touched file + read/edit/write counts + last-touch, from git + the session logs, keyed by lane
      via the registry; incremental (~1s). Reuse the `fleet.py` logic.
- [ ] **Emit it on the page's WS state**: add `lane_activity` to the `ready` frame (`handle_ws`) and a
      new `_broadcast_json` type; consume it in `onMessage`.
- [ ] **Fleet graph render** through the card path: a pure layout reducer (exposed on
      `window.__voiceTunnel` for harnessing, like `laneOrbsView`) + the `applyLaneOrbs` painter placing
      the real `.laneorb` cards in the centre cluster (pinned, forbidden centre, settle-then-freeze) and
      drawing the activity satellites (git-state fill, chevron flow, recency fade/gradient, blob, repo
      filter). The `drawWaves` oscilloscope on the live card is untouched.
- [ ] **Home layout** under `body.sharing`: re-allocate the spec-016 grid so the fleet graph is centre
      and `#log` is full-height/narrow right; add the `fleet` `MOCK_SCENARIOS` key.
- [ ] **Canvas on demand**: decouple `#sharecanvas` visibility from `body.sharing`; add the client
      open control gated on a pointable frame; remove/gate the three auto-focus paths (Contracts);
      close → back to fleet. Card "has-something-to-show" indicator.
- [ ] Click-to-switch: confirm the existing `tapLaneOrb`→`/lane` path works from the new card
      positions (no new route).
- [ ] `describe` for any new flag/field; extend `scripts/layout.py` with a `fleet` case + assertions;
      add a reducer sweep mirroring `scripts/lanestrip.py`; keep `orbstate.py`/contract test green.

## Acceptance Criteria

- [ ] **AC1** — The default wide view is the fleet graph (cards centre + satellites), transcript
      full-height on the right; the canvas is not centre by default. *(`?mock=fleet` shot.)*
- [ ] **AC2** — The centre cards are the real agent cards: the live lane's sine wave animates for the
      exchange, status/countdown behave as in 016. *(orbstate + shot.)*
- [ ] **AC3** — Satellites render the objective activity (git-state fill, chevron flow direction,
      recency, repo clustering by primary agent), all from git+logs, none self-reported. *(integration.)*
- [ ] **AC4** — Clicking an agent card switches the live lane to it. *(integration.)*
- [ ] **AC5** — Clicking an agent **with** a pointable frame opens+focuses its canvas; clicking one
      **without** just switches; the canvas **never** opens on a hand-raise or lane switch alone.
      *(integration — the KD3 correction, explicitly asserted both ways.)*
- [ ] **AC6** — The layout settles and **freezes** (no perpetual motion); a new file/agent/repo
      nudges it and it re-settles. *(integration/manual.)*
- [ ] **AC7** — Voice, lanes, SSE, audio, and the turn model are byte-for-byte unchanged by this
      screen. *(regression.)*

## Testing Approach

### Validation Steps
1. `?mock=fleet` render → `shot` for the home layout at five viewports; `scripts/layout.py` geometry
   with a `fleet` case.
2. Integration: click-to-switch; canvas open gated on a pointable frame (both branches); assert no
   auto-focus on hand-raise/switch.
3. `orbstate.py` for the live card's sine-wave/status; regression suite for the voice/lane core.
4. `manual` on the wide screen with agents actually working — the objective activity, the freeze, and
   the on-demand canvas as lived.

### Test Cases
| Input | Expected |
|-------|----------|
| Load the wide screen (no mic, `?mock=fleet`) | fleet graph centre (cards + satellites), transcript full-height right; canvas not centre |
| An off-lane agent draws + raises a hand | its card shows the hand + "has something to show"; the canvas does NOT open or focus |
| Click an agent card that has a pointable frame | live lane switches to it AND its canvas opens + focuses |
| Click an agent card with nothing to show | live lane switches; no canvas opens |
| Switch to a lane by voice (no click) | live card animates; canvas stays closed |
| A new file/agent/repo appears | the layout nudges and re-settles, then freezes; existing nodes keep their places |
| Any voice turn / lane routing | identical to pre-spec behaviour (regression) |

## Out of Scope

- **The token histogram** and other per-agent analytics — a later slice (parked by JJ this session).
- **Any change to the voice loop / verbs / consent / turn model** — this is presentation + two
  interactions only.
- **The phone/narrow layout** — this spec is the wide/meeting home; narrow reflow is a follow-up.
- **Replacing the hand-raise signal** — 017's hand still signals on the card; only the canvas
  *auto-focus* is walked back (KD3).

## Findings — implementer (2026-09-18)

Codebase reconnaissance that grounds the contracts (one aiohttp app serves both surfaces, spec 003):

- **Layout** — `web/index.html`. Body children: `#head`, `#stage` (holds `#orbs` = the per-agent lane
  cards, `#controls`), `#log` (transcript), `#sharecanvas` (`<iframe src="/canvas?embed=1">`). Meeting
  layout is gated on `body.sharing` (CSS grid; desktop `grid-template-columns:1fr minmax(230px,26%)` —
  canvas left spanning rows 2–4, `#stage` lanes row 2 col 2, `#log` row 3 col 2). `body.sharing` is
  toggled by the bottom `/events` watcher = **true iff any lane has ≥1 frame**. The fleet redesign
  re-allocates this grid and decouples the canvas from that toggle.
- **Cards** — pure reducer `laneOrbsView(m)`; single-writer painter `applyLaneOrbs()` (the only code
  allowed to touch `#orbs`); real per-frame oscilloscope `drawWaves()`/`drawBars()` (mic/synth bars),
  not CSS scaleY. Cards are `.laneorb` buttons `data-lane` with wave svg + name + `.lanetimer` status +
  `.lanewait` countdown badge. Harness injection: `window.__voiceTunnel` diag surface (`deliver`,
  `laneOrbsView`, …).
- **Lane switch (exists)** — `tapLaneOrb` delegated on `#orbs` → `POST /lane {action:"switch",name}` →
  `handle_lane` → `_set_lane` (the one place the live lane moves) → `set_live` + `lane` broadcast.
- **Canvas focus/show** — surface shown/hidden ONLY by `body.sharing`; **no manual open control today.**
  Auto-focus paths (canvas iframe `page.py` SSE handlers): first-frame `fit`, lane-switch `useLane`
  camera restore, and server `look` (incl. spec-017 held off-lane look replayed by `set_live` /
  `_look_held`). The `raise` handler does **not** move the camera. Pointable-frame existence is
  checkable via the lane frame map + `/canvas/status`.
- **Page state channel** — the **WebSocket `/ws`** (`handle_ws` `ready` frame + `_broadcast_json`),
  NOT the SSE. Per-lane maps already live on `TunnelState` and ride `ready`/`lane`/`agent_state`; add
  `lane_activity` there. `store.py` is the JSONL turn log with **no file/git field** — derive it.
- **Test harness** — `MOCK_SCENARIOS` in `index.html` (add `fleet`; `renderMock` feeds real
  `onMessage`); `scripts/layout.py` (geometry, add a `fleet` case in `problems()`); `scripts/orbstate.py`
  (solo orb — unaffected); `scripts/lanestrip.py` (lane reducer — mirror for a fleet reducer).

## Implementation — shipped & verified (2026-09-18)

Built and deployed live (one server restart, per JJ's "minimize restarts"). What landed:

- **Server (`command_bridge/`).** New `fleet.py` — the objective activity engine folded in from the
  vault proving ground: incremental session-log tailer, git repo/dirty detection, the lane↔session
  registry, `build_board`/`cached_board`. Registry-driven (herdr-decoupled: CB knows its own lanes).
  `config.fleet_registry_dir()` + `COMMAND_BRIDGE_FLEET_REGISTRY` in `SETTINGS` + `.env.example`.
  `server.py` derives `_fleet_activity()` (with per-lane `has_frame`, FR6) in a thread and emits it on
  the **`ready` frame** and a paced **`lane_activity` broadcast** (`FLEET_REFRESH_S=2.0`); d3 vendored
  to `web/vendor/` + a `/vendor/` static route. New `command-bridge fleet` CLI + describe entry.
- **Front end (`web/index.html`).** `body.fleet` home layout (fleet graph the main column, transcript
  full-height/narrower right, canvas decoupled → on-demand); a `<canvas id="fleetcanvas">` + the ported
  d3-force sim (charge/collide/primary/blob, forbidden centre, settle-then-freeze) driving the **real
  `.laneorb` cards** as the pinned centre cluster with satellites (git-state fill, chevron flow, recency
  fade); no-repo files hidden (JJ's ask). `applyFleetHome()` makes the fleet the default for a wide
  multi-agent session (FR1). Canvas on-demand: a ⛶ open control shown only on a lane with a pointable
  frame → opens + focuses; Escape/✕ closes; the canvas never surfaces on a hand-raise or a plain switch
  (KD3 met by gating the *show*, so the iframe's auto-focus paths stay inert while hidden).
- **Verified.** `?mock=fleet` + live `shot` at 1280×800 (real data); `scripts/layout.py` extended with
  the fleet geometry (ALL PASS at five viewports); `scripts/orbstate.py` + `scripts/lanestrip.py` ALL
  PASS (live card + tap-switch unchanged); Playwright integration — **AC5 both ways** (open gated on a
  frame; plain switch never opens) and **AC4** (click switches); the live FR1 trigger confirmed on the
  real page. Full `pytest` green except two PRE-EXISTING `test_lane_corpus.py` failures (corpus drift on
  the live `sessions/dev.jsonl`; routing code untouched, and NFR1 forbids changing it here).

## References

- The project notes: the fleet-view-as-home direction and JJ's verbatim words this
  spec came from.
- `scripts/fleet.py` (the owner's own notes) — the objective fleet engine + standalone dashboard that is
  the proving ground for this view (git-awareness, incremental log tailing, the lane↔session
  registry, the force layout tuned to settle-then-freeze).
- `specs/016-lanes-over-transcript-sine-wave-agents.md` — the meeting layout this re-scopes.
- `specs/015-a-canvas-he-can-draw-on.md` — the canvas surface the on-demand rule governs.
- `specs/017-queue-off-lane-camera-moves.md` — off-lane hand/focus; KD3 refines its canvas auto-focus.
- The written rules for specs, which this spec follows.
