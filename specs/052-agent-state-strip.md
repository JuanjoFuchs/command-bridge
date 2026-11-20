---
id: "052"
title: The bottom strip shows each agent working, idle or waiting on him
status: done
blocked_by: ["038"]
blocks: []
---

# The bottom strip shows each agent working, idle or waiting on him

## Overview

The strip along the bottom of the fleet view is the attention timeline (`fleetAttnStrip`, 2026-09-22):
34px, the last 10 minutes, newest at the right, coloured by which lane was live, with his and the
agent's voice as waveforms and T/R/S event letters. In liaison mode the live lane is almost always the
lead, so the colour stopped varying and the waveforms have no normal range for anything to deviate
from (research note `Command Bridge UI Reimagine - Research`, vault).

JJ, voice, 2026-10-15: *"The current timeline no longer works ... I would like a way to visually see
for how long the agents have been idle, or blocked on me"* and *"What I don't like about that bottom
part is that it has too much height ... it will steal from the canvases."* Iterating on mocks the same
day: *"we should draw a line, the agent color"* (12:30), *"remove me from the chart, so that thing can
use the full height ... the time spent waiting on me should be the dotted line. We shouldn't introduce
a new colour"* (12:34), *"remove the gaps between lines and ... follow the same ordering as in your
lanes"* (12:38), *"let's test with having all the lines be of the same thickness"* (12:40). Idle drawn as
a gap hid the agent's colour (*"I have no way to see their colour"*). His pick, 13:47, option B of
`sessions/dev.canvas/magnus/strip-opt-1.html`: *"I actually like B."* 13:50: *"Yeah, let's replace the
timeline with it."*

## What the three states mean, and where they come from

Every state is read off the same per-lane view the agent cards are painted from (`laneOrbsView`), so
the strip and the cards cannot disagree:

