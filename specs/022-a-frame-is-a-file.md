---
id: "022"
title: A frame is a file the agent edits, and the folder is the canvas
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in b92697b; AC1-AC6 and AC9-AC12 pinned in tests; AC7/AC8 superseded by design (edits never move the camera). AC13 polling fallback in code, no test"
blocked_by: []
blocks: []
---

# A frame is a file the agent edits, and the folder is the canvas

## Overview

The canvas store is **one global JSON file today** — `~/.command-bridge-canvas.json`, every lane's every
frame in one document, each frame's content embedded **inline as an escaped JSON string**
(`canvas/store.py`; `cli.py cmd_set`, whose `--file` path does `content = Path(args.file).read_text()`
and copies that string into the frame record). Two problems fall out of that shape:

1. **Duplication and waste.** To draw, an agent writes its diagram to a scratch file, then runs
   `set --file`, which **reads that file and copies its content into the store**. The same content now
   lives in two places, and the surviving copy — an escaped string inside a global JSON — is the least
   legible one. JJ spotted this via the fleet canvas's untracked-file watch. *(2026-09-24: "agents to
   set the canvas are writing to a temporary file in their scratch and then issuing a command for that
   to be imported … that is duplication and generating a lot of waste.")*
2. **Embedding costs the agent its tooling.** HTML / SVG / mermaid embedded as JSON strings is an
   editing nightmare — escape characters, and, decisively, **no language tooling**: an agent editing a
   real `.html` file gets LSP diagnostics (a broken tag is caught on the edit), but the same HTML inside
   a JSON string gets none. *(2026-09-24: "if you start writing HTML inside of a JSON file, you will
   likely not receive that kind of information [the hints you get editing a .py or .html file]. That's
   my only fear.")*

This spec makes **each frame a native file** in a **per-agent folder**, and makes the **file watcher the
whole ingestion engine**: an agent draws by *creating or editing a file* with the normal Edit/Write
tools (full LSP, no escaping); the watcher adds it, re-renders it on save, removes it on delete, and
lays it out. A thin, **tool-owned** index carries only what a file cannot — position, links, ids — and
**references** each file by path rather than copying its content. Agents never touch the index. The
agent-facing canvas surface collapses to **`point` and `shot`** (plus `say` for voice); `set` / `look`
/ `zoom` / `add` retire, because the watcher does their work for free.

As JJ put it, the change mostly **formalizes what agents already do informally** — write a native file,
then register it — except the file now lands in a **predefined, controlled folder** the tool owns, and
registration/positioning/focus become automatic. The design and its trade-offs are grounded in
File-Backed Agent Canvas - Storage Format Research (the six-pass research this spec implements).

> **Completion rule:** This spec is not complete until all acceptance criteria are verified through the
> testing methodology below — pure/integration for the store + watcher + index, Playwright/`shot` for
> the render-and-layout path, and JJ's manual confirmation for the perceptual criteria (the focus
> animation and the sticky board reading right). Build-only verification is insufficient; iterate until
> verification passes.

> **Testing method:** pure-suite for the folder store, index round-trip, and the watcher's
> debounce/hash/ignore logic (no browser); integration driving a real folder → watcher → frame ops;
> `shot` + `?mock=` for the render + sticky-layout path; and a small `manual` core for the two
> perceptual criteria (the zoom-out/pan/zoom-in focus animation, and the board not jumping).

**Prompt (voice, 2026-09-24):** *"The canvases for the agents need to be some sort of a file that we
keep — one file per agent — the canvas renders that file … the way to interact with the canvas is edit
that file, no need to issue another command … each agent canvas is a folder made of multiple different
files and formats, and then the JSON just links them and positions them."* Refined across the same
session: the agents **edit the frame files** (mermaid / markdown / HTML / SVG); they **never hand-edit
the index**; *"why do they need to do add? Wouldn't the watcher already add automatically once it
detects a new file? Maybe the only commands are focus and point … and a shot."*; then **auto-focus** to
the latest edited file, **sticky** board (*"I wouldn't want the whole board to jump every time"*),
on-lane the camera **animates** to each edit, off-lane the focus **coalesces** to the latest.

## Goals

- An agent **draws by editing a native file** — full LSP/diagnostics, zero escaping — instead of
  embedding content through a command.
- The **watcher is the whole engine**: create → add, save → re-render, delete → remove, plus layout and
  focus. The only agent verbs left are `point` and `shot` (and `say`).
