---
id: "069"
title: A lead's say result counts what it owes him, frames he hasn't seen, briefs he hasn't heard, questions left open
status: draft
blocked_by: ["037", "050"]
blocks: []
---

# A lead's say result counts what it owes him

## Overview

A lead lane (spec 037) is the one agent that talks to him, so everything the team makes reaches him only through it: a
worker's frame copied onto its canvas (spec 050), a worker's brief, his own question. Nothing counts what has not reached
him yet. A copied frame nobody showed, a brief nobody relayed and a question answered by a clip about something else all
look the same as work that landed, so he finds the gap himself, late.

His words: *"We need to have tooling around this. Somehow, there needs to be some sort of queue of things you haven't
shown me ... It should be automatic."* · *"when a frame is copied, it gets a state not shown to me. And when you do a say
with show of that frame, then it gets updated."* · on where the count goes: *"Maybe just on say."* · on closing a
question only by naming it: *"Okay, let's try that."*

Still a dumb tool: it records four facts it already sees go by (a frame written or copied, a frame shown, a brief
received, a turn with a question mark) and counts them. Whether something was worth showing stays the lead's call, which
is why every item closes by an act of the lead and nothing expires.

## The ledger

One append-only file per session, `sessions/<session>.owed.jsonl`, one JSON record per line. Append-only so a crash
loses at most the line being written and a restart reads everything back; written by the server, and by the CLI's
`canvas copy`, which works with no server. Records:

- `{"k": "baseline", "lane", "frames": {id: [mtime, sha]}, "at"}`: the first time a lead lane is counted, every frame
  on it then counts as shown as it was, so the queue starts at zero (FR8); a later edit makes it changed.
- `{"k": "brief", "id": n, "lane", "from", "at"}`: a brief into a lead lane. `id` is the session's next brief number.
- `{"k": "question", "turn": id, "lane", "at"}`: a turn addressed to a lead lane whose text asks a question (FR3).
  The turn id only, never his words: they stay in the turn log, and keeping them in a second file that outlives it is
  a privacy call this tool does not make.
- `{"k": "copied", "lane", "frame", "from", "at"}`: `canvas copy` put a worker's frame on a lane.
- `{"k": "shown", "lane", "frame", "sha", "at"}`: a `point --look` (or a held look replayed on his switch) on a lead
  lane, which moves the camera to it now; `sha` is the content he was shown (FR1a).
- `{"k": "said", "clip", "lane", "answers": ["b41", "t28512"], "show", "sha", "at"}`: an accepted say on a lead lane that
  carries `--answers` or `--show`. It closes nothing yet.
- `{"k": "played", "clip", "at"}` / `{"k": "unheard", "clip", "at"}`: that clip's fate. Played through, without a cut,
  closes what it carried. Every other end (cut by a barge or the orb, dropped, retracted, an intent superseded,
  synthesis failed) leaves its items open again.

## Functional requirements

- **FR1 — Frames.** A frame on a lead lane is **unshown** from the moment it is written or copied until it is shown:
  a `point --look`, or a `say --show` clip he heard through. One edited after its last show (FR1a: by content) is
  **changed**, counted apart. Nothing else that refreshes a frame's age (a chart taking rows, a cue mark, a plain
  point) counts, so the frame's index `shown` stamp is not reused.
- **FR2 — Briefs.** Every brief into a lead lane is recorded with an id, carried on the brief as the watch prints it
  (`id: "b41"`), and is **unheard** until a say on that lane naming it in `--answers` is heard. Nothing else closes
  it. A heard `say --show` of a frame copied onto the lane from that brief's sender after the brief arrived marks the
  brief `shown: <frame>` and keeps it counted, because a brief can carry warnings that are not on the frame it asks to
  show, and closing it on the show would leave them unsaid. Every brief counts, team traffic included; an operational
  one is closed by naming it. **Being printed by a watch never closes a brief:** a watch can print into a background
  output file nobody reads.
- **FR3 — His questions.** A turn addressed to a lead lane whose text ends a sentence with `?` (the recognizer's own
  punctuation, so no model; `?!`, `??` and `?)` count, a `?` inside a word does not) is **open** until a say on that lane carrying `--answers t<turn id>` is heard. No plain say
  closes it.
