---
id: "062"
title: Where his attention goes, and which agent has waited on him longest
status: pending          # for JJ's review before any build (magnus, 2026-10-28 14:09)
blocked_by: ["052"]
blocks: []
---

# Where his attention goes, and which agent has waited on him longest

## Overview

JJ built the lanes so that while one agent works he talks to another, and his attention never sits
idle. He noticed the opposite happening. JJ, voice, 2026-09-22: *"the reason why I built multiple lanes
into Command Bridge is so that I could optimize my time and my attention so that I don't have agents
idle most of the time. But I have noticed somehow that it's all converging into all the agents
requiring my attention at the same time. And then all the agents get to work. And then I wait."* He
then sharpened it: *"the histogram, which is not about the agents but about ME. About how I provide my
attention throughout and who I give more attention and who I give less, and how it shifts ... a
histogram of stat columns, each representing time or turns or attention given to each lane through
time."* And, separately: *"within the agent cards there should be some indicator ... that shows when
I haven't given attention to an agent in quite a while ... Attention starvation."*

Spec 052 already shows the agents' side of this: each lane working, idle or waiting on him, along the
bottom strip. This spec adds his side, two things read from logs the server already writes:

1. **The attention histogram**: for each time bucket, how much of his attention each lane got.
2. **The starvation cue**: on an agent's card, how long it has been waiting on him since he last gave
   it attention, escalating as that grows.

Both stay a dumb view: the tool counts and draws, and draws no conclusion about who deserves attention.

> **Completion rule:** This spec is not complete until every acceptance criterion is verified through
> its named method: pytest for the aggregate and the endpoint, the page harnesses on `?mock=` fixtures
> for the views, and JJ looking at it live for the last. Build-only verification is insufficient. The
> agent must iterate until verification passes.

## Goals

- He can see, at a glance, how his attention was split across agents over the day, and how it shifted.
- An agent he has kept waiting a long time stands out on its card before he has to go looking.

## Requirements

### Functional requirements

- **FR1 — What counts as his attention.** A lane has his attention while it is the **live lane and his
  channel is open** (the orb on). Two measures per lane per bucket: **seconds** of attention, and
  **turns** (his addressed turns logged to that lane). Read from the session's timing log (live-lane
  changes and channel open/close, already stamped) and its turn log. A bucket with the channel closed
  the whole time counts no attention for anyone.
- **FR2 — The aggregate, one source.** `GET /attention?hours=<h>&bucket=<min>` and the server-free CLI
  `command-bridge attention [--hours 8] [--bucket 15] [--lane <l>]` return the same JSON, computed by
  one pure function over the two logs:
  ```json
  {"from": "...", "to": "...", "bucket_min": 15,
   "buckets": [{"start": "2026-10-28T09:00", "lanes": {"magnus": {"s": 540, "turns": 12}, "...": {}}}],
   "totals": {"magnus": {"s": 7200, "turns": 140}, "rigel": {"s": 900, "turns": 9}}}
  ```
  Lanes are the session's registered lanes, in lane order. A lane with no attention in the window
  still appears in `totals` with zeros, so a starved agent shows as a zero, not as missing.
- **FR3 — The histogram view.** One column per bucket, stacked by lane in its roster colour, height =
  seconds of attention (a toggle switches to turns). The newest column at the right. It opens from a
  control beside the bottom strip, and it covers the repo canvas while open, without replacing the
  bottom strip (spec 052). Hovering or tapping a column names each lane's share in that bucket.
- **FR4 — Starvation, defined.** A lane is **waiting on him** by spec 052's rule (it holds speech he
  has not heard, or herdr reports it blocked). Its **starved time** is how long it has been waiting
  since he last gave it attention (FR1), and it resets the moment it gets attention again. A lane that
  is not waiting on him is never starved, however long since he looked, because an agent busy with its
  own work does not need him.
- **FR5 — The starvation cue.** On the card of a starved lane: the starved minutes, as a small badge,
  and the card's edge warming in two steps at `COMMAND_BRIDGE_STARVED_WARN_MIN` (default 10) and
  `COMMAND_BRIDGE_STARVED_HOT_MIN` (default 30). The same state shows on the phone's dot row (spec
  060) as the dot's ring. The cue is the card's state, read through the one painter like every other
  card state.
- **FR6 — `status` carries it.** `status` gains `lane_starved_s` ({lane: seconds}, only starved
  lanes), so an agent can see it too: a lead in liaison mode can bring the starved one up.
- **FR7 — Config and `describe`.** The two thresholds are registered in `config.SETTINGS` and
  `.env.example`; `describe` documents `attention`, its JSON and `lane_starved_s` (Conventions 3, 5).

### Non-functional requirements

- **NFR1** The aggregate reads the logs incrementally or from a cache: computing an 8-hour window must
  not slow `/status`, which runs every second.
- **NFR2** Local only, like every log it reads.