- The board is **stable**: a new frame never makes the existing frames jump.
- Focus **follows the latest edit** — animated on the live lane, coalesced to the latest off-lane — so
  JJ's eye is guided to the newest work without an explicit `look`.
- **Kill the duplication**: the index references the file; content is never copied.
- **No drift from discipline**: the tool is the sole writer of the index; agents cannot desynchronize
  it because they never touch it.

## Requirements

### Functional Requirements

- **FR1 — a per-agent folder of native files; a frame is a file.** Each lane has a controlled folder
  (`<canvas-root>/<lane>/`). Each frame is one native file whose **extension is its render type** —
  `.md` (markdown), `.mmd` (mermaid), `.html`, `.svg`, `.png`/`.jpg` (image). The folder is the store;
  there is no per-frame content anywhere else.
- **FR2 — agents edit content by editing the file.** An agent creates or edits a frame with the normal
  Edit/Write tools, getting the language tooling and diagnostics those tools provide for that file type,
  and never escaping content into a string. This is the whole point of the change (Overview §2).
- **FR3 — the watcher ingests the folder.** A file created in the folder becomes a frame; a file changed
  re-renders just that frame; a file deleted removes that frame. No command mediates this. *(2026-09-24:
  "wouldn't the watcher already add automatically once it detects a new file?")*
- **FR4 — the index carries position/links/ids only, and references files by path.** A tool-owned
  `index.json` per folder records each frame's id, its file path, and its **position** (and any links);
  it **never** stores content. Render reads content from the file the index points at. *(Kills the
  copy-into-the-store duplication.)*
- **FR5 — agents never hand-edit the index; the tool is its sole writer.** The watcher (and the
  content-generating verbs) write the index. An agent editing the index by hand is neither required nor
  supported. *(2026-09-24: "agents should not hand-edit the JSON index.")* This is what removes manifest
  drift as an agent-discipline problem (NFR2).
- **FR6 — sticky, deterministic, collision-free layout.** When a new frame appears, existing frames
  **keep their positions** and the new one is placed in free space; the board does **not** re-pack or
  jump. Positions are persisted (survive restart). A collision/overlap is resolved by moving only the
  **new** frame. An explicit, on-demand **relayout** is available for when JJ wants the board re-packed.
  *(2026-09-24: "I wouldn't want the whole board to jump every time.")*
