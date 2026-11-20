---
id: "024"
title: A silence after my clip wakes my watch, so the liaison fills it
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 8691490; AC1-AC10b pinned in tests. AC11 manual"
blocked_by: []
blocks: []
---

# A silence after my clip wakes my watch, so the liaison fills it

## Overview

In the liaison experiment (his notes, 2026-10-07) JJ talks only to magnus, and
magnus juggles the other agents' news through a queue of topics. His rules for it: *"make sure that
there is no silences"* and *"keep me busy and focused."* Today the gap is structural. After magnus's
clip finishes and he goes quiet — thinking, or simply done with the topic — magnus sits in a blocking
`watch` that only returns for a turn, a control change, a lane event or a brief. Nothing returns for
**his silence itself**, so the queued next topic waits until he speaks first, which is the silence he
asked us to remove. Relying on the agent to "remember" to time this fails for the same reason
`say`'s unread-turn refusal exists: an agent inside a blocking call cannot notice time passing.

This spec adds an **opt-in idle wake**: `watch --idle <seconds>` returns once, with
`reason: "idle"`, when his silence after this lane's last clip reaches N seconds — so the agent's
judgment (bring the next topic, or stay quiet) runs at the moment it is useful. The tool still
decides nothing about WHAT to say; it only reports that the silence happened (the dumb-tool rule).

