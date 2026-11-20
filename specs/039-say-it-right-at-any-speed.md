---
id: "039"
title: Say it right at any speed — spoken forms before synthesis, a time-stretch past the model's pace
status: done
blocked_by: []
blocks: []
---

# Say it right at any speed — spoken forms before synthesis, a time-stretch past the model's pace

## Overview

Voice track A of the 2026-10-09 research (Better Local Voice for Command Bridge - Research,
recommendation 1): no engine switch; fix the two concrete complaints on today's Kokoro voice.

**Measured first (kokoro, bm_daniel, Parakeet as the judge, the tokenizer's phonemes as the second
witness):**

- **Speed.** At 1.5 and 2.0 the first word of every test sentence was lost (0 of 4): "Atlas
  finished..." came back as "has finished...". 2.5 was silently clamped to 2.0 (identical audio). JJ
  hears every consonant at 1.25.
- **Acronyms.** espeak spells many (API, SQL, GPU) but reads others as words: `AWS` → "awz", `CLI` →
  "kly", `ASR` → "asser", `APK`, `CI` → "sigh". Spacing letters out ("A P I") turns the A into a schwa.
- **Numbers.** `$225` → "dollar 225" (at 2.0 the dollar vanished), `10/24` → "ten slash twenty four",
  `72°F` → "72 degrees F".

**Prompt (JJ, 2026-10-09, research interview):** *"...can pronounce stuff right ... and we can control
the speed, which is something we cannot currently do with this voice ... numbers properly and
[acronyms] whenever there are upper case letters together."* · *"I don't want longer synthesization
... I want something better. I don't want regressions."*

## Functional requirements

- **FR1 — Speed past the model.** The model never runs above `KOKORO_NATIVE_SPEED_MAX` (1.3). Faster
  speeds are a pitch-preserving WSOLA time-stretch of each piece (numpy, no new dependency), and each
  word's offset is divided by the same factor. Inter-piece pauses are not stretched (they are `--pause`).
  At or below 1.3 nothing is stretched, so his 1.2 is unchanged.
- **FR2 — Spoken forms.** Before synthesis: temperatures with a degree sign and scale, times, US
  month/day dates (only when they cannot be a fraction), dollar amounts (with k/M/B and cents), then
  runs of 2-6 capitals spelled as hyphen-joined letters (`A-W-S`; plural `P-R's`), except short English
  words and acronyms said as words (`SAID_AS_WORDS`) and 4+ letter runs that contain a vowel. A WFST
  normaliser was not needed. misaki is not installed here (kokoro-onnx phonemizes with espeak), so the
  lexicon is text-level.
- **FR3 — Said out loud.** `status`/`doctor`/`describe` say when a speed is a stretch, not a clamp.

## Acceptance criteria (all verified 2026-10-09)

- **AC1** `tests/test_spoken_forms.py` and `tests/test_speed_stretch.py` were red on every symptom
  before the change (29 and 9 failures) and are green after; counter-cases pass throughout.
- **AC2** No latency at his speed: first chunk on an unchanged reply, alternating old/new processes,
  15 runs each: before 105/93/98 ms, after 95/98/97 ms. Above 1.3, about +20 ms (the model renders at
  1.3 instead of 2.0); the stretch itself costs ~1 ms per piece and the text pass ~21 µs per reply.
- **AC3** Intelligibility (Parakeet WER, first words kept, 4 sentences): before 1.5 = 14%, 0/4;
  2.0 = 17%, 0/4. After 1.5 = 5%, 4/4; 2.0 = 5%, 4/4; 2.5 = 8.5%, 4/4; 3.0 = 37%, 1/4. **Maximum usable
  speed: 2.5** (= SPEED_MAX, unchanged).
- **AC4** Word timings against Parakeet's token timestamps on the same clip: median offset 37 / −13 /
  2 ms and median deviation 60 / 30 / 56 ms at 1.2 / 2.0 / 2.5 — the stretched schedule lands as well as
  the native one.
- **AC5** `scripts/speechcheck.py run`: 14 pass, 1 fail (AC5 of spec 008, the un-normalised negative
  arm, now hears "02.6" rather than "026"); the same check fails identically on the pre-change code.
- **AC6 (JJ)** He listens to the samples in `D:\demo\voice-039` and judges them.
