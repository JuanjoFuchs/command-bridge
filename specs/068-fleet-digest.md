---
id: "068"
title: Every 15 minutes the lead gets one digest of the fleet, each agent's state against its open asks
status: draft
blocked_by: ["058"]
blocks: []
---

# Every 15 minutes the lead gets one digest of the fleet, each agent's state against its open asks

## Overview

Spec 058 tells a lead when ONE worker crosses a threshold (idle, blocked, stalled, hung), once per episode. What it
never does is put the whole fleet next to the work each agent owns. So an agent idle in the cafeteria with three open
asks, and an agent busy on something nobody asked for, look the same to the lead as a healthy fleet, and JJ ends up
being the one who notices.

JJ (relayed by magnus): *"we should have a script of some sort that keeps an eye on the
agents via their session logs or via herder and also on their tasks that they are supposed to be working on and give
you alerts every I don't know fifteen minutes thirty minutes ... on the current status of the agents and the tasks."* ·
*"So that you can keep them busy. Because I noticed that yesterday I had to keep telling you, Hey, I see all of these
agents are idle ... all of these agents are in the cafeteria"* · *"I would like that to be more proactive and
deterministic."* magnus: build it in Command Bridge, reuse what exists, spec first.

Still a dumb tool: it joins two facts it already has or can read (an agent's state, its owned asks) on a clock and says
which joins look wrong. What to do about them stays the lead's call.

## What it reuses

- **State, since, hung, stalled, blocked:** the spec 058 loop's inputs (`_liaison_alert_inputs`: agent-state file word,
  herdr pane, session-log progress, background jobs, the stall banner) and its `Tracker` (`episodes`, `hangs`,
  `stalls`). The digest reads the tracker; it does not detect anything 058 does not already detect.
- **Who leads whom:** `alerts._alert_lead` (team tree, then liaison).
- **Delivery:** `queue_alerts` and the watch's `alerts` field, like every 058 kind.
- **Owned asks:** the same source the Tasks frame reads (a configured tasks command), named by configuration, never
  hard-wired: this repo is public and knows nothing of anyone's notes.

## Functional requirements

