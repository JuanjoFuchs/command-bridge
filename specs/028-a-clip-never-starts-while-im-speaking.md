---
id: "028"
title: A clip never starts while I am speaking, and say refuses instead of needing a pre-say watch
status: built
blocked_by: []
blocks: []
---

# A clip never starts while I am speaking, and `say` refuses instead of needing a pre-say watch

> Numbering: this is the top-level spec series (024–027 precede it). `specs/voice-tunnel/` has its
> own, older 028 (`duplicate_held`); the two are unrelated.

## Overview

Two complaints from JJ on 2026-10-08, minutes apart, about the same seam — the moment an agent's
words go from "composed" to "playing":

1. **The pre-say watch costs a turn.** Every reply is two calls: `watch --since N --reply`, then
   `say`. The only thing the first call adds that `say` does not already enforce is *"is he speaking
   right now?"* — `say` already refuses on an unread turn (spec 007, `unread_turns`).
2. **Clips start while he is still talking**, and his voice cuts them a second later.

### The cause of (2), measured before designing

The timing log (`sessions/dev.timing.jsonl`) has every `barge_in` with the stages before it. Of the
seven same-lane barge-ins on 10-05 → 10-08 where the server held the clip for his speech, **five were
released by the hold's own time cap**: `held_for`/`held_s` = 15.1, `spoken`, then `barge_in`
0.3–1.4 s later, with `asr_piece` stamps showing his utterance still running across the whole hold
(10-05 17:38 rigel, 10-06 18:32 magnus, 10-08 14:02, 14:23 and 15:05 magnus). The cap is
`_speak_now`'s `while ... waited < 15.0` (server.py ~2078): *"Bounded so a stuck VAD can never
silence the agent permanently."* A long turn from him is not a stuck VAD, but past 15 s the code
cannot tell the difference and plays into him.

The other two are a **stale-turn race**: during the hold he finished a sentence, the 0.8 s grace
expired between his sentences, and the clip — now answering something he had already added to —
started as he resumed (10-06 15:14 orion: two turns logged inside the hold; 10-06 10:10 magnus:
released after 2.7 s, he resumed 1.8 s later). 10-08 14:02 is both: capped, with a turn logged
0.2 s before the release. Nothing in `_speak_now` looks at the
turn log after acceptance, so a clip made obsolete by a turn he finished during synthesis or the hold
still plays.

**Prompt (voice, 2026-10-08, 15:40–15:41):** *"I have noticed that we are wasting turns on that extra
watch with dash dash reply. I think just the say command can reject immediately if I'm still
speaking, right?"* — and *"I have seen multiple times where I'm still speaking and a turn from you
starts playing and gets interrupted immediately because I am still speaking."*

> **Completion rule:** not complete until every AC is verified by the pure suite (fake state, no mic,
> no model) plus JJ's manual check (AC9).

## Goals

- One call to reply: `say` itself refuses when he is speaking on this lane, so the pre-say
  `watch --reply` is no longer needed in the loop.
- A live-lane clip never **starts** while he is speaking, however long he talks.
- A clip made stale by a turn he finished after it was requested is **not played**; the agent is
  told, through the `played[]` channel it already reads, and re-answers.
- Nothing changes for off-lane holds, the undelivered queue, or a caller that still runs the
  pre-say watch.

## Requirements

### Functional Requirements

- **FR1 — say refuses while he is speaking to this lane.** In `handle_say`, after the existing
  `no_lane` / `unknown_lane` / `duplicate_held` / `unread_turns` checks and before synthesis: if the
  clip would play now (its lane is the live lane, or the broadcast lane, or the session has one
  lane), the mic is not muted, and `state.talking(amplitude=False)` is true (segmenter speech, an
  open utterance, or a transcription pending — the same narrowed predicate the hold uses), refuse
  with HTTP 428 and `{spoke: false, error, code: "user_speaking", remedy, since, live_lane}`.
  Nothing is synthesized, nothing queued, no cursor moves. `remedy` is the literal
  `command-bridge watch --session <s> --lane <l> --since <lane read cursor> --reply`, which waits for
  him to finish and hands back what he said. `--now` is refused too (the hurried path).
- **FR2 — off-lane clips are never refused for his speech.** A clip for a lane he is not on is held
  (spec 012 FR7) and cannot talk over him; FR1 does not apply to it.
- **FR3 — the hold no longer releases into his speech.** `_speak_now`'s 15 s cap is replaced by
  `config.SPEAK_HOLD_MAX_S` (120 s), documented as the stuck-segmenter guard. While he is genuinely
  talking the clip keeps waiting. If the cap is reached and he is STILL talking, the clip is
  **dropped, not played** (FR5).
- **FR4 — a clip made stale by his newer turn is dropped.** `handle_say` records the head of the
  turn log at acceptance and passes it to `_speak`. After the hold and grace, immediately before the
  clip is handed to the page (live path only), if any **addressed** turn for this clip's lane has an
  id above that mark, the clip is dropped (FR5) instead of sent. Intent clips follow the same rule.
- **FR5 — a dropped clip is reported, never silent.** Nothing is sent to the page. The lane's
  `played` list (the one `watch` hands back as `played[]`) gets
  `{clip, text, played_at, cut: "dropped", heard_s: 0, why: "newer_turn" | "still_speaking"}`; a
  `clip_dropped` timing stamp records clip, lane and why; the lane's agent state returns to idle; the
  clip does not move the idle anchor (spec 024 — he heard nothing). The blocking `say` response
  carries `delivered: false, dropped: "<why>"`.
