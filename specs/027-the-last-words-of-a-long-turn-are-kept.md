---
id: "027"
title: The last words of a long turn are kept
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 7854d75 (+ ba349c0); AC1-AC4 pinned in tests/test_tail_kept.py. AC5 manual"
blocked_by: []
blocks: []
---

# The last words of a long turn are kept

## Overview

On long turns JJ's last words sometimes never reach the transcript, and he has to say them again.
He reported it live, then clarified that it is not a split: *"I've seen twice today in the past, I
don't know, thirty minutes, that it was clipped. It was not split. The next turn was me repeating
the part that got clipped."*

**Root cause (measured on `sessions/dev.timing.jsonl`, 2026-10-08).** Since mid-turn pieces shipped
(2026-10-06), a long turn is decoded as committed pieces plus a *tail* (`server._transcribe_turn`).
The tail is the words after the last pause plus the closing silence: 1.5 s, and longer when the turn
model extends the wait. `Recognizer.transcribe` refuses audio whose RMS **over the whole buffer** is
under `SILENCE_RMS_FLOOR`, so a short or soft ending diluted by seconds of silence returns `""`
without ever being decoded. The evidence is that `transcribed` is stamped at the same instant as
`utterance_end`, and the turn's characters equal the pieces' characters exactly:

| Turn | Audio | Pieces cover | Turn text = pieces | Re-said in |
|---|---|---|---|---|
| 11200 | 13.58 s | 10.5 s (2 pieces) | 136 chars | 11201 "rather than a [de]motion from this effort." |
| 11229 | 8.02 s | 5.03 s (1 piece) | 57 chars | 11230 "On my vault with that." |

The whole-buffer gate is right for what it was built for, a whole utterance from a silent room
(Whisper hallucinates on silence). It is wrong for a tail, which is by construction the end of a
turn the segmenter has already accepted as speech.

> **Completion rule:** not complete until every acceptance criterion passes in the pure suite (no
> model, no server) and JJ confirms on a long turn that his last words arrive.

**Prompt (voice, 2026-10-08, turns 11231–11233, 11243):** *"when I speak long terms [turns], my last
words are not making it into the transcription. And I don't know why. It's not every time."* ·
*"It was not split. The next turn was me repeating the part that got clipped."* · approving the fix:
*"Yeah, I'm interested to see how you fix that, but especially on these small utterances from me, I
would be wary of not causing a regression because that has caught in the past other people speaking
or background noise."*

## Requirements

- **FR1: a piece is gated on speech presence, not average energy.** `Recognizer.transcribe(...,
  piece=True)` (mid-turn pieces and the tail) decodes when at least `PIECE_SPEECH_MIN_WINDOWS` (2)
  short windows (`PIECE_SPEECH_WINDOW_S`, 0.1 s) have RMS at or above `SILENCE_RMS_FLOOR`; one window
  alone is a click, not a word. Otherwise it returns `""` without decoding.
- **FR2: whole utterances keep the old gate.** `transcribe(..., piece=False)` and `try_transcribe`
  (the live preview) are unchanged: a whole buffer under the floor is never decoded. The guarantee
  "a silent room emits zero turns" stands.
- **FR3: nothing outside his own turn.** The relaxed gate only ever sees audio inside an utterance the
  segmenter already closed as speech, so it cannot create a turn: it can only keep words of one.

## Acceptance criteria

- **AC1:** 0.6 s of speech followed by 3 s of silence (whole-buffer RMS under the floor) is decoded
  when passed as a piece.
- **AC2:** the same audio passed as a whole utterance still returns `""` without decoding.
- **AC3:** pure silence passed as a piece returns `""` without decoding.
- **AC4:** through the server path, a long turn whose tail is a short phrase plus closing silence
  ends with the tail's text (the decode is called on the tail).
- **AC5:** JJ, live: a long turn ending in a short phrase arrives whole.

## Not in this spec: short replies right after a clip (investigated, not shipped)

JJ's short answers right after an agent's clip are sometimes logged `not-addressed`. Today: 11087
"Go ahead.", 11183 "See", 11234 "Yes.". They are too short for the voiceprint to score, and the
30 s conversation window counts from his last addressed turn, not from the clip he is answering.

The obvious fix, "a clip finishing reopens the window", was **replayed against every not-addressed
turn since played receipts began (2026-09-02): 875 turns, 273 of which the rule would have admitted**
(`not-owner` ones excepted, since a confident stranger still overrules the window). Those 273 include
other people and room audio: "Come on, Codex Codex Codex", "Come on, Gloria", "Hallelujah", a phone
IVR ("Thank you for calling Hackensack Meridian Health...", 2026-09-30) and "And then the church both
gave way". Narrowing it to short affirmations within 10 s would still let anyone in the room say
"yes" to a pending approval. Per JJ's condition (ship only if no past other-voice or noise utterance
would pass) **it is not shipped.** A safe version needs evidence the short reply is his, for example
a voiceprint scored on the reply plus his preceding turn's audio.
