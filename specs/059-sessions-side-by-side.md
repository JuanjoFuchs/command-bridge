---
id: "059"
title: One server holds several sessions, and the page switches between them
status: in_progress
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): Stages 0-2 and the dev-to-main rename built (75c36dd, 23f8329, a01561f, fa473b7, 9769c9d, 93894b4). Outstanding: Stage 4 AC12 fails, the owner's own demo launcher still calls stop --restart; AC13 manual"
blocked_by: []
blocks: []
---

# One server holds several sessions, and the page switches between them

## Overview

A server serves exactly one session today. Its turn log, canvas, lanes, held clips, liaison map and
live lane are loaded once at `serve`, and every route reads that one state. Showing a clean session
in public (a demo) therefore means a graceful restart onto it, with every working agent committed and
torn down first (the agent-facing "public demo mode" steps), and everything brought back afterwards.

JJ, voice, 2026-10-21 12:01: *"I would like us to prepare Command Bridge so that it's easier to switch
sessions. Right now, it takes restarting the server, and you do a bunch of stuff ... maybe a default
session, but the ability to specify a different session if necessary ... what I don't want is that we
have to tear down all the agents and start them up to flip sessions."* 12:06-12:09: *"the agents do not
belong to a particular session. The agents are my agents. And they should know which session to speak
to. The CLI needs a way to inform the agents what sessions are there, and what are they for ... maybe
the watch should resolve when I switch sessions, with the detail of what session I switched to."* ·
*"I think it should be the default session. And if I am not on the default session and I am on another
session and I am working with a subset of agents that have access to that other session, the other
ones should be able to continue doing their things and maybe queue turns for whenever I come back."* ·
*"instead of dev I would like to call it main."*

So one server process holds every session side by side. What there is one of stays shared: the
microphone, speech recognition, turn detection, voiceprint, voice and GPU. What belongs to a
conversation is per session: turn log, canvas, lanes, held clips, liaison map, live lane. The page
shows one session at a time and switches with no restart. Agents are not bound to a session: with no
flag a call goes to the default session, `main`; the agents he takes into another session pass
`--session`; the rest keep working on `main` and their clips wait for him.

> **Completion rule:** This spec is not complete until all acceptance criteria are verified through
> the pytest suite (`python -m pytest tests/ -q`), an isolated test server
> (`COMMAND_BRIDGE_DIR=<scratch>` + `serve --port 8799 --token probe`) driven by the CLI and a headless
> page, and AC13 live with JJ. Build-only verification is insufficient. Iterate until verification
> passes.

## Goals

- Flip the page to another session in seconds, with no server restart and no agent torn down.
- Every agent can find out which sessions exist, what each is for, and learns when JJ switches.
- No existing call changes behaviour: a CLI call without `--session` acts exactly as today.

## Requirements

### Functional Requirements

- **FR1 — Sessions side by side.** The server holds a state per session name, created on first use and
  kept for the life of the process. `serve --session <name>` (default `main`) names the one active at
  start.