### Technical constraints

- **TC1** No new stamps are required: live-lane changes (`lane`) and channel changes (`channel`) are
  already in the timing log, and every turn carries `lane`. A server restart restores the live lane
  without stamping a change; the aggregate treats a restart's first `lane` reading as the state from
  then on.
- **TC2** The tool decides nothing: no "you should talk to X", no ranking beyond the numbers.

## Key decisions (proposed, for JJ to confirm before the build)

- **KD1 — Attention is time live with the orb on, not time speaking.** He listens as much as he talks,
  and an agent talking to him is getting his attention. Turns are shown as the second measure because
  they say who he *spoke* to. *Alternative:* count only his speech time per lane.
- **KD2 — Starvation only while waiting on him.** Otherwise every agent heads-down on a long task would
  glow, and the cue would mean nothing. *Alternative:* time since last attention for every lane.
- **KD3 — The histogram covers the repo canvas on demand, not permanently.** JJ, 2026-10-15, on the
  strip: *"it has too much height ... it will steal from the canvases."* *Alternative:* a frame an agent
  draws on request.
- **KD4 — 15-minute buckets over the last 8 hours by default.** Long enough to show the convergence he
  described (everyone needs him at once, then everyone works), short enough to read on a phone.

## Implementation tasks

- [ ] The pure aggregate over the timing and turn logs, with FR1's rules.
- [ ] `GET /attention` and `command-bridge attention` on it; `describe`.
- [ ] Starved time per lane on the server, into `status` as `lane_starved_s`.
- [ ] The histogram view and its control, and a `?mock=attention` fixture.
- [ ] The card badge, the two warm steps, the phone dot ring, and a `?mock=starved` fixture.
- [ ] The two settings in `config.SETTINGS` and `.env.example`.

## Acceptance criteria

- [ ] **AC1** `unit` — From a fixture timing log and turn log: seconds and turns per lane per bucket
  match a hand-worked answer, including a switch mid-bucket, the channel closed for part of a bucket,
  a server restart, and a lane with no attention (zeros in `totals`). Seen to fail with the
  channel-closed rule removed.
- [ ] **AC2** `integration` — `command-bridge attention --hours 2` on the fixture logs, with no server,
  returns FR2's JSON. `GET /attention` on a test server returns the same.
- [ ] **AC3** `unit` — Starvation: a lane that starts waiting (held clip) accrues starved time, resets
  on attention, and never accrues while not waiting. A blocked lane (herdr) counts as waiting. Seen to
  fail with the waiting gate removed.
- [ ] **AC4** `kittest-snapshot` — `?mock=attention` at 1440x900 and 390x844: one column per bucket,
  stacked in lane colours, newest at the right, the bottom strip still visible; the turns toggle
  changes the heights. Checked in `scripts/repotree.py` or a new harness, with the shot opened.
- [ ] **AC5** `kittest-input` — `?mock=starved`: a lane starved 12 min shows the badge and the first
  warm step, 35 min the second, a not-starved lane neither; the phone dot row shows the ring.
- [ ] **AC6** `unit` — `describe` documents `attention`, its JSON and `lane_starved_s`; the settings
  registry and `.env.example` tests pass. Full suite green (bar known failures); pyright clean.
- [ ] **AC7** `manual` — JJ, after a working session: the histogram shows the split he remembers, and
  a starved card caught his eye before he went looking. Manual because "matches what he remembers"
  and "caught his eye" are his judgments.

## Testing approach

Fixture logs built by the test (a timing log with `lane` and `channel` stamps, a turn log with lanes)
drive the pure aggregate and the CLI. The page views run on static `?mock=` fixtures, never the live
server on 8765. The starvation clock is driven with a fake clock.

| Input | Expected |
|---|---|
| magnus live 09:00-09:10, rigel 09:10-09:15, orb on | 09:00 bucket: magnus 600 s, rigel 300 s |
| same, orb off 09:05-09:10 | magnus 300 s |
| rigel holds a clip from 09:00, magnus live until 09:20 | rigel starved 20 min, warm step 1 |
| rigel idle and holding nothing for an hour | not starved |

## Usage examples

```
command-bridge attention                    # last 8 h, 15-min buckets
command-bridge attention --hours 2 --bucket 5
command-bridge attention --lane rigel       # one lane's columns
```

## Out of scope

- Any recommendation of whom to talk to next (TC2).
- Attention outside Command Bridge (terminal, other apps).
- Changes to spec 052's strip.
- A blocked-on-him ask relayed through a lead (spec 052's stated limit).

## References

- The project backlog, 2026-09-22: "A real-time attention histogram" and "Attention-STARVATION
  indicator on each agent card" (vault).
- Spec 052 (the agent-state strip and the waiting-on-him rule), spec 060 (the phone dot row), spec 058
  (liaison alerts, a sibling use of time-in-state).