| State | Rule | Source |
|---|---|---|
| **waiting on him** | the lane holds speech he has not heard (`waitingRegular > 0`, the cards' "wants you" hand), and it is not the live lane with his channel on (there, the clip is playing to him); or herdr reports the agent `blocked` | the server's held clips (`lane_waiting_split`) plus the page's own unplayed queue; herdr |
| **idle** | the card's state is a parked one: herdr `idle` / `done`, or herdr `working` while the agent's only open call is its own foreground `watch` | herdr `agent_status`; the session log (`in_watch`) |
| **working** | herdr `working` otherwise, or a tunnel stage (transcribing / synthesizing / speaking) | same |

Waiting outranks the other two because a held clip is the one state he can act on (the rule the
lane strip already follows, spec 013 AC-12).

**Why herdr, not the session log (found live, 2026-10-15).** The first build read the cards' existing
state. JJ, 14:06: *"I see that everybody's busy except Phoenix. Is that accurate?"* and 14:07: *"I see
in your lane, like on the cards on top, that the agents do say working."* It was not accurate, and the
cards shared the fault. herdr showed four agents idle that the page called working: three never open a
`watch`, which the old rule reads as "thinking"; one had launched a background monitor
(`work_watch.py watch`) that the session-log reader counts as work for up to two hours. Phoenix, working
with its watch backgrounded, read idle between tool calls. herdr tracks each agent session's own state,
so the server now asks it (`herdr pane list`, ~30 ms, every activity broadcast) and the page takes its
word. With no herdr status for a lane (herdr absent, an older server) the old rule stands.

**Limits, stated so nobody reads more into the dots than is there.** "Waiting on him" means *spoke and
not yet heard*, or *stopped at a prompt in its terminal*. It does not see an agent that asked a
question he has heard and not answered (it is parked in a watch, so it reads idle), or a worker blocked
on him through its lead (workers cannot speak, spec 038). Those need an ask filed as data (the research
note's structured board), not inference, and are out of scope. A lane is matched to its herdr pane by
the pane's label, which the herdr grid sets to the lane name.

## Functional requirements

- **FR1 — Replaces the timeline.** `fleetAttnStrip`, its event letters (`fleetMark`,
  `fleetMarkConsumed`, `F.marks`) and its "agent / you / now" legend are removed. The new strip sits
  where it sat: the bottom 34px of the fleet view, drawn last, not panned or zoomed.
- **FR2 — Same window.** The last 600 s across the full width, newest at the right.
- **FR3 — One row per lane, filling the strip.** Rows are equal height (34 / lane count), with no gaps,
  in the lane strip's order: in liaison mode each lead followed by its workers (`liaisonGroups`),
  otherwise registration order. Each row is drawn in the lane's own colour (`laneHue`), at full
  opacity. No other colour is drawn on the strip besides its dark ground.
- **FR4 — The marks (option B).** Working: the row filled solid. Idle: a dashed line 2px tall (or
  the row height if smaller), centred in the row, 8px on / 4px off. Waiting on him: full-height dots,
  3px on / 3px off. The dash and dot phase is anchored to time, so the marks travel with the data
  instead of shimmering in place.
- **FR5 — History.** Sampled from the current per-lane view about once a second while the fleet view
  renders, trimmed to the window. A sample stands until the next one, but for at most
  `CREW_GAP_S` (3 s): a gap in sampling (a backgrounded tab) is drawn as nothing, never as the
  state before it. History lives in the page, like the timeline's did, so a reload starts it empty.
- **FR7 — herdr decides the card state.** Every `lane_activity` payload carries `agent_status`
  ({lane: herdr status}, `{}` when herdr is absent or slow past `HERDR_STATUS_TIMEOUT_S`), and each
  lane's activity carries `in_watch` (a foreground `command-bridge watch` still open). `laneOrbsView`
  maps herdr idle/done to idle (listening on the live lane in a watch), working to thinking unless
  `in_watch`, blocked to `blocked` (the worker chip says "blocked"); a tunnel stage still wins.
- **FR6 — Mock.** `?mock=crew` renders eight lanes in two liaison groups with ten minutes of seeded
  history covering all three states, so the strip can be shot with no server.

## Acceptance criteria

- **AC1** The pure state rule (`crewState`) maps: held regular speech off-lane → waiting; held speech
  on the live lane with the channel on → not waiting; the same with the channel off → waiting;
  intent-only held clips → not waiting; listening / idle → idle; thinking, speaking, transcribing,
  synthesizing → working (`scripts/crewstrip.py`).
- **AC2** `crewOrder` gives leads each followed by their workers, in the lane strip's order, and the
  registration order with no liaisons (`crewstrip.py`).
- **AC3** `crewRuns` merges consecutive equal samples into one run, ends the last run at now, clips
  to the window, and leaves a sampling gap longer than `CREW_GAP_S` empty (`crewstrip.py`).
- **AC4** On the real page (`?mock=crew`, static server, desktop and phone widths), canvas pixels
  show, per row of the 34px strip in the expected row order: a solid run, a dashed run (its centre
  alternates colour and ground, about 8 on / 4 off; the row's top edge is ground where a whole pixel
  row fits above the line), and a dotted run (centre and top edge both alternate, about 3 on / 3 off),
  each in that lane's colour (`crewstrip.py`).
- **AC5** Every check above is seen to fail against a planted defect (negative control), and the
  harness starts no command-bridge server (safe during a live session).
- **AC7** `laneOrbsView` with herdr status: idle with no watch → idle; idle with a busy session log
  → idle; done → idle; working with a backgrounded watch → thinking; working in a foreground watch →
  idle (listening when live); blocked → blocked, and the strip's waiting; a tunnel stage wins; no
  herdr status → the old rule (`crewstrip.py`). `parse_herdr_panes`, `herdr_status` (absent / failing
  herdr → `{}`), `in_watch` and the payload's `agent_status` (pytest).
- **AC8** Fed the live server's own inputs plus herdr, the derived state of every lane matches
  `herdr pane list` (checked 2026-10-15: 8 of 8; the old rule had 4 wrong).
- **AC6** `command-bridge shot` of `?mock=crew` shows the strip; the PNG is opened and looked at.

## Out of scope

- Ages in words ("waiting on you · 9 min") and labels on the strip: option B has none.
- "Waiting on him" for heard-but-unanswered questions, worker asks and permission prompts (see Limits).
- History kept on the server across reloads.
- The rest of the reimagined layout (the board as data, the stage, lead captions).
