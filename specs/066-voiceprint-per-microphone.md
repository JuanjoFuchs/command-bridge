# 066 · A voiceprint per microphone

**Status:** spec, not built (2026-10-30, vela).

## Why

JJ, 2026-10-30 09:11 (via magnus): *"I think we need to have multiple voice recognition files for me, depending on what microphone I'm using. We should have one for the phone, one for my HyperX SoloCast, and one for the headset."*

Today the gallery holds **one centroid per speaker**. Every wake-confirmed turn merges into it (`server._emit` → `voiceprint.enroll`), whatever microphone it came from. Scores differ a lot by mic: on 2026-09-14 the headset scored 0.534 and the open SoloCast near 0 while a clip played. A centroid averaged across three channels fits none of them well, and a hard channel can drag it away from the others.

## What

- **FR1 · Profiles.** A speaker's gallery record holds named profiles, each a centroid with its count: `{"profiles": {"phone": …, "solocast": …, "headset": …}}`. An existing single centroid loads as a profile named `all`, and stays until `forget`. Only embeddings are stored, never audio, as today.
- **FR2 · Which microphone.** The page's `hello` already reports `mic.device`, the browser's device label. A small config table maps label substrings to profile names (`COMMAND_BRIDGE_VOICE_PROFILES`, e.g. `SoloCast=solocast,Headset=headset`). The app's native client, and any `hello` from a phone, is `phone`. An unmapped label is the profile `other`, so nothing fails on a new mic. The active profile is recorded per socket, not per session, because the phone and the laptop can both be connected. The utterance is tagged with the profile of the socket whose frames fed it.
- **FR3 · Matching is the best of all profiles.** `match` scores the embedding against every profile of every speaker and takes the highest. It doesn't need to know the device, so a wrong label can't lock him out. The result reports which profile won, for the timing log.
- **FR4 · Learning goes to the active profile.** A wake-confirmed turn enrolls only into the profile of the microphone it came from, so the channels stop blending.
- **FR5 · Bootstrapping.** Audio isn't kept, so past turns can't be replayed for enrolment. Each profile fills from live wake-confirmed turns. `voiceprint --enroll-profile <name> <wav>` seeds one from a recording, using the existing `enroll_from_wav`. Until a profile has `VOICE_PROFILE_MIN` (10) samples it can't grant attention by itself, so one noisy turn can't become a print; the `all` centroid still can.
- **FR6 · Visible.** `command-bridge voiceprint` lists each speaker's profiles with counts and last update. `status` carries the active profile per client. The timing log's scored stage carries `profile` and `similarity`.
- **FR7 · Additive, as ever.** A match can grant attention and never withhold it (`should_address`). Barge-in matches the same way.

## Acceptance

- `tests/test_voiceprint_profiles.py`:
  - an old gallery loads as profile `all`;
  - a turn on the headset enrolls only `headset`;
  - `match` returns the best profile across all of them;
  - a profile under the minimum doesn't grant;
  - an unmapped label goes to `other`;
  - two sockets keep separate active profiles.
- Live: after a day's use each of his three mics has its own count, and `timing` shows his turns scoring higher on their own profile than on `all`.

## Open for JJ

Should the enrolment be passive only (FR5), or does he want a 30-second "read this aloud" pass per microphone? Passive costs him nothing and fills within a day of normal use; a spoken pass is sharper on day one. Passive is the default here.

## Out of scope

Per-room profiles, per-noise profiles, and any change to the wake phrase. `voice-tunnel` stays frozen.