- **FR2 — One active session.** Exactly one session is active: the one the page shows. Only it
  receives the microphone's turns, and only its clips play. A `say` on any other session is HELD
  (the existing held-clip path, counted on that lane's hand) and plays once that session is active
  and he is on the lane. Held clips survive a graceful restart per session, as today.
- **FR3 — Each session has a purpose.** A session carries a one-line purpose. `command-bridge session`
  lists every session with its purpose, lanes, turn count and which one is active.
  `command-bridge session <name> [--purpose "<text>"]` creates it if new, sets the purpose if given,
  and switches the page to it. The purpose persists across restarts.
- **FR4 — Switch from the page.** The page header gets a session picker in the existing dropdown
  style, listing sessions with their purposes. Choosing one switches the transcript, agent cards,
  canvas and repo canvas to that session without reloading the audio shell. A switch is refused
  while he is speaking, with the same `waiting_for_him` behaviour as a graceful stop.
- **FR5 — No flag means `main`.** A CLI call without `--session` goes to the default session, `main`,
  never to whichever session the page shows. `--session <name>` is back on the agent surface for the
  calls that belong elsewhere (a demo). `describe` states the rule: omit the flag unless you were told
  to work in another session.
- **FR6 — A switch wakes no watch.** A session switch returns no open `watch`, in any session — the
  one he left, the one he entered, or a third. No turn is consumed and no cursor moves. An agent gets
  his turns when he speaks in its session; its clips are held or played by the active-session check.
  Where he is stays readable: `active` on a watch result, `active_session` on `status`. *(Revised
  live, 2026-10-21 14:31-14:33. The first version woke the left and entered sessions, and every main
  agent announced the switch. JJ: "I think the watch should not resolve if I am moving away or into a
  session that an agent is not on. Or at all, even.")*
- **FR7 — Each session keeps its own canvas.** Lane folders are already per session
  (`sessions/<s>.canvas/<lane>/`). The canvas state that rides on them (live lane, hands, points,
  liaisons) becomes per session too, and the page's canvas follows the active session.
- **FR8 — The default is called `main`.** On the first start after this ships, the server renames
  every `sessions/dev.*` file and the `dev.canvas/` folder to `main` once, keeping turn ids, cursors,
  held clips and canvas. `dev` stays accepted as an alias for `main`.
- **FR10 — Every return says where the agent is.** `watch`, `say`, `brief`, `point` and `status`
  results carry `session` and `lane`, and `describe` explains sessions vs lanes in one place: a lane
  is an agent, a session is a conversation (its transcript and canvas); every lane lives in each
  session it is used in. JJ, 12:14: *"when we introduced multiple lanes there was a lot of issues
  with state ... and the CLI had no clear way to allow the agents to understand that now there were
  multiple lanes and what belonged in what lane. And I assume that the same issue will happen for the
  sessions."*
- **FR9 — Herdr starts agents into a session.** `herdr-grid.ps1 -Session <name>` (vault script) puts
  `--session <name>` into the started agents' boot prompts and adds their lanes to that session, not
  to `main`. Without `-Session` nothing changes.

### Non-Functional Requirements

- **NFR1 — The models load once.** A second session adds no GPU memory and no second load of any
  speech model.
- **NFR2 — A switch is fast.** Page switch to the new session's transcript and cards visible: under
  2 s on the laptop.
- **NFR3 — Nothing is lost.** No turn, held clip, cursor or canvas frame of any session is lost by a
  switch or by FR8's rename.

### Technical Constraints

- **TC1** One microphone, one page holding it: the active session is a server-wide fact, not per page.
- **TC2** The CLI finds a server through `sessions/<s>.server.json`; every hosted session needs one
  pointing at the same server so `watch`, `say`, `brief`, `point`, `status` and `turns` need no
  per-command change.
- **TC3** The dumb-tool rule holds: the server reports the switch; the agent decides what to do.

## Contract (shared by every ticket; change only through the lead)

**Session names:** `^[a-z0-9][a-z0-9-]*$`. Default `main`; `dev` is an alias that resolves to `main`
everywhere a name is accepted (after Stage 3; until then the default stays `dev`, and every ticket
reads the default from one place, never a literal).

**HTTP.** Every existing route accepts an optional `session` query parameter; absent means the
default session (never the page's active one). New:
- `GET /session` → `{"default": "main", "active": "<name>", "sessions": [{"name", "purpose", "lanes": [..], "turns": <int>, "active": <bool>}]}`
- `POST /session` body `{"name": "<name>", "purpose": "<text>"?}` → creates if new, sets the purpose
  if given, makes it active; returns the `GET /session` shape. While he is speaking it returns
  `{"error", "code": "user_speaking", "waiting_for_him": true, "remedy"}` and switches nothing.
- `/ws` stays one shared socket per page; on every switch the server pushes
  `{"type": "session", "active": "<name>", "left": "<name>", "sessions": [...]}` to every socket.

**Runtime files.** The server writes `sessions/<name>.server.json` for every session it hosts (same
host, port, token, pid), each carrying `"session": "<name>"`. A new session's file is written when it
is created.

**CLI.** `--session <name>` on every command, default the default session. New command
`command-bridge session [<name>] [--purpose "<text>"]`: no name prints the `GET /session` shape; a
name does `POST /session`. Every result of `watch`, `say`, `brief`, `point`, `status`, `turns` and
`session` carries `"session"` and, where a lane applies, `"lane"`.

**Watch on a switch.** A switch wakes no `watch` (FR6, revised 2026-10-21). There is no
`reason: "session"`. A watch result carries `"active": "<the session the page shows>"`, and `/status`
carries `active_session` and `session_switch`, so an agent can read where he is without being woken.

**Held clips.** A `say` on a session that is not active takes the existing held path (counts on the
lane's hand in that session) and is delivered when that session is active and he is on the lane.

**Purpose store.** `sessions/sessions.json`: `{"default": "main", "purposes": {"<name>": "<text>"}}`.

## Implementation Tasks

Expand → migrate → contract (never a breaking change in one step), each stage shippable on its own, behind a baseline taken first.

- [ ] **Stage 0, baseline end-to-end (before any change).** JJ, 12:15: *"I want to make sure we have
  a full end-to-end coverage of the current state so that we can monitor regressions."* A suite that
  starts a real isolated server and drives it only through the CLI, as agents do, covering today's
  multi-lane behaviour: register lanes; a turn routed to the live lane and returned by that lane's
  `watch` only; `say` on the live lane plays, off-lane is held and raises a hand, plays on switch;
  `--intent` superseded; unread-turn refusal; `brief` reaching a watch with `--context`; a lane
  switch waking only the lanes it crossed; cursors surviving a graceful restart; a canvas frame per
  lane folder; `turns --lane` scoping. Turns are injected through the server's real audio path (a WAV
  fake mic or the test hook the e2e already uses), not by writing the log. Green on the current code
  before Stage 1 starts, then run after every stage.
- [ ] **Stage 1, expand (server + CLI).** Session states side by side with the shared audio split out;
  requests carry the session (no session = `main`); runtime file per hosted session; `session`
  command with purpose; held clips for inactive sessions; `watch` reason `session`. Every existing
  test green.
- [ ] **Stage 2, migrate (page + canvas).** Per-session canvas state; header picker; page switch
  without reloading the shell; `ready` and `status` carry the session list.
- [ ] **Stage 3, rename and herdr.** `dev` → `main` migration with the alias; `describe` guidance;
  the lane launcher's `-Session`; the agent-facing "public demo mode" steps rewritten to switch instead
  of restart.
- [ ] **Stage 4, contract.** Remove the restart path from `demo-up.ps1`, proven by a search for its
  restart calls coming back empty.

## Acceptance Criteria

### Stage 0
- [ ] **AC0a** `integration`: the baseline end-to-end suite passes on the current code (before any
  Stage 1 change), each scenario seen to fail once by breaking the behaviour it covers.
- [ ] **AC0b** `integration`: the same suite passes unchanged after every later stage.

### Stage 1
- [ ] **AC1e** `integration` (end to end, the Stage 0 harness): the AC1-AC4 scenarios run as one flow
  through the CLI on a real isolated server, plus FR10: every result carries the right `session` and
  `lane`.
- [ ] **AC1** `integration` (isolated server, CLI): `session tinkerers --purpose "AI Tinkerers demo"`
  then `session` lists `main` and `tinkerers` with purposes and `tinkerers` active; no restart (same
  server pid).
- [ ] **AC2** `integration` (`_emit`-level test through the real audio handler): a turn spoken while
  `tinkerers` is active lands only in `tinkerers.jsonl`; a `watch` with no `--session` does not
  return it. Seen to fail with the routing forced to `main`.
- [ ] **AC3** `integration`: a `say` with no `--session` while `tinkerers` is active returns held,
  raises the lane's hand on `main`, and plays after `session main`.
- [ ] **AC4** `integration` (revised 2026-10-21, FR6): on `session tinkerers`, a `watch` on `main`, a
  `watch --session tinkerers` and a `watch --session third` all keep waiting; no cursor moves; his next
  words in `tinkerers` return that watch with `reason: "turns"` and `active: "tinkerers"`.
- [ ] **AC5** `unit`: every existing test passes unchanged; a call without `--session` behaves as today.
- [ ] **AC6** `integration`: GPU memory (nvidia-smi) and model-load count are the same with one session
  and with three.

### Stage 2
- [ ] **AC7** `kittest-input` (headless page on the isolated server): choosing `tinkerers` in the picker
  shows its transcript and cards within 2 s; choosing `main` again shows main's turns, cards and
  canvas frames exactly as before; the audio shell did not reload.
- [ ] **AC8** `integration`: a frame written to `sessions/tinkerers.canvas/magnus/` renders only while
  `tinkerers` is active; `main`'s frames are untouched.
- [ ] **AC9** `integration`: a switch while `speech_active` is refused with `waiting_for_him: true`.

### Stage 3
- [ ] **AC10** `integration` (temp sessions dir seeded with `dev.*` files): first start renames them to
  `main.*` with turn ids, cursors, held clips and canvas intact; `--session dev` reaches `main`.
- [ ] **AC11** `integration`: `herdr-grid.ps1 -Session tinkerers -DryRun` prints boot prompts carrying
  `--session tinkerers` and the lane added to `tinkerers` only.

### Stage 4
- [ ] **AC12** `unit`: a search of `demo-up.ps1` for `stop --restart` returns nothing.

### Live
- [ ] **AC13** `manual` (needs his mic and screen, which no harness reproduces): with five agents
  running on `main`, JJ switches main → tinkerers → main from the page; no agent restarts, the demo
  agents he started with `-Session tinkerers` hear him there, and the main agents' clips wait.

## Testing Approach

### Validation Steps
1. `python -m pytest tests/ -q` and `pyright` on touched files after each stage.
2. Isolated server: `COMMAND_BRIDGE_DIR=<scratch> command-bridge serve --port 8799 --token probe`,
   driven by the CLI with `--session`, and a headless page (`shot`, Playwright) for the picker. Never
   click anything on the live server.
3. Live only after all automated ACs pass, with a graceful restart at a moment he is not speaking.

### Test Cases
| Input | Expected Output |
|---|---|
| `say` (no flag) while `tinkerers` active | held on `main`, hand raised, plays on return |
| `say --session tinkerers` while `tinkerers` active | plays now |
| page switch while he is speaking | refused, `waiting_for_him: true` |
| any `watch` (main, tinkerers, third) during a main → tinkerers switch | keeps waiting |
| first start with `dev.*` files | renamed to `main.*`, `--session dev` still works |

## Usage Examples

```
command-bridge session                                   # list: main (active), tinkerers ...
command-bridge session tinkerers --purpose "AI Tinkerers demo, 10/21"
command-bridge say --session tinkerers "Draco here."     # a demo agent
command-bridge say "The site check passed."             # everyone else: main, held while he's away
pwsh -File scripts/herdr-grid.ps1 -Add -Agents draco -Session tinkerers
```

## Out of Scope

- Two pages showing two different sessions at the same time (one mic, TC1).
- Moving a running agent's lane between sessions.
- Per-session voice, speed or wake name.

## References

- The agent-facing "public demo mode" steps (the restart path this replaces).
- Spec 022 (a frame is a file, per-session lane folders), spec 017 (held looks), spec 024/057 (watch).
- The demo and lane-launcher scripts outside this repo.

## Findings — 059-A

**Stage 0 baseline suite (AC0a).** Run it with:

```
python -m pytest tests/e2e -q          # ~45 s, 11 scenarios; also runs inside `python -m pytest tests/`
```

(From a worktree, set `PYTHONPATH=<worktree>` first: the editable install points at the main tree.)

- **How it works.** `tests/e2e/harness.py` starts `tests/e2e/fake_serve.py serve --port <free> --token
  probe` as a subprocess, one fresh server per scenario, with COMMAND_BRIDGE_DIR, HOME/USERPROFILE and
  LOCALAPPDATA all in pytest's tmp dir. Every call is `python -m command_bridge <verb> --session e2e ...`.
  A fake page holds one `/ws` socket (hello, channel open, capturing), records each clip header and
  answers `played`. Speech goes in as PCM frames over that socket, through the real segmenter, wake
  gate and lane routing; only the recognizer's words (`asr-script.txt`), TTS bytes and the voiceprint
  model are stood in for. No GPU, no mic, no model load.
- **Scenarios:** lanes register; a turn reaches only the live lane's watch (and a spoken `hey codex`
  moves it); `say` on the live lane plays; off-lane `say` is held, raises a hand (`lane_waiting`) and
  plays on `lane switch`; `--intent` superseded by the next clip; `say` refused on unread turns; `brief`
  reaches `watch --context`; a lane switch wakes only the lanes it crossed; per-lane cursors and held
  clips survive `stop --restart` + serve; a frame written to `sessions/e2e.canvas/vega/` shows under
  vega only; `turns --lane` scoping (and a laneless `turns` refused with `no_lane`).
- **Each seen red once:** 13 deliberate breaks, one per behaviour (two for held-and-released and two
  for the restart), each run against its scenario and restored with `git checkout`.
- **Today's lane-switch rule is narrower than "every lane it crossed".** `cli._lane_event_for` wakes
  the lane he moves TO and never a bystander, but a lane he silently LEAVES wakes only if it holds a
  reply (2026-09-04, deliberate). The suite pins that. FR6 asks for the opposite on a SESSION switch
  (the session he left wakes), so Stage 1 needs its own wake path, not this one.
- **`--session` placement on `lane`.** The nested `lane` parser takes `--session` only before the
  sub-verb (`lane --session e2e add codex`). `lane add codex --session e2e` is a usage error today.
  The contract's "`--session <name>` on every command" should decide whether that order has to work.

## Findings — 059-B fixes

From the independent review of the integrated branch.

- **Contract addition — a session can be created without switching.** `POST /session` also takes
  `"switch": false`: it creates the session if new (its runtime file included, so `--session <name>`
  reaches it at once), sets the purpose if given, and leaves the active session alone. The CLI spells
  it `command-bridge session <name> [--purpose "<text>"] --no-switch`. It is not refused while he is
  speaking, because nothing moves. Without it, an agent could only reach a new session after the page
  had already been switched to it.
- **The active session is re-checked when a clip is SENT**, not only when `say` was accepted. A clip
  for a session he has left by then is held on its lane in that session. A clip for a session he has
  just entered plays, unless he is mid-sentence: that clip skipped the speech hold, so it waits as a
  raised hand instead.
- **A switch stops the left session's audio on the page.** The server puts every clip that session
  still had in flight back on its lane's hold, the one on the speaker included, and sends
  `{"type": "stop_playback", "reason": "session_switch"}`. The shell stops and empties its queue as for
  a barge-in, and marks its receipt `cut: "session_switch"`. The server ignores that receipt, so the
  clip is neither retired nor reported to its agent as heard, and it replays when he comes back.
- **The `dev` → `main` rename can no longer be refused by an agent's call.** Before `serve`, an agent's
  CLI call can create `<session>.commands.jsonl` (audit) and `<session>.watch.json` (backoff) under
  the new name. Nothing else: every other per-session file is written by the server.
  - Append-only logs (`commands`, `timing`, `said`) are joined old-then-new.
  - `watch.json` keeps the new file.
  - A folder present under both names is merged entry by entry.
  - A file identical under both names keeps one copy.
  - Only a real clash on session data still refuses.
- **The rename is all-or-nothing and waits for the old server.**
  - Every step is a reversible rename. The retired copies are parked until the last step succeeds.
  - A failed step (a file still locked) undoes every earlier one and `serve` prints
    `{error, code: "session_migration_failed", remedy}` instead of a traceback.
  - While the pid in `dev.server.json` is alive (or its port answers), the rename is skipped, with a
    `migration_deferred` notice on stderr, until the first `serve` after that server has stopped.
