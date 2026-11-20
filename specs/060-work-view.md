---
id: "060"
title: The work view — the agents as a tree on the left of the repo canvas, briefs drawn on its lines
status: done
blocked_by: ["038", "052"]
blocks: []
---

# The work view — the agents as a tree on the left of the repo canvas, briefs drawn on its lines

## Overview

The fleet home put every agent in a row across the top of the repo canvas, and in liaison mode
(spec 038) a strip: each lead a card spanning its column, its workers as chips beneath. He talks to
one lead almost all the time, so the row spent the full width on cards he rarely addresses, and
nothing on the page showed the agents talking to EACH OTHER — the `brief` channel (specs 037/050) was
invisible.

JJ, voice, 2026-10-26 16:04-16:10: *"I would like to visualize how you communicate to other agents, in
a similar way of how we currently visualize interactions with commands and other files"* · *"move that
whole row into the repo canvas ... we can call it the work view"* · *"the repo canvas can take the full
height"* · *"the no-repo files expire immediately so that we only show the latest ones, so that we
reclaim space"* · *"the flow of messages between you and the agents: it's just the lines, we animate
the lines that draw the hierarchy"* · *"I would like the shapes of the agents to remain the same way,
but your agent card would become smaller ... Maybe we collapse this chart of you and your agents to
the left, and we do like a tree view."*

Iterated on `?mock=workview` renders, 16:22-16:32: hands are not a separate thing — a lead's held clips
are the tally it already shows; the header needs no "talking to" strip because the tree says it; a
promoted agent *"should be at the same distance from the left as Magnus. And there shouldn't be a line
connecting Phoenix to Magnus anymore"*; *"I wouldn't want to change the stacking or the organization
algorithm that the repos currently follow"*. 16:32: *"Yes, I like it, build it."* 16:33: *"we might
need to tighten the width of the transcript again."*

## Functional requirements

- **FR1 — The tree replaces the row.** The agent cards leave the top of the fleet view and stand in a
  column on its left. The tree is the server's liaison state (`liaisonGroups`, the same rule as
  `liaison.groups`): every lead is a root at the left edge — a card, same shape as today (name, wave,
  state, the held-clip tally, the canvas button), chip-column wide — with its workers as today's chips
  indented beneath it on a connector (a trunk under the lead, a stub into each chip). Two leads are two
  roots with no line between them. With no liaisons, every lane is a root card. Every row ends at the
  same right edge.
- **FR2 — A brief is drawn on the tree.** `POST /brief` broadcasts `{type: "brief", from, to}` to the
  pages when it can name the sender — the body's `from`, else the `[from <lane>]` prefix every liaison
  brief starts with — and the sender is a lane other than the receiver. Never the text. The page lights
  the tree line from sender to receiver in the sender's colour with the flowing chevrons a file edge
  uses, for `WV_BRIEF_S` (4 s), fading out at the end. A brief runs ON the connector; only where two
  briefs share a stretch does each ride 3px to the right of its direction of travel, so both stay
  visible. A brief between two roots has no line and draws nothing.
- **FR3 — The repo canvas takes the rest.** The repos fit the area right of the tree, top to bottom,
  with the packing, stacking and zoom ceiling unchanged. File edges leave from a card's right edge.
  The bottom agent-state strip (spec 052) stays.
- **FR4 — The no-repo box keeps only the newest files.** Only the newest `NOREPO_KEEP` (2) non-repo
  files are drawn; the rest drop at once (still inside the one-hour window).
- **FR5 — Lanes switch as before.** Each card is the same `<button data-lane>`; a tap on a lead switches
  to it, a worker chip is not a lane he can switch to (spec 038).
- **FR6 — An open canvas never covers the tree.** The on-demand agent canvas takes the stage right of
  the tree (it used to sit below the card row), so the tree stays the lane switcher.
