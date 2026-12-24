---
id: "073"
title: Every result says what time it is, and each turn of his says when he spoke
status: draft
blocked_by: ["061", "072"]
blocks: []
---

# Every result says what time it is, and each turn of his says when he spoke

## Overview

An agent has no clock. It can't tell a two-second command from a two-minute one, or a turn he just said from one that
waited. The owner: *"i'd like CB to include the current time in their outputs in a very short way and maybe some
measurement of time of when I started speaking"*.

## Functional requirements

- **FR1: the time on every result.** `now`, local `HH:MM:SS`, stamped once where results are printed, after the
  verdict and before the prose. A watch prints it on its first line. A result that already has a `now` keeps it.
- **FR2: when he spoke.** A spoken turn carries `spoken`: `08:00:00 for 20s, ended 2s ago`, counted at the print.
- **FR3: measured, not derived.** The start and length come from the audio at the close. `at` can't give them: it is
  when the turn was logged, after the closing silence and the transcription.
- **FR4: never guessed.** A typed or drawn turn, and one logged by an older server, has no `spoken`.
- **FR5: a joined turn** runs from his first word to his last.

## Not covered

`serve`'s own banner lines, the "watch running" line (it has its own time), and errors printed before a command runs.

## Acceptance

- Speech after a quiet run-up, closed by silence, by a flush and on his voice: start, length and end within 0.15 s.
- A transcription slower than a second moves `at`, never `spoken`.
- The cost: 17 characters on a JSON result, 16 on a watch's first line, about 40 on a turn.
