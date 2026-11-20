---
id: "058"
title: The lead's watch is told when a worker stops, stalls or is done, and when he goes quiet
status: done
blocked_by: ["024", "037", "052", "057"]
blocks: []
---

# The lead's watch is told when a worker stops, stalls or is done, and when he goes quiet

## Overview

In liaison mode the lead manages his attention and the workers under it. Today the lead learns that
a worker stopped only when the worker briefs it, when JJ spots it on the agent-state strip (spec 052),
or when the lead remembers to look (`--fleet`, spec 025, attaches state to a return but never wakes
anyone). An agent inside a blocking `watch` cannot notice time passing, so "remember to check" fails
exactly when it matters: when JJ has ruled and gone quiet, and nobody is driving.

JJ, voice, 2026-10-16 11:37: *"I think we need a deterministic, tool based way for doing this, so that
you don't have to remember to check ... especially when I am idle, after ruling on something."* ·
11:39: *"So now we have server side pushes, right, landing on the agents. And we now have this
timeline that knows ... when agents are idle or blocked on me or all of that, right? I wonder if for
the liaison mode this push can include, I don't know, some notifications or thresholds for when an
agent has been blocked for X time or idle for X time. For you to decide what's, you know, and check
what does the agent need, or does it need anything from me or from you."* Approved: *"Yes, let's try
that."* And 11:42, of dexter: *"Dexter is stuck. It should show idle and it says API error connection
loss mid response. So it might need some nudging. And I would expect whatever is being built into
Command Bridge right now also helps with this scenario."* The context: knowing when a team is done
so it can be torn down.

The tool still decides nothing about what to do: it reports that a threshold was crossed, once, with
the facts and a `next` hint. The lead's judgment does the rest (the dumb-tool rule).

## Functional requirements

- **FR1 — Server-side detection, liaison mode only.** While the liaison map is non-empty the server
  checks every `LIAISON_ALERT_TICK_S` (15 s) each WORKER lane (a registered lane that is not a lead),
  and queues alerts for the lead that owns it (`liaison.liaison_for`). Leads are not watched.
- **FR2 — A worker's state.** From herdr (spec 052) with the session log as fallback, the same rule
  the cards use: herdr `blocked` → `blocked`; `idle` / `done` → `idle`; `working` → `idle` while its
  only open call is its own foreground `watch` (`in_watch`), else `working`. A backgrounded job of
  its own still running (`bg_work`) reads `working`. No herdr status: `work_pending` → `working`; last
  tool work older than `FLEET_WORK_RECENT_S` → `idle`; else `working`; no record → not judged. The
  server keeps when each lane entered its current state (`since`); that start is the episode.
- **FR3 — The alerts.** Each fires ONCE per episode (keyed lane + kind + episode start):
  - `worker_idle` — idle for `COMMAND_BRIDGE_LIAISON_IDLE_S` (default 600) with uncommitted work;
  - `teardown_ready` — idle for that long and nothing it edited or wrote is uncommitted (the files
    in its session-log activity, git-annotated by the board). Fires later in the same idle episode if
    the work gets committed after a `worker_idle`;
  - `worker_blocked` — blocked (herdr: stopped at a prompt in its terminal) for
    `COMMAND_BRIDGE_LIAISON_BLOCKED_S` (default 300);
  - `worker_stalled` — its pane's last lines show an API / connection error (`herdr pane read`,
    Claude Code's own banner, `config.STALL_BANNER`, since 2026-11-15: a bare-phrase list matched an agent's prose
    quoting it) continuously for `COMMAND_BRIDGE_LIAISON_STALL_S` (default 90),
    WHATEVER herdr says: dexter's stall read `working`. The episode starts at the first check that
    saw the error and ends at the first that does not. While a stall is current, `worker_idle` and
    `teardown_ready` are held back (the stall is the more specific fact).
- **FR4 — Each alert carries** `kind`, `lane`, `state`, `for_s` (whole seconds in the episode),
  `since` (ISO time), `pane` (herdr pane id when known), `uncommitted` (count, idle kinds), `error`
  (the matched line, stalled), `text` (one line, e.g. `stalled: dexter, API Error: Connection error.,
  2m`) and `next` (what to check and the command to do it with).
- **FR5 — Delivered through the push.** `/status` (and so `/status/stream`) gains
  `lane_alerts_pending` ({lead: count}); queuing an alert asks the pump to re-check at once.
  `POST /alerts/take {lane}` hands the lead's alerts over and clears them, dropping any whose episode
  has already ended (the worker went back to work before the lead looked). The queue is capped at
  `LIAISON_ALERTS_MAX` (20), oldest dropped.
- **FR6 — The lead's watch wakes on them.** Any non-`--reply` watch on a lane with pending alerts
  returns with `alerts: [...]` at a moment he is not speaking to it (the one rule). Reason `alert`
  when there are no turns and no context; alerts that land with turns, context, a lane or control
  event ride back with them (precedence: turns > context > lane/ambiguous > control > alert > idle >
  quiet). A `--reply` check never takes them.