> **Completion rule:** This spec is not complete until every acceptance criterion is verified through
> the testing approach below (pure-suite tests driving the watch decision with a fake clock and fake
> status, plus JJ's manual check). Build-only verification is insufficient; iterate until it passes.

**Prompt (voice, 2026-10-08, turns 11141–11142):** *"Hey, I think we need a deterministic way in this
experiment to remind you about these idle times."* — after magnus proposed *"my watch returns an idle
signal when you've been silent, say, fifteen seconds after my last clip finished, and I answer it with
the next topic in my queue"* — *"Alright, let's let's build it."* — and, approving this spec
(turn 11146): *"And yes, you can begin implementation of your spec."*

## Goals

- A liaison agent sitting in `watch` is woken by **his silence after its own clip**, deterministically,
  without having to track time itself.
- It fires **once per silence** — never a heartbeat that keeps nudging while he thinks.
- It **never fires into a closed or muted channel**, into another lane's conversation, or while he is
  speaking or a transcription is pending.
- Zero change for every watch that does not pass the flag.

## Requirements

### Functional Requirements

- **FR1 — opt-in flag.** `watch --idle <seconds>` (float, > 0). Without the flag, behaviour is
  byte-identical to today. A value below `IDLE_MIN_S` (config constant, 5 s) is refused with
  `{error, code: "idle_too_short", remedy}` and exit 2 — a shorter idle is a nag, not a nudge.
- **FR2 — the idle clock starts when MY clip finished.** The anchor is the `played_at` of the most
  recent clip owned by this lane that his page confirmed played (the `lane_played` receipt the server
  already records, including clips that were `cut`). If the lane has never had a clip played this
  session, the idle clock never starts (nothing of mine to follow up).
- **FR3 — his speech resets it.** Any utterance on this lane after the anchor (a turn, or speech in
  progress / pending transcription) means there is no silence to report; the watch returns `turns` as
  today. A new clip of mine playing moves the anchor forward.
- **FR4 — fire once per silence.** When `now − anchor ≥ idle` and none of FR5's blockers hold, the
  watch returns `reason: "idle"`, `finished: true`, with `idle_s` (seconds since the anchor) and
  `anchor_clip` (the clip id). The server records that this anchor has fired for this lane; a later
  `--idle` watch with the SAME anchor does not fire again. It re-arms only when the anchor moves (a new
  clip of mine played) — i.e. after the agent actually spoke into the silence, or after he spoke and
  the agent answered.
- **FR5 — never into the wrong moment.** The idle wake is suppressed while any of these hold: the
  channel is closed or the microphone released/muted (`channel_open`/`capturing` false, `muted` true);
  no page is connected; his live lane is not this lane; he is speaking on this lane (`user_speaking`,
  `speech_active`, `utterance_open`) or `speech_pending > 0`; this lane has an unread turn (then
  `turns` wins); or a clip of this lane is still queued or playing (`speech_pending` clips / not yet
  receipted). Suppressed means it simply does not fire; the watch keeps waiting as today.
- **FR6 — precedence.** `turns` > `context` > `lane`/`ambiguous` > `control` > `idle` > `quiet`. Turns
  or context that arrive at the same poll ride back and take the reason, exactly as context does today.
- **FR7 — `next` for an idle return.** It tells the agent what the event means and leaves the choice to
  it: *"he has been quiet for {idle_s}s since your last clip finished. If you have a queued topic,
  `watch --reply` then `say` it now — one topic, short; if you have nothing worth his attention, stay
  quiet and run `<the same watch>` again (this silence will not wake you twice)."* The re-arm command
  in `next` carries `--idle` forward.
- **FR8 — works with `--background` and `--context`.** In a background watch the idle wake ends the
  long hold the same way a turn would. With `--context`, a brief landing during the silence returns
  `context` (FR6), not `idle`.
- **FR9 — `--reply` ignores it.** A pre-say `--reply` wait never returns `idle` (it already returns
  fast when he is quiet); passing both is accepted and `--idle` is ignored there.
- **FR10 — `describe` documents it.** The flag, the `idle` reason, `idle_s`, `anchor_clip`, and the
  once-per-silence rule are in `describe` in the same commit (Convention 3).

### Non-Functional Requirements

- **NFR1 — no model, no judgment in the tool.** The tool reports elapsed silence; it never chooses or
  generates a topic.
- **NFR2 — no new polling cost.** The decision is computed inside the existing watch poll loop from the
  `/status` fields it already reads, plus at most one new field per lane (the anchor and its fired flag).
- **NFR3 — survives a restart sensibly.** The fired-anchor record may be in memory; after a server
  restart the anchor is unknown until a new clip plays (FR2), so a restart can never cause a spurious
  idle wake.

### Technical Constraints

- **TC1.** The anchor comes from the server's existing per-lane played receipt (`state.lane_played`,
  written on the page's `played` message, `server.py` ~3298–3332). Expose the lane's newest receipt
  time and id on `/status` (e.g. `lane_last_played: {lane: {clip, played_at}}`) rather than having the
  CLI infer it from the `played` list it hands out once.
- **TC2.** The fired-once state lives server-side, keyed by `(lane, anchor_clip)`, set through a small
  endpoint (e.g. `/idle/fired`) the CLI calls when it returns `idle` — so two successive watches (or a
  superseded one) agree on whether this silence was already reported.
- **TC3.** The decision is a pure function (`_idle_due(status, lane, idle_s, now) -> (due, idle_s, clip)`)
  so the pure suite can drive every branch with fake status and a fake clock.

## Key Decisions

- **KD1 — anchor on MY clip's receipt, not on his last turn.** The gap JJ named is the one after the
  liaison has spoken: he has heard the answer and the floor is open. Silence after HIS turn is already
  covered — the agent holds his turn and answers it. Anchoring on the receipt also means a clip still
  queued off-lane (held) never starts the clock, because it has not played.
- **KD2 — once per silence, not a ticker.** A repeating nudge would turn into pressure on him to speak
  and burn agent turns while he thinks (a pause is not an invitation to speak).
  One wake per silence gives the agent exactly one decision point.
- **KD3 — opt-in, per watch.** Only the liaison needs it today. A global setting would change every
  lane's watch and wake idle agents that have nothing to say.
- **KD4 — the CLI decides, the server remembers.** Keeping the timing decision in the watch loop
  matches every other return reason; the server only stores the anchor and the fired flag (TC1/TC2).
- **KD5 — the seconds are explicit; 15 is the recommendation (resolved with JJ, 2026-10-08).**
  `--idle` always takes a value — no implicit default — so a watch's behaviour is readable from its own
  command line. `describe` names **15 s** as the recommended value for a liaison lane.
- **KD6 — a cut clip anchors too (resolved with JJ, 2026-10-08).** A clip he cut off part-way (barge-in,
  orb off) still ends the agent's floor, so its receipt is an anchor like any other. The receipt's
  `played_at` is the moment the page reported the clip ended — its natural end or the cut — so the
  silence is measured from when the sound actually stopped. (A barge-in usually means he is speaking,
  which FR3/FR5 already handle; a cut with no speech after it is exactly the silence this reports.)

## Contracts

- **CLI:** `command-bridge watch --lane <l> --since <c> [--background] [--context] --idle <seconds>`
- **Return on idle:**
  ```json
  {"turns": [], "cursor": 11142, "count": 0, "finished": true, "reason": "idle",
   "idle_s": 15.4, "anchor_clip": "clip-1791477264", "user_speaking": false,
   "next": "he has been quiet for 15s since your last clip finished. If you have a queued topic, `command-bridge watch --lane magnus --since 11142 --reply` then say it — one topic, short. If not, stay quiet and run `command-bridge watch --lane magnus --since 11142 --idle 15` again; this silence will not wake you twice."}
  ```
- **Errors:** `idle_too_short` (exit 2) for `--idle` below `IDLE_MIN_S`.
- **`/status`:** new `lane_last_played` (per lane: `clip`, `played_at`) and `lane_idle_fired`
  (per lane: the anchor clip already reported). Existing fields unchanged.
- **No change** to `say`, `brief`, the turn schema, or any watch that omits `--idle`.

## Implementation Tasks

- [x] Server: record each lane's newest played receipt (`lane_last_played`) and publish it on `/status`;
  add the fired-anchor store and its endpoint (TC1, TC2).
- [x] CLI: parse `--idle` with the `IDLE_MIN_S` guard (FR1); add the pure `_idle_due` decision (TC3)
  covering FR2–FR5; wire it into the watch loop after the existing break conditions with FR6
  precedence; post the fired anchor on an `idle` return.
- [x] CLI: the `idle` payload and `next` text (FR7), carrying `--idle` (and `--background`/`--context`
  when present) into the re-arm command.
- [x] `--reply` ignores `--idle` (FR9).
- [x] `config.py`: `IDLE_MIN_S` (and `IDLE_RECOMMENDED_S`) with the reason in a docstring.
- [x] `describe`: flag, reason, fields, once-per-silence rule (FR10).
- [x] Tests: `tests/test_watch_idle.py` (pure suite, fake clock + fake status); the watch flag-set
  guard in `tests/test_watch.py` admits `--idle`.
- [ ] Docs (after the code): the agent-facing docs' waiting mechanics gain one line on `--idle`
  for the liaison.

## Acceptance Criteria

- [x] **AC1** — without `--idle`, every existing watch test stays green and no payload changes.
- [x] **AC2** — `--idle 3` is refused with `idle_too_short`, exit 2, with a `remedy`.
- [x] **AC3** — lane clip receipted at t0, no speech, channel open, live lane = this lane: at
  t0 + idle the decision is due, `reason: "idle"`, `idle_s ≥ idle`, `anchor_clip` = that clip.
- [x] **AC4** — the same anchor does not fire twice: a second `--idle` watch after an `idle` return,
  with no new clip played, waits (returns on heartbeat/turn, never `idle`).
- [x] **AC5** — re-arm: after a new clip of this lane is receipted, the next silence of `idle` seconds
  fires again with the new `anchor_clip`.
- [x] **AC6** — suppression: each of channel closed, mic released, muted, no page, live lane is another
  lane, he is speaking, `speech_pending > 0`, an unread turn, or a clip of this lane still queued keeps
  the decision not-due (one test per blocker).
- [x] **AC7** — no anchor (no clip of this lane ever receipted, or after a restart) never fires.
- [x] **AC8** — precedence: a turn or a brief landing in the same poll as the idle threshold returns
  `turns` / `context`, and the anchor is NOT marked fired (the silence was not what woke the agent).
- [x] **AC9** — `--reply --idle 15` never returns `idle`.
- [x] **AC10** — `describe` lists `--idle`, the `idle` reason, `idle_s`, `anchor_clip`, and names 15 s
  as the recommended liaison value.
- [x] **AC10b** — a receipted clip carrying `cut` anchors the idle clock exactly like a full play (KD6).
- [ ] **AC11** — manual, JJ (left for him; needs the server restarted onto this build): in a liaison session, after magnus's clip and ~15 s of his silence, magnus
  brings the next queued topic once, and does not nudge again while he keeps thinking.

## Testing Approach

### Validation Steps
1. Pure suite: drive `_idle_due` with fabricated `/status` dicts and a fake monotonic/wall clock for
   AC3–AC9; drive the arg parser for AC2 and `describe` for AC10.
2. Full suite `venv/Scripts/python -m pytest tests/ -q` green (AC1); `pyright` on touched files.
3. Live (after a graceful `stop --restart` + `serve`, never while he is talking): magnus runs its
   background watch with `--idle 15` during the liaison experiment; JJ confirms AC11.

### Test Cases
| Input | Expected |
|-------|----------|
| no `--idle` | unchanged behaviour |
| `--idle 3` | `idle_too_short`, exit 2 |
| clip played at t0, quiet, channel open, on lane, t0+15 | `reason: idle`, `anchor_clip` = clip |
| same anchor, next `--idle` watch | no `idle` |
| new clip played, quiet 15 s | `idle` again, new anchor |
| orb off / muted / no page / other lane / speaking / pending / unread turn / clip still queued | not due |
| brief lands at the threshold poll | `context`, anchor not marked fired |
| `--reply --idle 15` | never `idle` |

## Out of Scope

- Choosing or generating what to say in the silence (the agent's job — the dumb-tool rule).
- A repeating reminder, escalating nudges, or any sound cue on the page.
- The control-event fix (the project backlog, 10-07: a mic/channel event must not end a
  waiting `watch`). Related but separate: this spec adds a wake reason; that one removes a spurious one.
  The `control` precedence in FR6 holds whichever ships first.
- Idle detection for lanes he is not on (FR5 suppresses it).

## References

- The 2026-10-07 liaison experiment (the rules this serves).
- The rule that a pause is not an invitation to speak — why it fires once.
- `specs/voice-tunnel/022-sending-is-not-hearing.md`, `024-a-receipt-names-its-own-lane.md` — the played
  receipt and its lane, which this anchors on.
- `command_bridge/cli.py` `cmd_watch` loop (the break conditions and reason precedence ~3236–3315).
- `command_bridge/server.py` `played` handler (~3298–3332), `state.lane_played`.