- **FR4 — `say --answers`.** A comma list of `b<n>` and `t<n>` ids. Recorded only when the say is accepted (past every
  refusal), so a refused say closes nothing; refused with `--intent`, because an "about to" clip answers nothing. An id
  that is not owed on that lane is reported back in `answers_unknown`, never an error: the clip still goes.
- **FR4a — Closed on hearing, not on acceptance.** An answer that expires unheard is exactly the miss this queue exists
  to catch. While the clip carrying an item waits (held off-lane, queued, on the air), the item stays in the count as
  **pending** with that clip's id (`answer_pending` in the say block, `state: pending, clip` in status). A played
  receipt without a cut closes it; any other end of the clip makes it open again.
- **FR5 — On every say result from a lead lane, one `owed` block:** `{frames, changed, briefs, questions, oldest}`,
  where `oldest` lists at most three of the oldest open items as `<id> <age>` (`potluck-form 14m`, `t28512 9m`,
  `b41 12m`). Absent when nothing is owed, so a clean lane adds no words. Not on watch or brief results.
- **FR6 — `status --lane <lead>`** carries `owed` in full: every open item with its kind, id and age. No new command.
- **FR7 — Kept out of the count:** `_` files (the status board included), live frames (`<id>.live/`, the app frames
  among them), anything not a frame (`folder.is_frame`), and an image a document on the lane embeds (the page draws it
  inside that document, never alone, so it is owed as the document). Archived frames are gone from the folder and from
  the count.
- **FR8 — Rollout at zero.** A lead lane with no baseline record gets one, listing its frames with their content, the
  first time it is counted, or the first time `canvas copy` writes to it while it leads (before the copy lands, so a
  frame copied ahead of the first count is owed, never folded in). A copy to a lane that does not lead writes no
  baseline, so a worker that leads later counts from then. Those frames count as shown as they were. The baseline
  settles frames only: a brief or question recorded before it still counts.
- **FR1a — Changed is judged by content.** A frame whose mtime moved past its last show is changed only if what he
  would see differs from what he was shown: the frame file and every picture, video or audio file it names beside it
  (each show records that hash). A re-copy of the same files, or a touch, is no change; a new picture under the same
  page is.
- **FR9 — Survives a restart; nothing expires.** Everything is read back from the ledger. No age limit closes anything.
- **FR10 — Lead lanes only.** A lane is a lead while it is a key of the liaison map. Briefs and questions to other lanes
  are not recorded; a lane that stops leading keeps its ledger lines, and they count again if it leads again.
- **FR11 — Cheap.** Counting reads the ledger (cached by size, read on from where it stopped) and one directory scan of
  the lane folder; never the turn log, never on the event loop.

## Acceptance

- A frame written to a lead lane after its baseline counts in `frames`; a `say --show` of it removes it; an edit after
  that counts it in `changed`; a `point --look` removes it again.
- A frame on the lane at the baseline never counts, until it is edited.
- A `_status.md`, a live frame and an archived frame never count.
- A brief into a lead lane counts in `briefs` and carries its id on the watch; a heard `say --answers b<n>` closes it;
  a heard `say --show` of a frame copied from its sender after the brief marks it `shown` and it stays counted; one
  copied before the brief does not mark it.
- A turn `"Is it done?"` to a lead lane counts in `questions`; a plain say leaves it; `say --answers t<id>` makes it
  pending on that clip, and its uncut played receipt closes it; a refused say with `--answers` changes nothing.
- A say with `--answers` held off-lane: the item is pending with the clip id. The clip retracted, dropped or cut by a
  barge: the item is open again. Played through: closed.
- A brief printed by a watch whose output nobody read is still unheard (the lost briefs case): only a heard
  `--answers` closes it. Replayed as it happened: a brief is queued
  to a lead lane; a background `watch --context` returns `context` in under a second, prints the brief with its id and
  acks it; the lead re-arms without reading that result, and the second watch does not redeliver it. The lead's next
  plain say (no `--answers`, no `--show`) carries `owed.briefs` = 1 with that brief's id and age in `oldest`, and
  `status --lane <lead>` lists it as open.
- The ledger holds no turn text.
- A brief to a worker lane and a question to a worker lane are not recorded.
- A say result from a lane with nothing owed has no `owed` key.
- Stop and start the server: the counts are the same.
- `describe` documents `--answers`, the `owed` block, the ledger and what counts.

## Out of scope

- Showing the queue on his page.
- Deciding what deserves showing, or reminding the lead on a clock.
- Closing anything by a model's reading of the clip text.
