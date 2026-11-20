---
id: "064"
title: Mute and unmute by voice, and from the CLI, with muted still keeping nothing
status: done
blocked_by: []
blocks: []
---

# Mute and unmute by voice, and from the CLI, with muted still keeping nothing

## Overview

JJ, 2026-10-28 16:53-16:54: *"I would like to be able to mute you and unmute you by talking. I would like
to say 'hey Magnus, mute' or 'hey Magnus, unmute', and I would like you to have control of the mute ...
And then I would like the CLI to allow you to mute or unmute."* 16:55, on the design: *"the only thing
you have to listen for while muted is hey Magnus unmute."*

**The tension.** 7eb12c1 (the same day) made the server drop every frame while muted, because his side
conversations were transcribed while his UI showed muted. "Hey Magnus, unmute" means something must still
hear him while muted. Resolved by listening **only for that phrase**, on a path that keeps nothing:

## Functional requirements

- **FR1 — While muted, one listener and nothing else.** Muted audio goes to a separate segmenter
  (`state.mute_buffer`). It never reaches the WAV failsafe, the turn segmenter, partials, the kept
  empty-transcript audio or the turn log. When a muted utterance ends:
  - **over `MUTE_CMD_MAX_S` (5 s; 3.5 s until JJ agreed to 5 on 2026-11-14), it is dropped without the recogniser running**, so a side
    conversation is never recognised at all;
  - otherwise it is recognised in memory and matched against the **whole** phrase `hey <lane> unmute`
    (`voice_mute.unmute_target`: a lane or the wake name, a dictation near-miss on the name, and "un
    mute", "un-mute" or "on mute"). A match unmutes; anything else is discarded on the spot.

  What "never transcribed" means in practice, stated plainly: a short muted utterance IS passed
  through the local speech model, in memory. Nothing it hears leaves that function unless it is the
  exact phrase.
- **FR2 — "Hey <lane>, mute" while unmuted is a command, not a turn**, matched as the whole utterance,
  so "can you mute the tv" is still a turn.
- **FR3 — The command event is the only record:** a `voice_mute` or `cli_mute` timing stamp
  `{muted, lane}`, never what was said around it.
- **FR4 — `command-bridge mute` / `unmute [--lane X]`** (`POST /mute`) print `{muted, previous}`.
  Muting is refused while he is mid-utterance (`he_is_speaking`); what he already said is flushed,
  as the page's own mute does.
- **FR5 — Every page and the app take the mute from the server.** The page adopts the `muted`
  broadcast without echoing it back (a page that answers a broadcast makes a loop).
- **FR6 — To make the unmute hearable, a muted page and app 0.9.2 keep sending audio.** They send no
  level and no speaking signal, so nothing on screen or in a reply hold claims he is talking. A closed
  channel still sends nothing. This replaces the client-side "mute = send nothing" with the server's
  enforcement in FR1, which is the trade he chose.

## Acceptance criteria (`tests/test_voice_mute.py`)

- **AC1** The matcher: the phrases match with punctuation and dictation variants; a sentence containing
  one does not, nor "hey bob unmute", nor "unmute" alone, and "mute" never matches "unmute".
- **AC2** A 6 s muted side conversation: the recogniser runs zero times; no turn, no partial, no WAV,
  no kept audio; still muted.
- **AC3** A short muted remark: recognised once, discarded, nothing kept.
- **AC4** "Hey Magnus, unmute." while muted unmutes, broadcasts `muted: false`, is no turn, and the
  phrase is not in the WAV.
- **AC5** "Hey Magnus, mute." while unmuted mutes, broadcasts, and is no turn; other speech is still a turn.
- **AC6** `mute` / `unmute` round-trip against a real `serve` and `/status` agrees; an open page adopts
  each and never echoes a stale value back. The adoption half fails without the page change.
- `tests/test_mute_is_enforced.py` still passes: muted audio never reaches the turn segmenter or the log.

## Added the same day (magnus, 17:10)

- **"hey <lane>, listen"** is his second unmute phrase (JJ, 16:55). `<lane>` is any lane or the wake
  name: mute is session-wide, so "hey vela, unmute" unmutes him too, and the name only records who he
  said it to.
- **Only his voice unmutes him.** When the voiceprint embedder is available, a matched phrase unmutes
  only if the speaker matches the owner at `voiceprint.AUTO_THRESHOLD`, the same gate turns use; a
  refusal is stamped `voice_unmute_refused`. With no voiceprint, the phrase alone does it, or he could
  never unmute by voice. Tested with a stranger, a weak match, and him (the stranger cases fail
  without the gate).

## Not covered

- **The app needs 0.9.2 installed** for the phone to be unmutable by voice; 0.9.1 still sends nothing
  while muted (it is still muted correctly, just not by voice).