- **FR7 — He went quiet after the lead's clip.** A watch on a LEAD lane without `--idle` and without
  `--reply` behaves as `--idle COMMAND_BRIDGE_LIAISON_QUIET_S` (default 60; 0 turns it off): spec 024's
  once-per-silence wake with every one of its suppressions, carrying `auto_idle: true` and a `next`
  that says bring the next item from the board or stay quiet. It fires after ANY clip of the lead's
  (KD2). An explicit `--idle` still wins.
- **FR8 — Config and `describe`.** The four `COMMAND_BRIDGE_LIAISON_*` seconds are registered in
  `config.SETTINGS` and `.env.example`; `describe` documents the alerts, `alerts`, the `alert` reason,
  `auto_idle` and the settings (Convention 3, 5).
- **Amended 2026-11-11 (JJ, 11:33:08, "yes, let's go with both").** One lead had 662 wakes in 7 days
  that only re-armed its watch, about 29% of its tokens. FR6: only `worker_blocked` and
  `worker_stalled` wake (`/status` gains `lane_alerts_urgent`); `worker_idle` and `teardown_ready` are
  still taken and ride whatever exit comes next. FR7: the automatic idle no longer wakes; it rides the
  next exit as `idle_since: {idle_s, anchor_clip}` and `auto_idle` is gone. An explicit `--idle`
  still wakes as before.

## Key decisions

- **KD1 — The server detects, the watch delivers.** The server already holds herdr status, the
  activity board and the liaison map, and runs whether or not the lead's watch is open, so an episode
  that crosses its threshold between watches is queued, not lost. The fired-once record lives in one
  place. The alternative (each watch judging time-in-state) needs the same server-side `since` and a
  fired store anyway.
- **KD2 — The quiet wake follows any lead clip, not only a question.** Telling a question from a
  statement needs judgment the tool must not hold, and JJ's case is the one after he RULED, where the
  lead's last clip was an acknowledgement. Once per silence keeps it from nagging.
- **KD3 — Stalled is read off the screen.** herdr reported dexter `working` while it sat on a dropped
  connection; the session log shows only that nothing happened. The error text in the pane is the one
  objective trace, and requiring it to persist for 90 s lets Claude Code's own retries finish first.
- **KD4 — "Uncommitted" is the worker's own files**, not its cwd's `git status`: a notes repo is never
  committed unprompted, so its cwd is always dirty and teardown would never fire.
- **KD5 — In memory.** A restart starts every episode afresh at the restart, so it can delay an alert
  but never fire a spurious one.

## Acceptance criteria

- **AC1** `derive_state`: herdr blocked / idle / done / working, working + `in_watch`, `bg_work`, and
  the session-log fallback each give the FR2 state (pytest).
- **AC2** `find_api_error` finds `API Error: Connection error.` and Claude Code's other banner shapes (the retry
  line included) in a pane's last lines, and ignores an error that has scrolled above them, a clean pane, and any
  line that only QUOTES or echoes an error (an agent's prose, a test run's output) (pytest; amended 2026-11-15).
- **AC3** With a fake clock: idle under the threshold → nothing; at the threshold → one
  `worker_idle` (dirty) or `teardown_ready` (clean) for its lead; the next ticks → nothing; working
  then idle again → a new episode fires again; committing during the episode → one `teardown_ready`.
  Blocked and stalled likewise, a stall fires while herdr says `working`, and a current stall holds
  back the idle kinds. A lead and a lane not in the liaison map's groups are never alerted on; a
  worker under a second lead alerts that lead (pytest).
- **AC4** Server: an alert queued shows in `lane_alerts_pending`; `/alerts/take` returns and clears
  it, drops one whose episode ended, and the cap holds (pytest).
- **AC5** Watch: pending alerts wake a lead's watch with reason `alert` and `alerts`; with a turn they
  ride back under `turns`; `--reply` neither wakes on nor takes them (pytest, stubbed `/status`).
- **AC6** A lead's watch without `--idle` fires the spec 024 idle at `LIAISON_QUIET_S` with
  `auto_idle: true`; a worker's watch does not; `COMMAND_BRIDGE_LIAISON_QUIET_S=0` turns it off;
  explicit `--idle` wins (pytest).
- **AC7** `describe` lists the alert kinds, fields and the four settings; settings registry and
  `.env.example` tests pass. Full suite green (2 known `test_lane_corpus` failures); pyright clean on
  touched files.
- **AC8** Manual, JJ (needs the server restarted onto this build): a worker parked for 10 min, or
  stalled on an API error, reaches magnus's watch once, and magnus acts on it.

## Out of scope

- Nudging the worker (sending keys, `/compact`, a brief): the lead decides and does it.
- Alerts about another LEAD (phoenix under magnus); leads speak for themselves.
- A worker "blocked on him" through its lead (an ask relayed by brief): not observable without the
  board as data (spec 052 Limits).
- Telling a question clip from a statement (KD2).
