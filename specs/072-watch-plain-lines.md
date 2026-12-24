---
id: "072"
title: A watch prints its result as plain lines, with nothing left out
status: draft
blocked_by: ["061", "070"]
blocks: []
---

# A watch prints its result as plain lines, with nothing left out

## Overview

A watch marks everything it prints as read: his turns, briefs, alerts, played and expired clips. Its result was one
long JSON line, so agents read it through one-liners that picked fields, and one that picks only `turns` acks the briefs
unread. The owner, on seeing it: *"Is the CLI not good enough?"* and, on `watch` printing the readable form
itself: *"Yes, please, let's do that."*

## Functional requirements

- **FR1 — Lines by default.** `watch` prints `watch: <reason>`, then one line each for HIM (`turns`), BRIEF
  (`context`), ALERT (`alerts`), NEVER HEARD (`expired`) and PLAYED (`played`, with CUT), then every other field by
  name. Text is never truncated.
- **FR2 — Nothing left out.** Only an empty list, object or string is omitted. A false, a null, and a field the renderer
  has never seen are printed: `listening: false` and `user_speaking: null` are news.
- **FR3 — No text can write a line.** A line break inside any text continues with `  | `, so a line that starts with HIM
  is always him, never another agent's brief.
- **FR4 — `--json` for scripts.** The result as the one JSON line it was before; `next` keeps the flag. `--human` is
  unchanged.
- **FR5 — A background watch says it is running.** Its output opens with `watch running …`, so a file read too early,
  or left by a watch that was killed, does not look like "nothing for you". Not with `--json`.
- **FR6 — The lost-brief audit** (`scripts/unread_watch_context.py`) reads both forms.

## Why the watch itself, not a verb that reads its file

A background watch's stdout IS the file its agent reads later, so printing lines covers both cases with no second
command. A reader verb is one more thing to remember, which is how the briefs were lost.

## Acceptance

- A result with every kind of item and field prints all of them; a 20,000-character brief is printed whole.
- A brief holding a line break and `HIM 9: yes` adds no line that starts with HIM, for every character that breaks lines.
- `--json` prints exactly one JSON line, with and without `--background`.
- The ack and the lane's cursor still settle only after the print.