- **FR7 — auto-focus follows the latest created/edited file.** ⚠ **SUPERSEDED 2026-10-22 (with KD5,
  AC7, AC8):** an edit never moves the camera, on any lane, in any mode — JJ, 15:37: *"for command
  bridge, I think we need to remove the feature or turn off the feature that makes the camera move
  whenever there are edits on a frame. I think the way to move the camera is through pointing."* Only
  `point --look`, `say --show` and a frame-link click move it; `relayout` and a pushed `reload` keep it
  where it is. What survives is the landing when HE opens a canvas (latest edit, `_` files skipped).
  Proof: `tests/test_edits_never_move_the_camera.py`. The original requirement, for the record:
  - **On the live lane:** the camera moves to the just-edited file automatically, using the existing
    zoom-out → pan → zoom-in animation; editing several files in turn animates to each. *(2026-09-24: "I
    wouldn't be against the focus jumping to the file that has been edited last … we have that animation
    — a zoom out, a pan, and a zoom in — that'd be nice to see.")*
  - **Off the live lane:** the focus is **held and coalesced to the latest** edited file, and replays on
    switch-back, before the lane's held clip — reusing and extending spec 017's held-look (which already
    collapses consecutive holds to the last). *(2026-09-24: "if the agent is off-lane and is editing
    multiple files, I would want the focus to queue and only reproduce the latest focus.")*
  - **Opt-out:** a way to write/update a frame **without** taking focus, for a background/status frame
    that should not pull JJ's eye (the current `--no-focus` need).
- **FR8 — the agent canvas surface collapses to `point` + `shot` (+ `say`).** `set` / `look` / `zoom` /
  an explicit add retire as agent-facing verbs — the watcher and auto-focus do their work. **Removing a
  frame is deleting its file.** `point` (deixis, spec 011) and `shot` (verify what the human sees, spec
  020) remain, because they are the two things the watcher cannot infer from a file change.
- **FR9 — content-generating verbs write files, not embedded frames.** The verbs that produce content
  programmatically — `chart` / `run`, the drawing `ink` submit (spec 015), the fleet board (spec 021) —
  write a native file into the folder (e.g. an `.svg`/`.html`), so there is **one** ingestion path (the
  folder) and no second embedding path.
- **FR10 — migration from the single JSON store.** On upgrade, the existing
  `~/.command-bridge-canvas.json` is split per lane into folders: each frame's content is written to a
  native file (extension from its `kind`), and an `index.json` records its id/position. One-way; the old
  file is retired after a successful migration.

### Non-Functional Requirements

- **NFR1 — local-only.** The folder and everything in it stay on JJ's machine, like the rest of Command
  Bridge.
- **NFR2 — the tool is the sole index writer.** Because agents never write the index (FR5), the classic
  folder-of-files failure — files and manifest drifting out of sync through fallible hand-edits (Unity
  `.meta`, Godot UID) — cannot arise from agent behavior. What remains (a crash mid-write, an orphan
  file) is handled by NFR3 + the doctor (KD8), not by asking agents to be careful.
- **NFR3 — atomic and crash-safe on both paths.** A frame file and the index are each written
  temp-then-`os.replace` (as `store.py` does today). The watcher **trusts a file only when it reads
  cleanly** (reject zero-length/partial reads; keep the last-good index on a parse failure and retry),
  and **diffs on content hash, not mtime**, so a no-op touch/rename never re-renders. A crash never
  leaves a corrupt board — the worst case is one missing frame the doctor reports.
- **NFR4 — no second render/camera path.** Reuse the existing canvas render, `/events`, and camera
  machinery (specs 015/017/018); the watcher feeds the **same** frame/look events the current ops emit.
  No forked page.
- **NFR5 — filesystem-event portability.** On paths where native FS events do not fire reliably
  (WSL/`/mnt/c`, network drives, some container mounts), fall back to **polling**; detect or configure
  it. A silently-dead watcher is indistinguishable from "no edits" and must be prevented.

### Technical Constraints

- **TC1 — the watcher runs off the event loop.** A `watchdog` observer runs on its own thread; every
  event is marshaled to the asyncio loop (`loop.call_soon_threadsafe`) before touching canvas state.
- **TC2 — coalesce the write burst.** One logical save fires several FS events (atomic-save churn:
  temp file, rename, chmod). Debounce (~100–200 ms) with a **single shared** scheduler, **accumulate**
  changed paths across a slow render, and **ignore** editor/temp artifacts (`*~`, `*.tmp`, `.swp`,
  dotfiles, the index's own temp file). Gate on `ready`/`ignoreInitial` so boot does not render the whole
  folder as N "new" frames.
- **TC3 — two writers land in the folder.** Both **agents** (Edit/Write) and the tool's **own
  generators** (FR9) write frame files; both must write atomically (TC on NFR3), and the watcher must
  treat a file the tool itself just wrote the same as one an agent wrote (idempotent per content hash, so
  the tool's own write does not loop).
- **TC4 — render type is strictly the extension.** No `render` field in the index (a second source of
  truth would be a drift axis). An unknown/mismatched extension is a **doctor** finding, not silently
  trusted metadata.

## Key Decisions

- **KD1 — a frame is a file; the folder is the store.** The unit of the canvas is a native file in a
  per-agent folder, not a record in a JSON blob. *(JJ, 2026-09-24, verbatim in the Prompt.)*
- **KD2 — the tool owns the index; agents never hand-edit it.** *(JJ: "agents should not hand-edit the
  JSON index.")* **Superseded within the session:** JJ first said the index is *"edited by using the set
  command"* (a tool-mediated write, still true in spirit), then refined it to **the watcher maintains it
  automatically** — *"why do they need to do add? Wouldn't the watcher already add automatically?"* The
  built model is the latter: the watcher (and generators) write the index; there is no agent `set`/`add`.
- **KD3 — the index references files, never copies content.** This is what removes the duplication JJ
  spotted; content has exactly one home (the file), and editing the file re-renders with no re-import.
- **KD4 — sticky layout, not reflow.** Positions persist; a new frame fills a gap; the board never jumps.
  A whole-board re-pack is an explicit on-demand action. *(JJ, 2026-09-24.)*
- **KD5 — auto-focus follows the latest edit; on-lane animate, off-lane coalesce.** Focus is automatic,
  not an agent verb. On the live lane it animates to each edit; off-lane it collapses to the latest and
  replays on switch-back, extending spec 017's held-look. A background-update opt-out exists (FR7).
  *(JJ, 2026-09-24.)*
- **KD6 — the agent surface is `point` + `shot` (+ `say`); everything structural is automatic.** *(JJ:
  "maybe the only commands are focus and point, if any … and a shot.")* Focus, too, is automated (KD5),
  so of the canvas verbs only `point` and `shot` remain agent-facing.
- **KD7 — each file stamps its own stable id, so the index is a rebuildable cache.** A frame's id lives
  in the file itself (an HTML/SVG/mermaid comment; markdown frontmatter), so identity and content survive
  even if the index is lost — only *layout* would need rebuilding. *(From the research: org-roam's
  `:ID:`, Godot's `uid://`, Unity's `.meta` GUID — the index is a cache, not the sole record.)*
- **KD8 — a standing `canvas-doctor` reconciles the folder.** Orphan files (no index entry),
  dangling entries (no file), duplicate ids, extension/type mismatches. Budgeted as a **permanent**
  maintenance verb, not a corner case — the residual cost of the folder shape that the research named as
  real. It rebuilds missing index entries from the in-file ids (KD7).
- **KD9 — folder location: `sessions/<session>.canvas/<lane>/` in the repo (CONFIRMED 2026-09-25).**
  JJ: put it *"within the Command Bridge repo … wherever we keep the logs and the timing logs …
  together with all of that."* All session state already lives in `command-bridge/sessions/` (the turn
  log `dev.jsonl`, `dev.timing.jsonl`, `dev.commands.jsonl`, the runtime json, captured audio),
  per-session-prefixed — and that whole directory is **already gitignored** (`.gitignore` line
  `sessions/`, "Runtime state"). So the canvas folder co-locates there, following the same prefix:
  `sessions/dev.canvas/<lane>/`. This satisfies KD10 (gitignored live state) **by location**, keeps all
  session state in one place, and **replaces** the current home-dir `~/.command-bridge-canvas.json`.
- **KD10 — the folder is live UI state; audit is a separate log.** The folder is not the audit trail
  (machine-mutated render state makes noisy diffs whether it is one file or many). If history is wanted,
  it lives in a separate append-only event log — out of scope here, named so the folder is not misused
  for it.

## Contracts

*The interfaces the feature adds; the how (function names, file layout) the implementer derives from
`command_bridge/canvas/`.*

- **The folder** — `sessions/<session>.canvas/<lane>/` (KD9) containing frame files + one `index.json`. A frame file's
  **basename is its logical name**; its **extension is its render kind** (TC4).
- **`index.json`** *(tool-owned; FR4)* — positions/links/ids only, e.g.:
  ```json
  {
    "version": 1,
    "frames": [
      {"id": "a1f3", "file": "research-plan.mmd", "x": 940, "y": 0, "w": 600, "h": 400},
      {"id": "c9d1", "file": "notes.md",          "x": 0,   "y": 0, "w": 900, "h": 520}
    ]
  }
  ```
  Written temp-then-`os.replace` (NFR3). No `content`, no `render` field. `links`/`edges` are reserved
  but out of scope (see Out of Scope).
- **In-file id** *(KD7)* — each frame file carries its id in a form its own format ignores: an
  `<!-- cb:id a1f3 -->` for HTML/SVG, a `%% cb:id a1f3 %%` for mermaid, an `id:` in markdown
  frontmatter. The doctor rebuilds an index entry from this if the entry is missing.
- **The watcher → frame-op mapping** *(FR3)* — new file → the existing "add frame" path (kind from
  extension, id from the in-file stamp or assigned + written back); changed file → the existing
  re-render for that frame; deleted file → the existing remove. It emits the **same** SSE frame/`look`
  events the current ops emit (NFR4), so the page is unchanged.
- **Auto-focus** *(FR7)* — after an ingest, the tool issues the existing `look` at the affected frame on
  the live lane (animated), or **holds** it off-lane via spec 017's `_look_held[lane]` (coalesced to the
  latest). The opt-out is a marker the tool honors (e.g. a per-frame `focus: false` the generator can
  set, or a filename convention) so a background write does not steal the camera.
- **`point`** *(unchanged, spec 011)* and **`shot`** *(unchanged, spec 020)* — the two surviving
  agent-facing canvas verbs.
- **`set` / `look` / `zoom` / an explicit add/remove** *(retired as agent verbs, FR8)* — `set` remains
  only as the **internal** frame-write path the generators (FR9) and migration (FR10) call, or is
  removed in favor of "write the file"; `look`/`zoom` become automatic; remove = delete the file. The
  CLI `describe` reflects the reduced surface.
- **`canvas-doctor`** *(new, KD8)* — a verb that reports and optionally repairs orphan files, dangling
  entries, duplicate ids, and extension mismatches; rebuilds index entries from in-file ids.
- **Migration** *(FR10)* — a one-time pass: read `~/.command-bridge-canvas.json`, and per lane write each
  frame's content to `<lane>/<name>.<ext>` (ext from `kind`) plus an `index.json` with its id/position;
  retire the old file on success.

## Implementation Tasks

*Ordered so the first testable slice is the whole loop end-to-end, then the additions.*

- [ ] **T1 — folder store + index.** Read/write a per-agent folder + `index.json` (atomic, NFR3) at
    `sessions/<session>.canvas/<lane>/` (KD9, confirmed), behind the existing `Store` seam so the server
    can load from either during migration.
- [ ] **T2 — the watcher (the whole loop).** `watchdog` observer → debounced/accumulated, hash-diffed,
    temp-file-ignored ingest → add/re-render/remove frame ops (FR3), off-thread bridge (TC1), WSL polling
    fallback (NFR5). First slice: create a `.mmd` in a lane folder → it renders on the canvas.
- [ ] **T3 — reference, not copy.** Frames hold a file path (FR4); render reads the file; editing the
    file re-renders with no re-import. Retire the content copy in the frame record.
- [ ] **T4 — sticky layout.** Persist positions; place a new frame in free space without moving the
    others (FR6); an on-demand relayout. Build on `page.py` layout / fit (spec 018).
- [ ] **T5 — auto-focus follows the latest edit.** Live-lane animate; off-lane coalesce via spec 017's
    held-look; the background opt-out (FR7).
- [ ] **T6 — collapse the verb surface.** Retire `set`/`look`/`zoom`/add as agent verbs; keep
    `point`/`shot`; remove = delete file; point the generators (FR9) at the file-write path; update
    `describe`.
- [ ] **T7 — `canvas-doctor`.** Reconcile orphans/dangling/dup-ids/mismatch; rebuild entries from
    in-file ids (KD7/KD8).
- [ ] **T8 — migration.** Single JSON → per-agent folders (FR10); retire the old file on success.

## Acceptance Criteria

### Core loop (the MVP slice)
- [ ] **AC1** — creating `foo.mmd` in a lane's folder renders a mermaid frame on that lane's canvas; no
  command was issued. *(integration: write a file, assert the frame appears via the SSE/frame path.)*
- [ ] **AC2** — editing that file's content re-renders **only that frame**; deleting it removes the frame.
  *(integration.)*
- [ ] **AC3** — the `index.json` holds the frame's id/position and the file **path**, and contains **no
  content**; render reads content from the file. *(pure + integration.)*
- [ ] **AC4** — an atomic-save burst (temp+rename+chmod) and a no-op touch produce **one** re-render and
  **zero** re-render respectively (debounce + hash-diff); editor temp files are ignored. *(pure/integration.)*

### Layout + focus
- [ ] **AC5** — adding a new frame leaves every existing frame's position unchanged; the new frame is
  placed without overlap. *(integration: assert positions before/after; `shot` for overlap.)*
- [ ] **AC6** — positions survive a server restart (sticky). *(integration.)*
- [ ] **AC7** — on the live lane, an edit moves the camera to that frame; off-lane, several edits coalesce
  so switch-back lands on the **latest** edited frame, before the held clip (extends spec 017).
  *(integration for ordering/coalesce; **manual** for the animation reading right.)*
- [ ] **AC8** — a background write made with the opt-out does **not** move the camera. *(integration.)*

### Surface + integrity + migration
- [ ] **AC9** — `describe` shows the agent canvas surface as `point` + `shot` (+ `say`); `set`/`look`/`zoom`
  are no longer agent-facing verbs. *(integration: grep describe.)*
- [ ] **AC10** — `canvas-doctor` reports an orphan file, a dangling entry, a duplicate id, and an
  extension mismatch, and repairs them (rebuilding an entry from the in-file id). *(pure/integration.)*
- [ ] **AC11** — a crash mid-write (simulated partial file / partial index) never corrupts the board: the
  last-good index is kept and the bad file is reported, not rendered. *(pure/integration.)*
- [ ] **AC12** — migration converts the current single JSON store to per-agent folders with one file per
  frame (extension from kind) + an index, losing no frame; the old file is retired. *(integration.)*
- [ ] **AC13** — on a polling-only path (WSL/network), a new/changed file is still ingested (fallback
  active). *(integration where feasible; otherwise documented + a config flag asserted.)*

## Testing Approach

### Validation Steps
1. Pure-suite: index round-trip (atomic write, no content), hash-diff/debounce logic, temp-file ignore,
   doctor reconciliation, the last-good-on-parse-failure guard (T1/T7/AC3/AC4/AC10/AC11).
2. Integration on a real temp folder: write/edit/delete files → assert add/re-render/remove frame ops and
   SSE events (T2/T3/AC1/AC2); sticky positions across a restart (AC5/AC6).
3. Focus: drive two lanes; assert live-lane focus follows the edit and off-lane coalesces to the latest
   before the held clip (AC7); opt-out suppresses focus (AC8).
4. Surface + migration: `describe` grep (AC9); migrate a fixture single-JSON store and assert the folder
   layout (AC12); polling fallback (AC13).
5. Manual: the focus animation (zoom-out/pan/zoom-in) reads well; the board does not jump when a frame is
   added (AC7/AC5 perceptual halves).

### Test Cases
| Input | Expected |
|-------|----------|
| write `plan.mmd` into `magnus/` | a mermaid frame appears on magnus; no command run |
| edit `plan.mmd` | that one frame re-renders; others untouched |
| delete `plan.mmd` | the frame is removed |
| atomic-save burst on one file | exactly one re-render (debounced) |
| `touch` a file, content identical | zero re-render (hash-diff) |
| add a 5th frame | frames 1–4 keep their positions; the 5th fills free space |
| edit a frame on the live lane | camera animates to it |
| off-lane: edit A then B, switch back | land on B (latest), then the held clip |
| write a background frame with opt-out | camera does not move |
| orphan file present | `canvas-doctor` reports it; rebuilds/removes per flag |
| migrate the single JSON store | per-lane folders, one file per frame + index; old file retired |

## Out of Scope

- **Links / edges between frames** — the `index.json` reserves the field, but drawing and authoring
  edges is a later spec; MVP places frames, it does not connect them.
- **Bidirectional (the canvas writing back to the files)** — this is one-way (agent/tool edits files →
  canvas renders). Canvas-side edits writing to disk (and the conflict/echo-suppression that needs) are a
  later spec; the in-file id (KD7) is chosen now so it can be added without a rewrite.
- **JJ hand-editing the frame files** — an explicit non-goal (*"I don't have any interest in editing
  them"*); legibility is for reading, and agent tooling is for the agents.
- **Interoperability with other canvas tools** — an explicit non-goal; JSON Canvas / Obsidian
  compatibility is a free bonus if it falls out, never a requirement.
- **The fleet canvas** (`index.html`, d3-force) — a separate view; this spec is the **agent** canvas
  (`canvas/page.py` + `canvas/server.py` + `canvas/store.py`).
- **A per-clip camera timeline off-lane** — one coalesced held position per lane, per spec 017/KD5, not a
  replayed animation of every intermediate focus.

## References
- The project notes; the 2026-09-24 backlog item this implements.
- `File-Backed Agent Canvas - Storage Format Research` — the six-pass research grounding every KD (the
  folder-vs-single-file decision, the org-roam cache/in-file-id lesson, the Phase-3 drift/race/doctor
  cautions, the watcher pipeline).
- `canvas/store.py` — the current single-file store (the "before"); its atomic-write discipline carries
  forward (NFR3).
- `cli.py cmd_set` — the current embed-on-`--file` path (the duplication KD3 removes).
- `specs/015-a-canvas-he-can-draw-on.md` — the frame/`shot` model and the `ink` generator (FR9).
- `specs/017-queue-off-lane-camera-moves.md` — the held-look this FR7 extends (off-lane coalesce).
- `specs/018-frames-mimic-the-canvas-ratio.md` — the focus-fit/layout this FR6 builds on.
- `specs/020-the-drawing-returns-for-verification.md` — `shot` (a surviving verb, FR8).
- `specs/021-the-fleet-is-the-home-canvas-on-demand.md` — the fleet canvas (explicitly a separate view).
- The canvas verbs and read path — `command-bridge describe` (owns the flags).
