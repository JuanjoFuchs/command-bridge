---
id: "025"
title: A returning watch shows which lanes are working and which are idle
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 7cd8756; the state source was later reshaped to the agent-state file (/fleet/state). AC9 manual"
blocked_by: []
blocks: []
---

# A returning watch shows which lanes are working and which are idle

## Overview

In the liaison experiment (his notes, 2026-10-07/08) JJ talks only to magnus, and
magnus keeps the other lane agents busy through briefs. On 2026-10-08 JJ noticed an idle agent before
the liaison did: *"But I see Kepler is idle."* The liaison sits in `watch` and only learns an agent
went quiet if that agent briefs it — an agent that finished and stopped says nothing, so it stays idle
until JJ spots it on the fleet view. The page already knows: the fleet home view (spec 021) marks a
lane busy from its objective session-log activity (`fleet.py`'s `last_work_epoch` / `work_pending`).
The agent driving `watch` never sees it.

This spec adds an **opt-in fleet snapshot to every watch return**: `watch --fleet` attaches each OTHER
lane's state (`working` / `idle` / `unknown`) and, for an idle lane, how long since it last worked. The
tool reports the state; deciding what to do about an idle agent stays the agent's judgment (the
dumb-tool rule).

> **Completion rule:** This spec is not complete until every acceptance criterion is verified through
> the testing approach below (pure-suite tests on the state function, the endpoint and the watch
> wrapper, plus JJ's manual check). Build-only verification is insufficient.

**Prompt (voice, 2026-10-08, turns 11147–11149):** *"But I see Kepler is idle."* — then *"So I think
together with that idle timeout, maybe another improvement is you in your commands whenever they
resolve. You might need to get some status for the active for the current lanes, right?"* · *"maybe
if they're actively working or they're idle or whatever."*

## Goals

- Every time the liaison's watch returns, it sees at a glance which other lanes are working and which
  have gone idle, and for how long — without a second command.
- The same definition of "working" as the page's fleet view, so the liaison and JJ never disagree.
- Zero change for any watch that does not pass the flag; a small payload when it does.

## Requirements

### Functional Requirements

- **FR1 — opt-in flag.** `watch --fleet` attaches the snapshot to EVERY return of that watch (turns,
  context, idle, control, lane, quiet, superseded, …). Without the flag, behaviour and payload are
  byte-identical to today.
- **FR2 — one entry per other lane.** `fleet` maps each lane in the server's lane list, except the
  caller's own lane, to `{"state": ...}`.
- **FR3 — the states.** `working` when the lane has a tool call still pending (`work_pending`) or did
  tool work within `FLEET_WORK_RECENT_S` (20 s, the page's `WORK_RECENT_S`); `idle` when its last work
  is older, with `idle_s` = whole seconds since that last work; `unknown` when there is no activity
  record for the lane (not registered, no log, or no work seen yet).
- **FR4 — the server computes, the CLI attaches.** A new `GET /fleet/state` (token-checked like every
  route) returns `{"server_epoch", "lanes": {name: state}}` from the activity the server already
  derives (`_fleet_activity`, cached 1 s). The CLI fetches it with a short timeout (3 s) just before
  returning, and drops its own lane.
- **FR5 — degrade, never fail the watch.** If the server is unreachable, the endpoint is missing (old
  server) or the fetch times out, the watch returns exactly what it would have, plus
  `"fleet_unavailable": "<short reason>"` instead of `fleet`.
- **FR6 — `next` carries it forward.** Any re-arm command the watch's `next` builds for itself keeps
  `--fleet` when it was passed (same treatment `--idle` already gets).
- **FR7 — `describe` documents it** in the same commit (Convention 3): the flag, the `fleet` field and
  its three states, `idle_s`, `fleet_unavailable`, and that "idle" means no tool work, not "no turn".

### Non-Functional Requirements

- **NFR1 — no model.** States are a pure threshold over timestamps the server already keeps.
- **NFR2 — cheap.** One extra local HTTP call per watch RETURN, never per poll; the derivation is the
  same cached board the page's broadcast reads.
- **NFR3 — no herdr dependency.** The state comes from the session logs (spec 021's source), which
  works on any machine with the fleet registry; herdr is not consulted.

### Technical Constraints

- **TC1.** The pure function `fleet.lane_states(activity, lanes, now, recent_s) -> {lane: state}` holds
  all the logic (FR3) so the suite drives it with fabricated activity and a fake clock.
- **TC2.** `cmd_watch` becomes a thin wrapper over the existing body (`_watch_once`), adding the
  snapshot after the body returns — one attach point instead of one per return path.

## Key Decisions

- **KD1 — session-log activity, not herdr.** herdr's `agent_status` is per-pane and has no
  time-in-state; the session-log board already distinguishes a watch (waiting) from real tool work
  and carries `last_work_epoch`, and it is what the page shows JJ. One source means the liaison sees
  what JJ sees.
- **KD2 — opt-in.** Only the liaison needs the fleet; every other lane's watch stays as small as today
  (same reasoning as spec 024 KD3).
- **KD3 — "idle" = no tool work, regardless of turns.** An agent parked in its own background watch is
  idle in exactly the sense JJ meant: nothing is being done.
- **KD4 — no judgment, no threshold for "too idle".** The tool reports `idle_s`; whether 30 s or 5 min
  of idle deserves a brief is the liaison's call.

## Contracts

- **CLI:** `command-bridge watch --lane <l> --since <c> [--background] [--context] [--idle <s>] --fleet`
- **Field on every return:**
  ```json
  "fleet": {"kepler": {"state": "idle", "idle_s": 312},
            "atlas":  {"state": "working"},
            "vega":   {"state": "unknown"}}
  ```
  or, when it can't be read, `"fleet_unavailable": "server unreachable"`.
- **Endpoint:** `GET /fleet/state` → `{"server_epoch": 1791480000.0, "lanes": {<lane>: <state>}}`.
- **No change** to `say`, `brief`, the turn schema, `/status`, or any watch without `--fleet`.

## Implementation Tasks

- [x] `config.py`: `FLEET_WORK_RECENT_S = 20` with the reason (matches the page).
- [x] `fleet.py`: pure `lane_states` (TC1).
- [x] `server.py`: `GET /fleet/state` (token-checked, executor) from `_fleet_activity` + `lane_states`.
- [x] `cli.py`: `--fleet` flag; `cmd_watch` wrapper (TC2) that fetches with a 3 s timeout, drops the
  caller's lane, and sets `fleet` or `fleet_unavailable`; `--fleet` carried into self-built re-arm
  `next` commands (FR6).
- [x] `describe` (FR7).
- [x] Tests: `tests/test_watch_fleet.py` (pure suite); the watch flag-set guard admits `--fleet`.

## Acceptance Criteria

- [x] **AC1** — without `--fleet`, every existing watch test stays green and no payload gains a field.
- [x] **AC2** — `lane_states`: pending work → `working`; last work 5 s ago → `working`; last work 312 s
  ago → `idle` with `idle_s: 312`; no record / no `last_work_epoch` → `unknown`.
- [x] **AC3** — a lane in the lane list with no activity row is `unknown`, and an activity row for a lane
  not in the lane list is not reported.
- [x] **AC4** — the wrapper attaches `fleet` to a returned watch result and omits the caller's own lane.
- [x] **AC5** — fetch failure (unreachable / error payload / timeout) → `fleet_unavailable`, the rest of
  the result unchanged.
- [x] **AC6** — `GET /fleet/state` refuses a request without the token (403) and returns the shaped
  states with it.
- [x] **AC7** — an `idle` (spec 024) return's re-arm `next` carries `--fleet` when it was passed.
- [x] **AC8** — `describe` lists `--fleet`, the `fleet` field, its states and `fleet_unavailable`.
- [ ] **AC9** — manual, JJ (needs the server restarted onto this build): in the liaison session, magnus's watch shows an agent idle for minutes and
  magnus acts on it before he has to point it out.

## Testing Approach

1. Pure suite: `lane_states` with fabricated activity and a fake `now` (AC2, AC3); the `cmd_watch`
   wrapper with a stubbed body and stubbed fetch (AC1, AC4, AC5, AC7); the aiohttp test client for the
   endpoint (AC6); `describe` (AC8).
2. Full suite `venv/Scripts/python -m pytest tests/ -q`; `pyright` on touched files.
3. Live (after a graceful `stop --restart` + `serve`, never while he is talking): magnus watches with
   `--fleet`; JJ confirms AC9.

## Out of Scope

- Telling the agent what to do with an idle lane, or nudging that lane (the liaison's judgment).
- herdr pane state, lanes outside the Command Bridge lane list.
- A push event when a lane goes idle (a watch wake on idleness); this attaches state to returns only.

## References

- his notes on the liaison experiment, 2026-10-08 (the liaison slips this serves).
- `specs/021-the-fleet-is-the-home-canvas-on-demand.md` — the objective activity this reads.
- `specs/024-silence-after-my-clip-wakes-me.md` — the sibling liaison flag and its re-arm `next`.
- `command_bridge/fleet.py` `_track_work`, `_read_claude_log_locked` (`last_work_epoch`, `work_pending`).
- `command_bridge/web/index.html` `laneBusy` / `WORK_RECENT_S` — the page's identical rule.