- **FR1 — A digest on a clock, liaison mode only.** Every `COMMAND_BRIDGE_FLEET_DIGEST_S` (default 900; 0 turns it off),
  while the liaison map is non-empty, the server builds one `fleet_digest` alert per lead: the liaison gets every lane;
  a team lead gets the lanes under it (058's tree). One alert per lead per tick, never one per agent.
- **FR2 — One row per running lane.** `lane`, `lead`, `state` (working / idle / blocked / unknown, the 058 word) with
  `for_s` in it (the tracker's episode start), `hung` (a current `lane_hung` episode, with its silence), `stalled` (a
  current stall, with its line), `jobs` (background jobs running), and `asks`: its open owned asks counted by state
  (todo, show, waiting, doing, blocked, scheduled) plus the oldest two open titles with their `asked` time and `key`.
  **Running means a live agent pane:** a lane the session has named AND herdr lists live now (the server's cached pane
  list, trusted up to `PANES_STALE_S`). A lane named once stays in the session's names after its agent has gone, so the
  names alone counted 11 running with only the liaison up. When the pane list is unread or older than that, every named
  lane is counted, the text says `N named (pane list unread)` instead of `N running`, and the digest carries
  `running_unknown: true`. The liaison always gets its digest, even with no lane running under it, so its
  `asks_without_agent` still reaches it.
- **FR3 — The flags, each a fact with its threshold, never a judgment beyond it:**
  - `idle_with_work`: idle for at least `COMMAND_BRIDGE_LIAISON_IDLE_S` (058's 600 s) with at least one ask in todo or
    doing. The case JJ named.
  - `busy_without_ask`: working for at least `COMMAND_BRIDGE_FLEET_UNASKED_S` (default 1800) with no open ask in
    todo or doing. Leads and the standing roles (an ask in state `standing`) are exempt.
  - `hung`: a current 058 `lane_hung` episode.
  - `blocked`: blocked (herdr: a prompt in its terminal, a permission dialog included) for at least
    `COMMAND_BRIDGE_LIAISON_BLOCKED_S`, the case of a prompt nobody is looking at.
  - `stalled`: a current 058 stall.
  - `asks_without_agent`: open asks in todo or doing owned by an agent with no running lane (an agent to start, or
    asks to move). Listed once per digest, not per ask.
- **FR4 — The asks source.** `COMMAND_BRIDGE_ASKS_CMD`, a command line like COMPANION_CMD's (e.g. `python
  /path/to/tasks.py list`; convention 7, no JSON payload), run out of process with
  `COMMAND_BRIDGE_ASKS_TIMEOUT_S` (default 20), its stdout one JSON object with `tasks: [{owner, state, task, asked,
  key}]` (the tasks command's own shape). It points at his live data, so an isolated run ignores a value the settings file
  applied. Read once per digest, never per tick. Unset, failing, timing out or not JSON: the digest still goes, with
  `asks: null` on every row, the asks flags off, and `asks_error` saying why. Never run inside the server's event loop:
  the digest is its own task, so a slow source never holds a 058 tick.
- **FR5 — Text a lead can act on.** `text`: one line, e.g. `fleet 10:30: 9 running, 3 idle with work (deneb 42m, 3
  asks), 1 hung (kepler 31m), 2 asks with no agent (lyra)`. `next`: per flag, the command it suggests (058's
  vocabulary: `brief --lane`, `herdr pane read`, `<asks command> --owner`). `rows`: FR2. A digest with no flag says so in
  `text` (`fleet 10:30: 9 running, nothing to act on`).
- **FR6 — Waking.** A digest with at least one flag that is NEW since the previous digest to that lead (a lane+flag pair
  it did not carry) wakes the watch (a `WAKE_KINDS` alert). A digest whose flags are all repeats, or that has none,
  queues and rides the next exit. A flag carried for `COMMAND_BRIDGE_FLEET_RENAG_N` digests in a row (default 2, so
  30 minutes) wakes again. Why: 058 found a lead with 662 wakes in a week that only re-armed its watch; a digest that
  wakes every 15 minutes with nothing new would repeat that.
- **FR7 — Only the newest digest is kept.** A new `fleet_digest` for a lead replaces the one still queued for it, so a
  lead back from an hour away reads one digest, not four. At take, a digest is never stale (it is a snapshot with its
  time in `text`).
- **FR8 — On demand.** `command-bridge fleet digest [--lead <lane>]` prints the same digest now, read-only, without
  queuing it, so a lead or a test can see it at any time; `describe` documents the alert kind, the flags, the command
  and the four settings.
- **FR9 — Deterministic and pure at the core.** `fleet_digest.digest(lanes, inputs, tracker, asks, asks_error,
  liaisons, teams, now, thresholds, previous)` is PURE: the server gathers (058's inputs, the asks command's output) and
  calls it. Every flag and the wake rule are tested on made-up inputs. The first digest comes one period after the
  server starts (058's episodes restart with it).

## Acceptance

- A lane idle 12 min with 2 todo asks produces `idle_with_work` in the next digest to its lead; the same lane idle 8 min
  does not; idle 12 min with only `show` asks does not.
- A lane working 35 min with no todo or doing ask produces `busy_without_ask`; the liaison itself and a lane with a
  `standing` ask never do.
- A current `lane_hung` episode and a blocked lane past the blocked threshold each appear as their flag.
- Asks owned by an agent with no lane appear once under `asks_without_agent`.
- The asks command unset, timing out, exiting non-zero, or printing non-JSON: the digest still goes with `asks_error`,
  the two asks flags absent, and no exception reaches the loop.
- Two digests in a row with the same flags: the first wakes, the second does not, the third (RENAG_N = 2) wakes.
- A second digest queued before the first is taken replaces it.
- `COMMAND_BRIDGE_FLEET_DIGEST_S=0`: no digest is ever built; the 058 alerts are unchanged.
- The asks command runs in an executor; a 30 s source does not delay the 058 tick.
- `fleet digest` prints the digest with the server running, and says the server is down (exit 3) without it.
- Every new setting is in `config.SETTINGS`, `describe` and `.env.example`.

## Out of scope

- Acting on a flag (briefing, starting or stopping an agent). The lead decides.
- Changing 058's detection or its per-episode alerts.
- Showing the digest on his page. A frame of it is a later, separate ask.

## Decided

vela: *"(1) Each lead gets its own tree, as spec 058 delivers: the liaison the whole fleet, a team
lead its team. (2) 15 min, his number. (3) Yes, busy_without_ask at 30 min. (4) Yes, the tasks command via the configured
command."*
