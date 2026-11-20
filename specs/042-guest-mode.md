---
id: "042"
title: Guest mode — on a guest lane, a voice that is not his still reaches the agent
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in ec929b2; AC1 pinned in tests/test_guest.py. AC2 manual"
blocked_by: []
blocks: []
---

# Guest mode — on a guest lane, a voice that is not his still reaches the agent

## Overview

JJ, 2026-10-09, playing a game with a guest through the `genie` liaison lane: *"[the guest] just
spoke on that turn, but Command Bridge did not recognize [them] because it's tuned to my voice."* Turns
11958-11969 on `genie` were all `addressed:false` (`not-owner:0.00` / `not-addressed`): the voiceprint
knows only JJ, so `watch --lane genie` never woke and the genie missed the guest's wishes.

> **Completion rule:** not complete until every acceptance criterion is verified. The guest being heard
> on the live lane is JJ's check.

## Functional requirements

- **FR1** `command-bridge guest on|off --lane <l>` (bare reads), `POST /guest`; persisted per session;
  `status.guest_lanes` and `describe` show it. Off by default.
- **FR2** On a guest lane, a final turn refused only for not being his voice (`not-owner:*`,
  `not-addressed`) is addressed, with `reason: "guest"` and `speaker: "guest"` on the logged turn, so
  the lane's `watch` wakes and the agent knows it is not JJ.
- **FR3** Nothing else moves: echo of an agent's own clip and refused summons stay refused; a guest
  never switches lanes by saying a name; his own turns and every other lane are unchanged; barge-in
  and turn-taking are untouched (the rule runs after them, at logging).

## Acceptance criteria

- **AC1** `tests/test_guest.py` — the rule, persistence, the logged `speaker`, the handler, and that the
  server applies it after routing and never switches lanes for a guest (red before, green after).
- **AC2 (JJ)** On `genie`, the guest's wishes reach the genie, tagged `speaker: guest`.

## Not done (optional in the ask)

Enrolling a second named voice so turns carry the guest's name — the guest flag was the must-have.