- **FR7 — Narrower transcript.** The fleet's transcript column is `minmax(190px, 15%)` (was 210px/20%).
- **FR8 — The fixture.** `?mock=workview` renders it: magnus and a promoted phoenix as two roots, three
  briefs in flight (two sharing magnus's trunk), phoenix's tally, three repos and a no-repo box.

## Acceptance criteria

- **AC1** A brief prefixed `[from magnus]` to lane `dexter` sends exactly `{type: "brief", from:
  "magnus", to: "dexter"}` to every page; an unnamed sender, an unknown lane or a brief to oneself sends
  nothing, and every brief is still queued for its agent (`tests/test_brief_context.py`).
- **AC2** The tree geometry: every root at the same x, every worker indented one step, all right edges
  flush, no two rows overlapping; a route from a lead to its worker starts under the lead and ends at
  the worker's left edge; a route between two roots is empty (`tests/test_work_view.py`).
- **AC3** `describe` names the page event on `brief`.
- **AC4** `?mock=workview` renders at 1920x1080 and 390x844 with the tree on the left, the briefs
  moving, the repos right of the tree and the transcript narrower (screenshots in the handoff).
- **AC5** `repotree.py`, `lanestrip.py`, `crewstrip.py`, `layout.py` pass.

## Out of scope

- Promoting a lane from the page (a tap to promote). Promotion stays `command-bridge liaison`.
- Drawing briefs between leads (two roots share no line).
- ~~Nesting deeper than lead → workers; the liaison state is one level.~~ Lifted 2026-10-27 (JJ, 10:48:
  *"make sure that the agent tree view supports multiple levels because Mira should be under Phoenix"*):
  `liaison on magnus phoenix:mira,nova` gives a WORKER its own team. The team lead stays a worker under
  its liaison (not promoted, not a root); its team is drawn one level deeper, briefs run through it, and
  the crew strip orders each team after its lead. `?mock=worktree3` renders it.

## Addendum — on a phone in portrait the tree is a row of dots in the top bar (2026-10-28)

JJ, 08:59, on the phone: *"the tree view is taking too much of the very limited width in the phone in
portrait mode."* Three mocks: a vertical strip of dots (10:30: *"No, I don't think I like that ... I
would like to explore making the tree horizontal instead, and reclaiming the top bar, because what we
have is height, not width"*), then compact cards across the top bar (11:20: *"Mm no. What if we do, you
know, your idea of using dots? With the colours, but on horizontal mode."*), then this.

- Under the phone-portrait query (the one the CSS stacks the page on), `#orbs` moves into `#head` in
  place of the wordmark, between the power button and the controls, which keep their size, so the bar
  stays the old header's height. Each card is a dot in its lane colour, in the tree's reading order
  (`wvBandOrder`): a lead the biggest dot, its workers smaller after it, a worker's own team smaller
  still, a hairline gap between teams. The dot reads the card's row through `crewState`: working filled,
  idle an empty ring, waiting on him a dotted ring; a lead's held clips are a count on its shoulder; the
  live lane is ringed.
- A tap on a lead switches to it (the same handler on the same node); a tap on any dot names it for a
  moment (`wvShowName`). Open question: a dot has no room for the card's open-canvas button, so in phone
  portrait the row does not offer it.
- No tree lines up there, so a brief is simplified to both ends pulsing an outline in their colour; file
  edges come down from the dot into the canvas. The repo canvas and an open agent canvas take the full
  width (`--wv-left: 0`).
- Desktop and landscape are unchanged (card placement, `--wv-left` and the repo fit compared equal
  against `main` at 1440x900, 1920x1080, 1024x768 and 844x390).
- `repotree.py` checks it; `tests/test_work_view.py` checks the reading order.

### Revised the same day: the dots sit on the repo canvas, not in the top bar

JJ, 12:23, on the phone: *"I like the dots. I'm seeing the dots, but I would like to see the dots below
the top bar, so in the repo canvas, so that the lines can draw, and that way you have more width so that
the dots can be hopefully just one line."*

- `#orbs` stays on the stage and lays out as one row along the top of the repo canvas, across its full
  width. The header is the header again, wordmark included.
- Each agent's file lines start at the bottom of its dot (`node._sx`/`_sy`), so they draw down into the
  repos. The fit reserves the row's height (`wvTop`), so every repo sits below it.
- Everything else in the bullets above holds: sizes, states, the held-clip badge, the live ring, the
  naming tap, the lead switch, briefs as a pulsing outline, desktop and landscape unchanged.
- `repotree.py` checks the row is on the stage, the wordmark shows, the row sits under the bar, every repo
  is below it and each line starts at its dot. Four of those go red against the top-bar build.