- **FR6 — the hints teach the one-call loop.** The watch `next` for a turns return stops telling the
  agent to run a pre-say `watch --reply`; it says to do the work and `say`, and that a `say` refused
  with `unread_turns` or `user_speaking` means run its `remedy`, fold in, and say again. The spec 024
  idle `next` likewise says `say` directly. The `say` CLI result for `user_speaking` emits a `next`
  naming the remedy. `--reply` stays a valid flag (its own semantics unchanged).
- **FR7 — describe.** `user_speaking` joins `error_codes` (exit 1); `say`'s notes and REFUSAL return
  name it; `played[]`'s documented `cut` values gain `dropped` with `why`. Same commit (Convention 3).

### Non-Functional Requirements

- **NFR1 — dumb tool.** No model; the checks read state the server already has.
- **NFR2 — no added latency on a clean reply.** FR1 is one in-memory predicate; FR4 reads the turn
  log only when its head moved past the mark (the `_unread_turns` pattern).

### Technical Constraints

- **TC1.** FR1 uses `state.talking(amplitude=False)`, never raw amplitude — room noise must not
  refuse a reply (the 2026-09-04 lesson in `_speak_now`). Barge-in still covers the segmenter's lag.
- **TC2.** FR4 compares against the log head at acceptance, not the lane read cursor: a turn the
  agent had already read when it called `say` is what it is answering; only turns that landed after
  it asked to speak make the clip stale.
- **TC3.** The streamed path: a dropped clip stops consuming its synthesis generator and sends no
  header.

## Key Decisions

- **KD1 — refuse at say-time, drop at play-time.** Say-time can only see the present; the 15 s and
  stale-turn cases happen after acceptance, so only the play-time check can catch them. Both are
  needed and neither replaces the other.
- **KD2 — drop, don't re-queue.** A clip that answered a question he has since extended is the wrong
  answer; replaying it later is the same interruption delayed. The agent is told and re-answers.
- **KD3 — no `--since` on `say`.** The server already knows the lane's read cursor (unread refusal)
  and the log head (FR4); a caller-supplied cursor would be a second, disagreeable source of truth.

## Contracts

- **Refusal:**
  ```json
  {"spoke": false, "code": "user_speaking",
   "error": "refusing to speak: he is speaking to you right now. Nothing was synthesized or queued.",
   "remedy": "command-bridge watch --session dev --lane magnus --since 11349 --reply",
   "since": 11349, "live_lane": "magnus"}
  ```
- **Dropped clip in `played[]`:**
  `{"clip": "clip-…", "text": "…", "played_at": 1791…, "cut": "dropped", "heard_s": 0, "why": "newer_turn"}`
- No change to the turn schema, `brief`, off-lane holds, `undelivered`, or `watch` flags.

## Implementation Tasks

- [x] `config.py`: `SPEAKING_REFUSAL_CODE = "user_speaking"`, `SPEAK_HOLD_MAX_S = 120.0`, with reasons.
- [x] `server.handle_say`: FR1/FR2 refusal; pass the log head to `_speak` (FR4).
- [x] `server._speak/_speak_now`: FR3 cap; FR4 stale check before send; FR5 drop + report.
- [x] `cli.py`: `error_codes`, say notes/returns, the `user_speaking` result `next`, turns `next`
  and idle `next` (FR6/FR7); deixis/verify skip on the new code.
- [x] Tests: `tests/test_say_speaking.py` — AC1–AC8.

## Acceptance Criteria

- [x] **AC1** — live lane, segmenter speech active: `say` (and `say --now`) returns 428
  `user_speaking`, nothing synthesized, remedy carries `--lane` and the lane cursor with `--reply`.
- [x] **AC2** — same, but only raw `user_speaking` (amplitude) true: `say` is accepted (TC1).
- [x] **AC3** — the clip's lane is not live: accepted and held as today (FR2).
- [x] **AC4** — muted, or quiet: accepted as today.
- [x] **AC5** — talking continuously past 15 s but under the cap, then quiet: the clip is held the
  whole time and played after (no release at 15 s).
- [x] **AC6** — still talking at `SPEAK_HOLD_MAX_S`: clip not sent, `played` entry `cut: dropped,
  why: still_speaking`.
- [x] **AC7** — an addressed turn for this lane appended after acceptance: clip not sent, `played`
  entry `why: newer_turn`; a turn for another lane, or a non-addressed one, does not drop it.
- [x] **AC8** — `describe` lists `user_speaking`; the turns `next` no longer contains `--reply`;
  the full suite is green.
- [ ] **AC9** — manual, JJ: a long turn is no longer talked into at 15 s, and replies arrive with one
  call (no pre-say watch).

## Out of Scope

- **The lane-switch flush** (`_flush_lane_held`) still sends held clips without a speech hold. No
  measured barge-in this week came from it; making the switch handler wait would block the audio
  path, so it needs its own design.
- **The page's own queue** (clip 2 starting right after clip 1 while he has just begun speaking) —
  not seen in the log; barge-in covers it.
- Removing the `--reply` flag.

## References

- `server.py` `_speak_now` hold loop (~2043–2115), `handle_say` (~1636), `_unread_turns` /
  `_unread_refusal` (~1479–1633), the `played` receipt handler (~3350).
- `cli.py` `_next_branch` turns branch (~2278–2326), spec 024's idle `next` (~3659), say result
  handling (~4157).
- Specs 007 (unread refusal), 012 (off-lane hold), 024 (idle anchor), 027 (long-turn tail).
