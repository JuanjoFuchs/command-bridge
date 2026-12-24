---
id: "061"
title: Output ergonomics — every result carries only what the agent's next action needs
status: built
blocked_by: []
blocks: []
---

# Output ergonomics — every result carries only what the agent's next action needs

## Overview

Agents read every `watch`, `say` and `status` result into their context, and most of what those
results carry is prose they have already seen. So agents started cutting the output short, and on
2026-10-27 a cut hid a refused `say`: JJ asked "can you hear me?" twice before magnus answered.

JJ, voice: *"I have been noticing for a while that you are piping the watch command
into other commands. Why? What's driving you to do this?"* · *"we should approach this more
systematically. I think you should run an audit of all the outputs of all the commands, and we should
do an agent ergonomics pass on all the commands. And we should rethink even the JSON output if
necessary to make sure that the outputs are stripped down to what's critical and necessary only. And we
no longer do repetitive stuff in the output."*

The audit (`sessions/main.canvas/magnus/output-audit.md`, 8,498 calls in the week to 10-27, 40,162
results from the session logs) found:

- **`status`** returns 144 KB unscoped (97% frame listings for 23 lanes) and 14 KB with `--lane`.
- **`say`**: `canvas_check` is 46% of all `say` bytes, the same frames flagged on every call (one 259
  times in one session).
- **`watch`**: the long `next` rationale was re-sent 4,558 of 4,676 times; each turn carries 187 chars
  of overhead around a 63-char median text; `played` echoes the agent's own words back.
- **Two correctness bugs**: `next` drops `--lane`/`--context`, so it isn't runnable verbatim on a
  multi-lane session (6,243 of 6,509 lane-scoped `say` results); and the `liaison_mode` refusal's
  `next` says "this one was clean" and carries a literal `<cursor>`.
- **Refusal key order** puts the ~110-char `error` sentence before `code` and `remedy`, so a short cut
  keeps the sentence and loses the fix.

**Decision: keep JSON, slim the content.** Measured on one real `watch` result: 537 chars now, 189 as
slim JSON, 137 as a line format. Most of the saving is content, and JSON is the `{error, code, remedy}`
contract (Convention 8) that agents parse and branch on.

## Functional requirements

- **FR1 — Verdict keys first.** Every result leads with the keys an agent branches on (`spoke` /
  `finished`, `code`, `remedy`, `unread`); explanatory prose (`error`, `hint`) goes last.
- **FR2 — A refused `say` can't go unnoticed.** The next `watch` on that lane reports any `say` refused
  since the previous watch (`unspoken: [{at, code}]`), because a discarded result hides even the exit
  code.
- **FR3 — `next` is the runnable command, nothing else**, carrying the caller's `--lane`, `--session`
  and `--context`. Its rationale lives in `describe` (or is sent once per session per branch, keyed by
  session, not by "the previous call").
- **FR4 — `status` defaults to a summary** (~600 chars: url, phone.ready, lanes, live lane, watching
  lanes, liaison, clients, capturing, muted, agent_state, last_error, canvas.folder). Frames move to
  `--canvas` (the caller's lane, id plus problem only); internal maps to `--debug`.
- **FR5 — `canvas_check` reports a frame once per change to its file**, as `{id, problem}` without the
  advice prose. The `frame_not_landing` refusal is unchanged.
- **FR6 — A turn is `{id, text, at}`** in `watch` and `turns` (plus `reason` when it's a voice score);
  `turns --full` keeps the raw record.
- **FR7 — Default-valued fields are left out** (`verbose`, `listening`, `user_speaking`,
  `speech_pending`, `count`, `unread:[]`, `async`, echoed `session`/`lane`). `finished` and `reason`
  stay on every `watch`.
- **FR8 — `played` names the clip; text only when it was cut** (the part he didn't hear).
- **FR9 — `hint` is deduplicated like `next`**, and re-sent whenever the state it describes changes.
- **FR10 — Fix the `liaison_mode` refusal's `next`** (no "clean", no placeholder).

## Never hidden

A refusal and its `code`; unread turns; `expired` replies he never heard; `on_lane:false`;
`candidates`; `alerts`; `context`. No requirement above touches these.

## Acceptance criteria

- **AC1** A size-budget test per verb and branch fails when exceeded: watch-quiet ≤ 150 chars,
  watch with one short turn ≤ 250, say-ok ≤ 137 (120 before spec 073 added `now`), say-refused ≤ 400, status default ≤ 800.
- **AC2** Every `next` in the suite's results, run verbatim, is accepted (no `no_lane`).
- **AC3** A `say` refused and discarded shows up in the next `watch` as `unspoken`.
- **AC4** A refused `say` cut to its first 120 chars still contains `code` and `remedy`.
- **AC5** Two `say` calls in a row with no frame edited between them: the second carries no
  `canvas_check`.
- **AC6** `describe` documents every flag and field that moved (`--canvas`, `--debug`, `--full`,
  `unspoken`), in the same commit (Convention 3); the agent-facing docs stop telling agents to branch on
  fields that can now be absent.
- **AC7** Full pytest suite green; the page harnesses that read these results still pass.

## Out of scope

- A non-JSON output format.
- The verbs that are already lean: `brief`, `point`, `canvas copy`, `liaison`.
