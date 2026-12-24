"""command_bridge.config — every tunable in one place, each with the reason it has that value.

Config-as-data (AGENTS.md convention 5): a number scattered in code is a number nobody dares
change. A number here with its rationale is one an operator can reason about.

STDLIB ONLY — imported by everything, including the pure-logic modules under test.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import sys

# ------------------------------------------------------------------ repo root

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
"""Absolute path to the directory containing the package, derived from THIS FILE, never the cwd.

An agent invokes `command-bridge` from wherever its own turn happens to be standing, so any default
resolved against `os.getcwd()` would scatter turn logs and settings across whatever directories
the caller passed through — the exact class of bug that makes a tool "work on my machine" and
nowhere else.

In a source checkout this IS the repo root. **After `pip install` it is `site-packages`**, which
is why nothing may hang off it unconditionally — see `_in_source_checkout`."""


def _in_source_checkout() -> bool:
    """Is this running from a git checkout, or from an installed package?

    **This distinction is the whole reason the tool is installable.** Every runtime path used to
    hang off ROOT — `<root>/.env`, `<root>/sessions`, `<root>/models`. That is correct in a
    checkout and actively wrong once installed, where ROOT is `site-packages`: turn logs and a
    600 MB ASR model would be written into the interpreter's library directory, to be silently
    destroyed by the next `pip install --upgrade` and to fail outright wherever site-packages is
    read-only (a system Python, a container, any managed environment).

    `pyproject.toml` is the marker because it sits beside the package in a checkout and is never
    installed to the site-packages root. `.git` alone would miss an sdist or a zip download.
    """
    # A checkout cannot stop being one while the process runs, so a yes is remembered per ROOT: this
    # is asked on every /status (spec 056). A no is asked again, which is cheap and stays correct.
    if ROOT in _CHECKOUT_ROOTS:
        return True
    yes = (os.path.isfile(os.path.join(ROOT, "pyproject.toml"))
           or os.path.isdir(os.path.join(ROOT, ".git")))
    if yes:
        _CHECKOUT_ROOTS.add(ROOT)
    return yes


_CHECKOUT_ROOTS: set[str] = set()


def _user_dir(kind: str) -> str:
    """Per-user directory for `kind` ("config" or "data"), following each platform's convention.

    Conventions rather than one invented location, because these are directories a person has to
    find later — to read a transcript, to delete a voiceprint, to back something up. A tool that
    invents its own home makes every one of those a support question.

        Windows   %LOCALAPPDATA%\\command-bridge        (Local, not Roaming: models are large and
                                                       must not follow a roaming profile onto a
                                                       network share)
        macOS     ~/Library/Application Support/command-bridge
        Linux     $XDG_CONFIG_HOME | $XDG_DATA_HOME, else ~/.config | ~/.local/share
    """
    home = os.path.expanduser("~")
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    elif sys.platform == "darwin":
        base = os.path.join(home, "Library", "Application Support")
    elif kind == "config":
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    return os.path.join(base, "command-bridge")


def _default_path(name: str, kind: str = "data") -> str:
    """`<repo>/<name>` in a checkout, `<user dir>/<name>` once installed.

    A checkout keeps its state local so a dev run leaves nothing behind in $HOME and two working
    trees cannot fight over one turn log — the original rationale, still true. An installed copy
    has no repo to be local to.
    """
    base = ROOT if _in_source_checkout() else _user_dir(kind)
    return os.path.join(base, name)


# ---------------------------------------------------- settings back-compat

_PREFIX = "COMMAND_BRIDGE_"
_LEGACY_PREFIX = "VOICE_TUNNEL_"
_warned_legacy: set = set()


def _resolve_env(name: str) -> str | None:
    """Read an env var under the COMMAND_BRIDGE_ prefix, falling back to the legacy
    VOICE_TUNNEL_ name so a `.env` written before the rename keeps working (spec 001 FR4).
    The fallback warns ONCE per variable on stderr, so a live operator learns the new name
    without a per-read flood. This is the single resolver both `_env` and `_int_env` call, so
    no call site learns both prefixes (TC2)."""
    val = os.environ.get(name)
    if val is None and name.startswith(_PREFIX):
        legacy = _LEGACY_PREFIX + name[len(_PREFIX):]
        val = os.environ.get(legacy)
        if val is not None and legacy not in _warned_legacy:
            _warned_legacy.add(legacy)
            print(f"[command-bridge] {legacy} is deprecated; use {name}", file=sys.stderr)
    return val


def _int_env(name: str, default: int) -> int:
    """An int tunable overridable at runtime, so pacing can be tuned by feel in a live session
    instead of requiring a code edit and a restart of the conversation."""
    raw = (_resolve_env(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


# ---------------------------------------------------------------- audio format

TARGET_SR = 16000
"""ASR sample rate. Whisper resamples internally anyway; doing it once on ingest keeps the
hot path allocation-free."""

CLIENT_FRAME_MS = 40
"""How much audio the browser batches per WebSocket message. 40 ms balances two failure modes:
smaller floods the socket with per-message overhead, larger adds latency to wake detection."""

# ------------------------------------------------------------------ silence/VAD

SILENCE_RMS_FLOOR = 0.005
"""~-46 dBFS on float32 in [-1,1]. Buffers quieter than this are never sent to Whisper at all.
This is a hard guarantee, not an optimization: Whisper hallucinates confident text on silence
("you", "Thank you.") and an energy gate is the only thing that makes a silent room produce
zero turns (AC-1)."""

PIECE_SPEECH_WINDOW_S = 0.1
"""Window for the speech-presence gate on a PIECE of a turn (spec 027): a piece is decoded when
PIECE_SPEECH_MIN_WINDOWS windows this long reach SILENCE_RMS_FLOOR. Whole-buffer averaging dropped a turn's last words,
because the tail is those words plus 1.5 s or more of closing silence. 100 ms is about a syllable:
short enough that two soft words count."""

PIECE_SPEECH_MIN_WINDOWS = 2
"""How many PIECE_SPEECH_WINDOW_S windows must reach the floor (spec 027). One loud click lands in a
single window and its RMS there clears 0.005 easily; any spoken word spans at least two."""

NOISE_MARGIN = 3.0
"""How far above the measured room noise a window must be to count as speech.

A FIXED silence threshold assumes a quiet room, and the owner's is not one. Live, 2026-07-31, with the
air conditioning running, its white noise sat above SILENCE_RMS_FLOOR, so trailing silence never
accumulated, the utterance never ended, and he had to MUTE HIS MICROPHONE to get a turn to close
— "I had finished speaking a while ago and I had to mute the microphone for you to pick up what
I said and not pick up the white noise".

So the floor is measured, not assumed: a window counts as speech only above
`max(SILENCE_RMS_FLOOR, noise_floor * NOISE_MARGIN)`. 3x is roughly 10 dB over ambient, which
separates speech from a fan or an AC while staying reachable by a quiet voice."""

NOISE_WINDOW_S = 8.0
NOISE_PERCENTILE = 20
"""The noise floor is the Nth percentile of the last NOISE_WINDOW_S of frame energies.

**A min-tracker was tried first and failed in the room.** It snapped DOWN to the quietest window
ever seen, so after one near-silent moment the AC sat ~24x above the latched floor and read as
speech indefinitely; the upward creep recovered under 2x per minute. Live, 2026-07-31:
"I finished speaking a while ago on this new turn, and the white noise kept running, and you
didn't recognize the stop" — a 63.7 second turn that only closed when he muted.

A rolling percentile has no memory of a moment that will never recur. Over 8 seconds there are
always inter-word gaps even in continuous speech, so the 20th percentile lands on the room rather
than on the voice — and when the AC switches on, the estimate follows within seconds."""

END_OF_UTTERANCE_MS = _int_env("COMMAND_BRIDGE_END_OF_UTTERANCE_MS", 1500)
"""Silence that ends a turn. Override live with COMMAND_BRIDGE_END_OF_UTTERANCE_MS.

Raised 1000 -> 1500 after this, live 2026-07-31: "whenever I haven't finished speaking, it ends my
turn and you start processing and you might interrupt me." He thinks in pauses, and a threshold
tuned for clipped dictation fragments a person who is composing a thought out loud.

The cost is 0.5 s added to every reply. That is the right trade here — being cut off mid-thought
ruins the exchange, while half a second of extra pause is merely slower. Earlier history:

at 700 ms a single continuous thought
**fragmented into five separate turns** — Live, 2026-07-29: "...I don't like the voice much.
Um I like um" / "Voices that have a lower register." / "And do I need to say every time?" —
because filler-and-pause is normal speech, not the end of a sentence.

Nothing was lost (every fragment reached the log, which is the cursor contract working), but
fragmentation is still a real cost: it hands the agent four partial thoughts to reassemble
instead of one, and an agent that answers the first fragment answers the wrong question.

The latency that actually mattered was never this — Parakeet cut transcription from 2.64 s to
0.23 s. This pause buys the speaker room to think, which is what the whole exchange depends on."""

# ------------------------------------------------------- learned turn detection
#
# The constant above is a PERMANENT COMPROMISE and this is the escape from it. 1500 ms is short
# enough to still cut off someone composing out loud and long enough to make every short question
# wait — and no single number fixes both, because the right wait depends on whether the sentence
# SOUNDED finished. Smart Turn v3.2 answers that from prosody, at the boundary the segmenter
# already has. See specs/004-turn-detection.md and command_bridge/turndetect.py.
#
# Defaults are HuggingFace's production values, adopted rather than re-derived: they ship this
# model on by default in speech-to-speech, which runs on thousands of Reachy Mini robots. Taking
# somebody's tuned numbers is cheaper than rediscovering them and easier to compare against.

TURN_DETECT = True
"""Use the model when it is installed. Set COMMAND_BRIDGE_TURN_DETECT=0 to force the plain timer —
worth having as an A/B, since a silent fall back to the timer and a deliberate one look identical
from the outside."""

TURN_THRESHOLD = 0.5
"""Probability at or above which the utterance counts as finished. HuggingFace's default.

**KEPT AT 0.5 ON PURPOSE, against the obvious proposal to raise it.** The project node called this
"the cheap lever" for the 2026-08-17 truncation, and the measurement says it is not a lever at all:
re-running the model over the aligned audio of that session, the five truncated utterances scored
0.480 / 0.869 / 0.965 / 0.969 / 0.977 — a **median of 0.965, ABOVE the 0.931 median of the early
exits that were correct**. Raising the bar therefore removes good closes faster than bad ones:
0.98 drops four of five truncations while keeping 3 of 48 early exits, and 0.985 keeps none, which
is disabling the early exit while pretending to tune it.

The model is not hesitant and wrong at the boundary; it is CONFIDENT and wrong, and confidence does
not rank truncation. `TURN_MIN_SILENCE_MS` is the number that moved. Settable as
COMMAND_BRIDGE_TURN_THRESHOLD so the finding can be re-tested rather than re-argued. Full numbers in
specs/005-one-wait-gated-on-speech.md."""

TURN_MAX_WAIT_MS = 1500
"""How much longer than the normal timeout the model may hold a turn open.

Bounded because the failure mode of an unbounded extension is the worst one available: a turn
that never closes is a tunnel that never answers. HF use 2000 ms measured from the boundary; this
is 1500 ms measured from END_OF_UTTERANCE_MS, so the total ceiling is 3.0 s — comfortably past
where a real thought resumes and well short of feeling broken."""

TURN_HOLD_WORDS = frozenset({"um", "uh", "and", "the", "to", "of", "a", "or", "but", "so", "because"})
"""Words a thought does not end on. When the latest preview of the turn in flight ends on one, the EARLY exit is not
taken however confident the turn model is: the turn goes on exactly as if that early ask had said "not finished".
It reaches the normal end silence, where the model is asked again as for every turn the early ask did not close, and
a "not finished" there may hold it up to TURN_MAX_WAIT_MS more, as today. Never longer than today's longest turn.

A lone "So" cannot hold: the recognizer's hallucination list blanks a preview that is only "so", so there is no
preview to read. A lone "Um" can.

Why: most of his turns are closed by the early exit after 0.8 to 1.5 s of quiet, and the turns he had to repeat were
closed mid-thought ("On number five", then the whole sentence again). A pause after "and" or "um" is him thinking,
which the words heard so far can say without a model. Fillers and joining words only: a list that grows into nouns
would hold turns that did end."""

TURN_INCOMPLETE_DELAY_MS = 600
"""Extra silence required before asking again, after the model says 'not finished'. HF's default.

Re-asking every audio chunk would run the model dozens of times per pause for an answer that
cannot change that fast."""

TURN_MIN_SILENCE_MS = 1200
"""The floor below which NO amount of confidence closes a turn early.

**RAISED 800 -> 1200 AS A TRIAL HE APPROVED (option 3 on the early-closes frame).** Most of his turns
were closed by the early exit after 0.8 to 1.5 s of quiet, and the turns he had to repeat were closed mid-thought.
Cost: up to 0.4 s more wait on most turns. With asks 600 ms apart (TURN_INCOMPLETE_DELAY_MS) the early exit can still
fire once, between 1.2 s and the 1.5 s end silence, and only at an utterance's FIRST pause: the ask-rate limiter
(`_last_asked_silence`) is not reset when he speaks again, so a later pause gets no early ask before 1.8 s, past the
end silence. Left as it is on purpose: it errs toward waiting, and changing it during the trial would make the
trial measure two things. Read the trial's numbers knowing it. Measured before and after by scripts/turn_closes.py (mid-thought
closes per day, and the wait from his last speech to the close); the trial is judged on those numbers. The history
below is the 800 it replaces.

This is the guard on the half of the feature that carries the risk. Ending early on a confident
'complete' is where most of the latency win is — and it is also exactly the failure that raising
1000 -> 1500 was meant to fix.

**RAISED 400 -> 800 FROM A MEASUREMENT, 2026-08-17**, after the first live truncation was reported:
*"I was still speaking and the transcription started and finished and it did not catch the last
sentence of what I was saying."* Over 56 aligned turns from that session, ALL FIVE truncated
utterances closed at a measured trailing silence of **0.44-0.48 s** — the first check this floor
permitted. Nothing else closed there by accident: the early-exit population is bimodal at ~0.46 s
and ~1.04 s, which is this floor and then TURN_INCOMPLETE_DELAY_MS, i.e. the rate limiter's own
shape.

**800 is the middle of a plateau, not an edge.** 600, 700, 800 and 900 ms all keep the same 12 of
48 early exits and admit none of the truncations; 1200 ms removes the early exit entirely. A value
picked at 600 would sit 120 ms from the worst observed failure, so the centre is chosen instead.

Cost: the 36 early exits below the new floor wait about 1.05 s longer. That is bought back several
times over by spec 005 deleting a collapsing wait ladder that cost up to 10.5 s per exchange.

**What it cannot do**, stated so nobody re-derives it: a floor only protects pauses SHORTER than
itself. Of the five truncations his real pauses were 0.64, 0.80, 0.98, 1.14 and 2.00 s, so this
rescues the shortest. The other four are not segmenter defects — a one-second pause is a genuine
end of utterance — they are one thought arriving as several turns, which is the waiting layer's
job. Override with COMMAND_BRIDGE_TURN_MIN_SILENCE_MS."""

UNREAD_ON_SAY_MAX = 20
"""How many unread turns `say` hands back when it REFUSES, newest kept.

Bounded because this rides on the reply path: an agent that was away while he kept talking must
not be handed an hour of log inside a `say` response, where it would crowd out the refusal's own
fields at the moment the agent is least able to spend the tokens. Twenty is far more than any
single thought this tunnel has recorded — the worst measured was three turns — and small enough to
stay a footnote. Nothing is lost by truncating: the cursor is NOT advanced, so the next `watch`
returns them all again, and the whole log is one `command-bridge turns` away."""

UNREAD_REFUSAL_CODE = "unread_turns"
"""The stable slug on the payload `say` returns when it refuses to speak over an unread turn.

HERE, RATHER THAN IN EITHER MODULE THAT USES IT, because the server WRITES it and the CLI BRANCHES
on it, and a protocol string written down in two places is a protocol string that eventually
differs in one. This file already carries the sibling bound above for the same reason; elsewhere
in this package a constant existed only because one prefix had been typed twice and the two copies
disagreed about whether a microphone was exposed.

`unread_turns`, not `error` or `busy`: convention 8 says an agent branches on the code, and the
code has to name the CONDITION so the branch can be written before the condition is ever hit."""

SAY_REFUSE_PHONE_NUMBERS = True
"""Whether `say` refuses a phone-shaped number as it refuses an ID number (`speaks_id_number`, spoken_ids.py).
Phone numbers go on the frame too, the lead ruled; one line switches it."""

FRAME_REFUSAL_CODE = "frame_not_landing"
"""The slug `say` returns when it refuses because the frame it is about will not land on his screen:
failed to render, text below `CANVAS_READABLE_PX` at the zoom `look` lands on, or a diagram the page
never confirmed drawing. JJ: *"I think we should fix the tooling so that your say is
refused if your frame doesn't render."* The CLI writes and branches on it; here beside its siblings."""

SPEAKING_REFUSAL_CODE = "user_speaking"
"""The slug `say` returns when it refuses because he is speaking to that lane RIGHT NOW (spec 028
FR1). The sibling of `UNREAD_REFUSAL_CODE`: that one covers a turn he finished and nobody read, this
one the turn he has not finished yet. Together they are what lets an agent reply with ONE call —
JJ: *"I think just the say command can reject immediately if I'm still speaking."*"""

NEXT_WHY_RESEND_S = 6 * 3600.0
"""How long a `next_why` rationale stays "already sent" for one session, lane and branch (spec 061
FR3). The rationale goes out once, then `next` is the bare command. A session outlives the agent on a
lane — `main` runs for weeks and a lane is re-staffed after every compaction — so after this long the
rationale is due again for whoever is on the lane now. Six hours: about one working stretch."""

UNSPOKEN_MAX = 20
"""At most this many refused `say`s are kept per lane for the next watch's `unspoken` (spec 061 FR2).
Enough to show a refusal loop; bounded so an agent that never watches cannot grow the state file."""

BRIEF_FAILED_WINDOW_S = 60.0
"""How long a FAILED `brief` holds every `say` on its sender's lane (2026-11-03). An agent relays his
words with a brief and then says "I've told them" in the same batch, before it has read the brief's
exit code; a minute covers that batch, and a successful brief clears it sooner."""

BRIEF_FAILED_HEAD_CHARS = 60
"""How much of a failed brief's message the `brief_failed` refusal quotes, so the agent knows WHICH
brief it is without the whole relay echoed back."""

STDIN_WAIT_S = 2.0
"""`brief`/`say` with NO message read it from stdin, but only for this long. An agent's shell can hand
over a stdin that is open and never written, and a voice command must never hang on it; `-` (asked
for explicitly) waits as long as the pipe takes."""

LANE_COLOR_MIN_DE = 15.0
"""How far apart (CIE76 ΔE) two lane colours must be to read as different agents (spec 029 FR6/FR7).

Measured 2026-10-08 on the roster: phoenix `#e0a03a` against sirius `#c9a227` is ΔE 12.7, and side by
side on his strip they read as one amber; the closest pairs he did tell apart sit around 25-30. An
assigned hue is chosen to clear every roster and assigned hue by at least this; a registered pair
closer than this is reported in `color_clashes`.

WHY 15, NOT 25 (magnus, 2026-11-13 15:52:42, on vela's recommendation): with 29 agents on the roster, 13
pairs sat under 25, and clearing all of them took 8 re-colours into harsh saturated hues (pure blue, pure
red), and still left orion/vela, two leads, at 22.5. The confusions that matter are the ones under 15
(on the live roster, phoenix/altair at 10.2 and sirius/alcor at 10.4: near-identical ambers); between 15
and 25 the pairs are close but tellable. So the
floor is 15: only the 4 lanes under it are re-coloured (hubble, altair, alcor, antares), every lead and the
palette's softness are kept, and a new hue still has to clear 15 against every roster colour."""

SPEAK_HOLD_MAX_S = 120.0
"""How long a finished live-lane clip may wait for him to stop talking (spec 028 FR3).

It was 15 s, written as *"so a stuck VAD can never silence the agent permanently"* — and a long turn
from him is not a stuck VAD. Measured 10-05 → 10-08: five of seven clips held for his speech were
released at exactly 15.1 s while he was still talking, and his voice cut each one within 1.4 s. Two
minutes is longer than any turn he has given and still bounds a genuinely stuck segmenter. And at the
cap the clip is DROPPED, not played: playing into him is the failure, so reaching the cap while he is
still talking can only ever end in silence plus a notice to the agent."""

BARGE_OPEN_MAX_QUIET_S = 20.0
"""How long a barge may hold replies with NO speech from him before it is taken as stuck (magnus, 2026-11-17 18:49).

A barge holds the live lane's replies, new ones included, until his turn closes, because it can fire before the speech
detector opens and a reply would otherwise play over him. If no turn and no quiet end ever closes it, it would hold
replies until SPEAK_HOLD_MAX_S drops them. So after this long with no speech from him (counted from the later of the
barge and his last detected speech, so a long turn never trips it) the flag is cleared, stamped
`barge_open_expired`, and the reply plays. Well under SPEAK_HOLD_MAX_S, so a stuck flag can never end in a drop."""


def barge_in_enabled() -> bool:
    raw = _env("COMMAND_BRIDGE_BARGE_IN")
    if raw:
        return raw not in ("0", "false", "no", "off")
    return BARGE_IN


def barge_in_threshold() -> float:
    try:
        return float(_env("COMMAND_BRIDGE_BARGE_IN_THRESHOLD") or BARGE_IN_THRESHOLD)
    except ValueError:
        return BARGE_IN_THRESHOLD


def voice_check_enabled() -> bool:
    raw = _env("COMMAND_BRIDGE_VOICE_CHECK")
    if raw is not None and raw != "":
        return raw not in ("0", "false", "no", "off")
    return VOICE_CHECK


def voice_close_enabled() -> bool:
    raw = _env("COMMAND_BRIDGE_VOICE_CLOSE")
    if raw is not None and raw != "":
        return raw not in ("0", "false", "no", "off")
    return VOICE_CLOSE


def turn_detect_enabled() -> bool:
    raw = _env("COMMAND_BRIDGE_TURN_DETECT")
    if raw:
        return raw not in ("0", "false", "no", "off")
    return TURN_DETECT


def turn_threshold() -> float:
    try:
        return min(1.0, max(0.0, float(_env("COMMAND_BRIDGE_TURN_THRESHOLD") or TURN_THRESHOLD)))
    except ValueError:
        return TURN_THRESHOLD


def turn_min_silence_ms() -> int:
    """`TURN_MIN_SILENCE_MS` with its env override applied. ONE reader, so one behaviour.

    Read through a function rather than as a bare constant because it is the number that decides
    whether he gets cut off, and the whole point of raising it from a measurement is that the next
    measurement can move it again without a release. Floored at zero rather than validated: a
    negative floor would silently re-enable the behaviour this exists to stop.
    """
    try:
        return max(0, int(float(_env("COMMAND_BRIDGE_TURN_MIN_SILENCE_MS") or TURN_MIN_SILENCE_MS)))
    except ValueError:
        return TURN_MIN_SILENCE_MS


def turn_threads() -> int:
    """Measured, not guessed, on this machine over a 4 s utterance:

        intra_op=1   212 ms      <- the value this shipped with before measuring
        intra_op=2   196 ms
        intra_op=4   133 ms      <- default
        intra_op=8   156 ms      <- worse; contention beats parallelism past here

    Four rather than "all of them" because this runs at a boundary while transcription may be
    starting on the same machine, and 8 was slower anyway. The intuition that fewer threads would
    be politer cost 79 ms per turn until it was actually measured."""
    try:
        return max(1, int(_env("COMMAND_BRIDGE_TURN_THREADS", "4")))
    except ValueError:
        return 4


# ----------------------------------------------------------------- barge-in
#
# Reported 2026-08-06: "barge in but only for my voice." The constraint is the feature — a tunnel that
# stops talking whenever the room makes a noise is worse than one that cannot be interrupted.
#
# THE MEASUREMENT THAT SHAPED THIS. Confirming identity and rejecting an impostor are not the same
# problem, and the voiceprint is far better at the second. Scored against his real recorded speech:
#
#     window   his voice (cosine)                agent's own TTS
#     1.0 s    0.20 0.31 0.46 0.50 0.51 0.30     0.000
#     1.5 s    0.41 0.48 0.52 0.57 0.62 0.64     0.000
#     2.0 s    0.48 0.61 0.62 0.63 0.63 0.69     0.000
#
# At 1 s he often scores BELOW the 0.50 attention threshold, so "is this definitely him" needs
# about two seconds — and two seconds of talking over the agent before it stops is not barge-in,
# it is an apology. But the thing that must never trigger a barge-in scores **0.000 at every
# window**, and that is the agent's own voice leaking back through the speakers.
#
# So this asks the question it can actually answer fast: NOT "is this him" but "is this plausibly
# a person and definitely not the agent". Recorded impostors — real other speakers — scored
# 0.035-0.096 over full utterances, well under his 1 s floor of 0.20.

BARGE_IN = True
"""Let his voice stop a reply mid-sentence. COMMAND_BRIDGE_BARGE_IN=0 to disable."""

BARGE_IN_THRESHOLD = 0.15
"""Cosine floor for "this is a person, and not the agent".

**Deliberately far below AUTO_THRESHOLD (0.50), and it is a different question.** 0.50 decides
whether to give someone the agent's attention, where a false positive costs a wasted reply. This
decides whether to STOP TALKING, where the costs are reversed: failing to stop means talking over
him, and stopping wrongly costs one interrupted sentence he can ask for again.

0.15 sits above every impostor measured (agent echo 0.000, other humans 0.035-0.096) and below his
worst 1 s score (0.20). The gap is not enormous, which is why the client's speech signal has to
agree as well — see BARGE_IN_MIN_MS."""

BARGE_IN_MIN_MS = 1000
"""Audio needed before the voiceprint is asked. Below this the embedder refuses outright
(ENROLL_MIN_SECONDS), and the scores above show why: shorter windows do not carry enough voice.

This is the barge-in latency, and it is honest rather than ideal — a second of him talking before
the agent stops. Sub-second identity is not available from this model, and the alternative is
stopping on any noise, which is the thing he explicitly ruled out."""


EMPTY_AUDIO_KEEP = 20
EMPTY_AUDIO_DAYS = 7
"""An utterance ASR returned EMPTY keeps its audio in `sessions/<session>.empty/` — the newest
EMPTY_AUDIO_KEEP clips, none older than EMPTY_AUDIO_DAYS — so a lost turn can be replayed through the
recognizer and diagnosed (2026-10-28). The 10-27 10:52 case could not be: the session WAV is rewritten
on every server start. Local only, under the gitignored sessions dir, like every other recording here."""

TURN_AUDIO_KEEP = 10_000
TURN_AUDIO_DAYS = 14
"""With COMMAND_BRIDGE_KEEP_TURN_AUDIO on (the default), each of HIS turns (server._his_turn: addressed, not a guest,
not a stranger's voice) keeps its audio as `sessions/<session>.turn-audio/<turn id>.wav`, rolling: nothing older than
TURN_AUDIO_DAYS, pruned on each kept turn and by the upkeep (TURN_AUDIO_UPKEEP_S). Days are the rule: he says about 400 turns a day, so a count of a few hundred would keep
less than a day. TURN_AUDIO_KEEP is only a ceiling against a runaway (about 1.3 GB at 4 s a turn); `status` reports
the store's size (`turn_audio`) so its growth is watched rather than guessed. So his corrections of a mishearing ("I said Antares") can be replayed and scored
(lyra, 2026-11-12); the session WAV is rewritten on every server start. Local only, like .empty/."""

TURN_AUDIO_UPKEEP_S = 60.0
TURN_AUDIO_PRUNE_S = 3600.0
"""The turn-audio upkeep (server._turn_audio_upkeep_loop), from start and then every TURN_AUDIO_UPKEEP_S: with keeping
switched off, every session's store is deleted, so a `config set ... 0` leaves none of his voice on disk within a
minute; with it on, the stores are pruned past TURN_AUDIO_DAYS every TURN_AUDIO_PRUNE_S, so a server up for days keeps
nothing older, a quiet day included (pruning only on a kept turn and at start did not)."""

MIN_UTTERANCE_MS = 500
"""Discard anything shorter. Rejects coughs, clicks, and door slams that clear the energy gate
but carry no speech."""

MUTE_CMD_MAX_S = 5.0
"""While muted, the most speech that is even LOOKED at for "hey <lane> unmute" (spec 064), from his first
sound to his last. The phrase takes about 1-3 s with a pause after the name; anything longer is a side
conversation, dropped without the recogniser running. The silence that ends the utterance doesn't count:
when it did, anything over about 1.8 s of speech was dropped (JJ: "I said it multiple times").
5 s, up from 3.5, leaves room for a slow or repeated phrase (JJ: "I agree.")."""

SPEECH_CONFIRM_MS = 300
"""Voiced audio an open utterance must hold before anything treats him as SPEAKING — the `say`
refusal, the clip hold, a restart's wait. One 20 ms window over the threshold opens an utterance, and
before this a click held every reply back for the 1.5 s end-of-utterance timer, then was discarded as
not a turn. Measured 2026-10-28: 266 onsets, 131 utterances, and three `user_speaking` refusals
0.1-1.0 s after a discarded onset while JJ was silent (*"I was not speaking."*).

Counted in VOICED windows, not elapsed time, so taps 300 ms apart never add up. Below
MIN_UTTERANCE_MS because speech is never fully voiced: 300 ms voiced is about half a second of him
talking, while a click, cough or tap is 20-100 ms. Barge-in covers a clip that starts in that window.

Sharp sounds in a row still add up to it (2026-11-06, soldering), so where the voice check is up
(`voicecheck.py`) it decides instead, and this is what a failure of the check falls back to."""

VOICE_CHECK = True
"""Let a real voice check (voicecheck.py) decide whether an open utterance can refuse a `say` or hold a
clip. COMMAND_BRIDGE_VOICE_CHECK=0 returns to the energy rule, the same place a failure of the check lands."""

VOICE_CHECK_THRESHOLD = 0.5
"""The model's probability at or above which a 32 ms window holds a voice."""

VOICE_CHECK_CONFIRM_WINDOWS = 3
"""Voiced windows an utterance must hold before it counts as him. 96 ms, so a short "Yes." is caught."""

VOICE_CHECK_HOLD_MS = END_OF_UTTERANCE_MS + TURN_MAX_WAIT_MS + TURN_INCOMPLETE_DELAY_MS
"""After his last voiced window, how long an open utterance keeps a clip from speaking, whatever the room does
meanwhile. The longest quiet the segmenter gives him before it closes a turn (1.5 s, then the turn model's
extensions in 600 ms steps: 3.3 s at most), so a pause over noise gets what a pause in a quiet room gets:
a clip must never talk over him, and an interrupted thought is worse than a late reply.

So it is the time noise holds a reply after his words, in any noise. 3.6 s. It replaced a count of loud windows,
which came to 0.8-6.7 s by kind of noise and 50 s for a tap a second, and which let a `say` through inside his
pause (2.6 s over clanks, 3.0 s over a fan)."""

VOICE_CLOSE = True
"""UNDER NOISE, HIS TURN CLOSES WHEN HIS VOICE STOPS (JJ: "yes, that's okay, let's try it").
VOICE_CHECK_HOLD_MS after his last voiced window, while noise still holds the utterance open. A quiet room never
gets here: its silence closes the turn first. A longer pause over noise splits the turn and loses no words; the
rule it replaced held his words for as long as the noise lasted, 69 s under a tool tap every second.
COMMAND_BRIDGE_VOICE_CLOSE=0 turns it off."""

VOICE_CLOSE_TAIL_MS = 300
"""Audio kept after his last voiced window, so the end of a word isn't clipped. The noise after it is dropped."""

VOICE_CHECK_CATCHUP_S = 2.0
"""The most an update reads at once. The model can finish loading mid-utterance, and the audio path
doesn't stop to read a long one from its start."""

WINDOW_STRANGER_MAX = 0.20
"""At or below this voiceprint score, a turn the conversation WINDOW granted ends: logged with
`not-owner:<score>`, not addressed. A spoken wake phrase always wins, and a turn too short to embed has no
score and keeps its attention.

Raised from 0.15 on 2026-11-06: turn 19880 "Oh shit." got through at 0.156 while JJ was soldering (*"picking
up bad words from from time to time when I'm silent"*). Replayed over 2,314 turns since per-mic profiles
(10-30), through the real WakeGate and should_address: four turns change, all window grants, and no later
turn loses its window. "Oh shit." 0.156, "One day. Yeah." 0.189 (right after a `not-owner:0.05` turn on the
phone: someone else in the room), "Mm-mm-mm-hmm." 0.198 and a garbled line of someone else's speech, also
not." 0.198. Clear words start near 0.30, and the two turns at 0.20-0.30 ("Uh", "Or") stay addressed."""

INITIAL_GRACE_MS = 1000
"""Grace period after the session opens before end-of-utterance logic can fire, so the very
first turn is not closed before the speaker starts."""

SPEAK_GRACE_S = 0.8
"""Extra pause before speaking, after the speaker appears to have stopped.

The mid-utterance hold is not enough on its own: a pause longer than END_OF_UTTERANCE_MS closes
the turn, so someone who is merely thinking looks exactly like someone who has finished. The owner,
live 2026-07-29: "actually, you did interrupt me because I was not done speaking" — the hold had
released and he resumed a moment later.

So after the hold clears, wait this long and re-check. If they started again, hold again. Costs
0.8 s on every reply; buys not talking over the person you are meant to be listening to."""

STALE_CLOSE_TICK_S = _int_env("COMMAND_BRIDGE_STALE_CLOSE_TICK_MS", 100) / 1000.0
STALE_CLOSE_MARGIN_S = 0.5
"""HIS PAGE WENT QUIET MID-SENTENCE: the server closes the utterance itself (2026-11-07). After
END_OF_UTTERANCE_MS with no frames, the segmenter's own rule (frames stopping means speech stopped),
a loop checking every `STALE_CLOSE_TICK_S` closes the open utterance and logs it, and `frames_stale`
stops counting the open utterance only `STALE_CLOSE_MARGIN_S` after that, so no snapshot in between
reads him as finished while his words are neither open nor pending. The margin is five ticks: a
loop that runs late by less than that still closes first. Before this, `watch --reply` answered
`finished: true` with his sentence unlogged in the buffer, and a `say` spoke over it.
COMMAND_BRIDGE_STALE_CLOSE_TICK_MS is for the tests of the backstops (the mute, switch and stop closes):
set to hours, the loop never runs, and the handler is the one that closes and names what it flushed."""

STOP_REQUEST_WAIT_S = 5.0
"""How long a stop waits on requests still open once everything known to be long has been ended. aiohttp waits it twice
(once for the handler to finish, once more after cancelling it), and its own default is 60 s: one endless request held a
restart for 90 s, until systemd killed the server. What must not be lost was already waited for before this point."""

SHUTDOWN_QUIET_S = 1.5
SHUTDOWN_SPEECH_WAIT_S = 120.0
"""A shutdown or restart WAITS FOR HIM TO FINISH: until the segmenter has heard no speech and no
utterance is open for `SHUTDOWN_QUIET_S`, capped at `SHUTDOWN_SPEECH_WAIT_S`.

JJ, to rigel: *"I was giving a long turn of speech and Magnus restarted the server so
that whole thing was lost."* The graceful drain already waited for an utterance in TRANSCRIPTION;
one he was still SPEAKING was killed with the process. The quiet period is a pause long enough to be
the end of a sentence; the cap stops a noisy room from holding a restart hostage forever. Uses the
segmenter, not the mic level, so a fan cannot keep it open."""

PARTIAL_INTERVAL_S = 0.7
"""How often to re-transcribe the in-flight utterance for the live preview.

Only affordable because Parakeet runs at RTF ~0.08 — at whisper small.en's 0.88 this would eat
the CPU the real transcription needs. A partial is skipped entirely if the previous one is still
running, so the preview degrades to "less frequent" rather than falling behind or stalling
audio ingest. Set 0 to disable."""

MAX_UTTERANCE_MS = 120_000
"""Hard ceiling on a single turn. A stuck VAD must not buffer forever."""

# -------------------------------------------------------------------- wake word

WAKE_NAME = "assistant"
"""What you call the agent on the other end. Set it with `serve --wake <name>`.

**The tool holds no model, so nothing ties it to any vendor except this string.** Live
2026-08-03: *"my goal is to be able to use this with any AI agent, not just cloud [Claude]."*

**The name should be the agent's own** — `--wake claude` when Claude starts it, `--wake codex`
under Codex, `--wake grok` under Grok. That is not a convention the tool enforces, because it
cannot know: it is a dumb pipe, and whatever started it is the only party that knows what it is.
The default here is deliberately a role rather than a product, so an unconfigured tunnel answers
to something true instead of to somebody else's trademark.

**"assistant" over "jarvis"**: Jarvis is a Marvel trademark — fine in a private tool, a real
problem the moment it ships."""

GREETINGS = ("hey", "hi", "ok", "okay", "yo", "hello")
"""Openers that mark an utterance as a summons. One of these is ALWAYS required.

**A greeting is not optional and is not configurable, and that is what makes any name safe.**
The wake phrase is a GREETING PLUS A NAME, and the combination is what nobody says by accident:
"let's ship it Thursday" is ordinary speech, "hey Thursday" is not. The same rule rescues every
name a user might actually pick — `grok` is an English verb, `cursor` and `gemini` are ordinary
words, and none of that matters once "hey" has to come first.

This started as a per-name setting (`WAKE_REQUIRE_GREETING`, overridable with
`COMMAND_BRIDGE_WAKE_BARE`) on the theory that an uncommon name like "claude" could safely be said
bare. The owner removed the option: *"I would make it a default to always require the hey, and the only
thing the agent or the user can choose is the wake word that is pronounced after hey."*

**Deleting the option deleted a class of bug rather than a feature.** It is the tool asking every
user to correctly predict whether their agent's name collides with ordinary speech — a judgment
they can only get wrong, and whose failure mode is an agent that interrupts conversations it was
never part of."""


def wake_name() -> str:
    return (_env("COMMAND_BRIDGE_WAKE_NAME") or WAKE_NAME).lower().strip()


def wake_phrases() -> tuple:
    """Every accepted summons: one greeting, then the name. Longest first so it strips fully.

    Text-level matching rather than an acoustic wake model: the ASR already runs on every buffer,
    so this needs no extra dependency, no model download, and no per-phrase training. The cost is
    that gating happens after transcription, which is fine because we are not trying to save
    power."""
    name = wake_name()
    return tuple(f"{g} {name}" for g in GREETINGS)

ORDINARY_WORDS = (
    "i", "can", "let", "so", "is", "again", "hello", "by", "that", "yeah", "if", "do", "sorry",
    "go", "agreed", "explain", "got", "did", "all", "john", "restart", "why", "a", "how", "you",
    "we", "are", "look", "just", "okay", "yes", "no", "and", "but", "what", "when", "where",
)
"""Words that actually followed a greeting in this tunnel's own recorded speech.

**Not a blocklist — the population a lane name is scored against so its cost can be REPORTED.**
Every one of these was measured from `sessions/*.jsonl`: he says "hey, can you...", "hey, I was
thinking...", and the word after the greeting is ordinary speech rather than a mangled name in
51% of real summons.

The point is what a lane name collides with. `grok` scores 0.67 against `go`, 0.57 against `got`
and 0.55 against `god`, so a lane called `grok` will sometimes swallow an ordinary sentence and
have to refuse it. `claude` and `codex` collide with nothing here and cost nothing, even though
they score 0.55 against *each other* — which is why lane-to-lane similarity is the wrong thing to
measure and this list is the right one.

It is deliberately NOT exhaustive and cannot be: it is one person's speech in one tunnel. That is
exactly why `lane add` reports and never refuses — a rule built on a sample this small, applied to
somebody else's vocabulary, would reject good names with total confidence."""

CONVERSATION_WINDOW_S = 30.0
"""After an addressed turn, further turns stay addressed for this long (AC-6). Without it a
back-and-forth requires saying the wake phrase every single time, which is the fastest way to
make a voice assistant feel hostile."""

# ------------------------------------------------------------------------- TTS

CHIME_LEADING_SILENCE_S = 0.1
"""Bluetooth sinks power down between clips and swallow the first ~100 ms. Pad the head so the
sink is awake before speech starts. Learned from VoiceMode; this project is phone-first so
essentially every session is Bluetooth."""

CHIME_TRAILING_SILENCE_S = 0.2
"""Pad the tail for the same reason — without it the sink cuts the final syllable."""

PHONON_FIRST_CHUNK_S = 0.7
"""The least audio a streamed Phonon clip starts playing with, the pause after a sentence included; a shorter opening
joins the next piece. Phonon renders a second of speech in about 0.26 s on the CPU, so a one-word opener ("Yes.") would
finish playing before a long second sentence is ready, and he would hear a hole. In simulation
this floor leaves a hole only when the CPU is nearly full. First words come at about 0.4 s
(median), against 3.0 s for the whole clip."""

SENTENCE_SILENCE_S = 0.5
"""Default silence between sentences. Overridable live and persisted — see `sentence_pause`.

Piper defaults to 0.0, which runs sentences together: fine for one remark, bad for a list. The owner,
live from the phone 2026-07-31: "you read this list back to back and it was hard to understand."
Speech has no scrollback — the listener cannot re-read item two while item three is arriving, so
the pause IS the punctuation.

**0.5 s, and the shorter value tried here was a mistake.** The hiss the owner reported in the same
session ("started sounding like very loud white noise instead of silence") was CLIPPING, not the
gap — piper measured at peak 1.000, and clipping generates exactly the broadband harmonics that
sound like white noise (see PEAK_CEILING). The gaps themselves measured silent at 0.00001 RMS.
Shortening the pause was an over-correction shipped in the same edit as the clipping fix, so
neither of us could attribute the improvement, and it made pacing worse on its own. When the only
instrument is a person's ear, change one thing at a time."""

# (LANE_HELD_MAX_AGE_S, the held clips' age bound, is retired: no clip expires any more. See UNDELIVERED_MAX.)

IDLE_MIN_S = 5.0
"""The shortest silence `watch --idle` will wake on (spec 024 FR1). Below this the wake lands inside
his ordinary pause between sentences or while he is still taking in the clip, which makes it a nag
rather than a nudge (a pause is not an invitation to speak)."""

IDLE_RECOMMENDED_S = 15.0
"""The value `describe` recommends for a liaison lane (spec 024 KD5, agreed with JJ). Not a
default: `--idle` always names its seconds, so a watch's behaviour reads off its own command line."""

# ------------------------------------------------------------------ agent state (TNI spec 002 FR11, FR12)
#
# Whether an agent is working, idle, waiting or delegating is no longer decided here. The standalone
# gatherer (`tni-agents`, in the Tokens Not Included repo) owns that rule and writes it to one file;
# `/fleet/state`, the page's cards and the lead alerts read the file (`agent_state.py`). JJ:
# "I would like Command Bridge to also leverage that agent state file."

AGENT_STATE_STALE_S = 10.0
"""A document older than this is no agent state at all: the gatherer writes about once a second, so a
file this old means it has stopped. Readers say "unavailable" rather than derive their own (FR12), the
same 10 s TNI's server uses."""

AGENT_STATE_READ_RETRIES = 5
AGENT_STATE_RETRY_S = 0.002
"""Windows refuses an open while the gatherer's rename replaces the file (delete-pending, measured 1 to
21 refusals per 1,000 reads under load, never a torn file: spec 002 stage 1). A few 2 ms retries keep
that from reading as "unavailable"."""

AGENT_STATE_CHECK_S = 5.0
"""How often a serving Command Bridge looks at the file itself, whether or not anything reads it. Found
in stage 5's AC18 run: a server started 2 s after the gatherer died saw a still-fresh file, and with no
page and no lead alerts nothing read it again, so the gatherer stayed down until a `/fleet/state`."""

AGENT_STATE_RESTART_S = 15.0
"""At most one start of the gatherer per this many seconds while the file is missing or stale. The
gatherer's first document waits for herdr and Command Bridge, and a second start exits at once, so a
start per 2 s broadcast would only spawn processes that quit."""

DEFAULT_TNI_AGENTS_JS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                     "tokens-not-included", "dist", "agents.js")
"""The gatherer in a Tokens Not Included checkout beside this one; run with `node`. Elsewhere,
`tni-agents` on PATH (TNI's npm package), or `COMMAND_BRIDGE_AGENTS_CMD`."""

FLEET_RETAIN_TURNS = 50
"""Repo canvas (spec 051): a repo file dot stays while it was touched within his last this-many
ADDRESSED turns (any lane) — or within FLEET_RETAIN_MIN_S, whichever reaches further back. Counted in
HIS turns, not hours, so a quiet evening never wipes the board (JJ: "instead of being
fixed time, it should be amount of turns from me"). 50 measured that day: 96 of 385 dots, ~27 min
at a busy pace. Applies to the sunflower and the tree alike (JJ: "I would expect that rule to apply
to either")."""

FLEET_RETAIN_MIN_S = 3600.0
"""The floor under FLEET_RETAIN_TURNS (spec 051): a dot touched within the last hour always stays,
so a burst of talking (50 turns can be under half an hour) never erases an agent's long-running
background job. The same hour the no-repo box already keeps (`F.STALE_NOREPO_S` in the page)."""

STATUS_TICK_SPEECH_S = 0.2
"""`/status/stream` (spec 057): how often the shared snapshot is re-checked while any speech signal is
up, the same 200 ms resolution a `watch` used to poll at while he talked. Anything the server
broadcasts to pages also triggers an immediate re-check, so this only bounds the time-driven signals."""

STATUS_TICK_IDLE_S = 1.0
"""…and while none is: the old idle poll interval, now one shared check instead of one per watcher."""

STATUS_KEEPALIVE_S = 5.0
"""The snapshot is resent at least this often, so a watcher's read times out (and falls back to
polling) only when the server has really gone, and the fields that move on their own stay fresh."""

STATUS_STREAM_READ_TIMEOUT_S = 12.0
"""How long `watch` waits on a silent stream before treating it as dead: past two keepalives."""

WATCH_OUTAGE_POLL_S = 0.5
"""A `watch` riding through a server outage looks for the server again this often. JJ:
*"I don't know if a graceful restart should resolve the watches from all the agents. What
would be the reason behind that?"* — there was none: every agent woke, spent a turn and re-armed the
same watch. So the watch waits out the restart itself. Half a second is invisible against a restart
(stop+serve, seconds) and costs one refused loopback connect per tick while the port is closed."""

WATCH_CRASH_GRACE_S = 30.0
"""How long a `watch` rides an outage the server did NOT announce (no `stop --restart` mark: a
crash, a kill, a plain `stop` caught mid-flight). A marked restart is ridden for the watch's whole
remaining budget, because somebody said a new server is coming. An unannounced one gets this
grace — long enough for a kill+serve by hand — and then returns `server_down`, because a crashed
server nobody restarts is something the agent must hear about, not wait out for two hours."""

WATCH_STARTUP_GRACE_S = 300.0
"""How long a `watch` rides a server that is STARTING: the runtime file names a live process that
does not answer yet. A new `serve` rewrites that file (clearing the restart mark) before it loads its
models and binds, so magnus's watch, armed during the 2026-10-28 12:05 restart, read it as a crash
and returned `server_down` after WATCH_CRASH_GRACE_S. A live pid is the starting server, so it gets
this much longer. Five minutes covers a cold model load with room to spare, and a server wedged
before binding still reaches the agent."""

WATCH_RESTART_SETTLE_S = 15.0
"""After a server restart, how long a `watch` ignores control differences while the page
reconnects. The page's socket retries with backoff up to 8 s (`RECONNECT_MAX` in shell.html), so in
the seconds after the new server is up `clients` reads 0 where it read 1 — a difference the restart
caused, not him. Ends early the moment the controls match what they were before the restart; a
difference still there afterwards (the page never came back) is real and wakes the watch."""

GPU_LEASE_S = 1800.0
"""How long `command-bridge gpu release` lends the GPU before the server takes it back on its own
(spec 053). A forgotten restore would otherwise leave him on CPU speech and a slower voice with no
idea why. 30 min covers a reprocess of a two-hour meeting (large-v3 ran 8-11 min per hour of audio,
research note 2026-10-15); a longer job renews by releasing again."""

GPU_LEASE_MAX_MIN = 240
"""The longest lease `--minutes` accepts (spec 053): anything longer is a mistake, not a job."""

GPU_LEASE_CHECK_S = 5.0
"""How often the server checks for an expired GPU lease (spec 053)."""

HERDR_STATUS_TIMEOUT_S = 2.0
"""How long the lead alerts wait for `herdr pane list` / `pane read` (spec 058: the pane to name and
read for a stall). It answers in ~30 ms; the bound only stops a hung herdr from stalling the check."""

FLEET_FETCH_TIMEOUT_S = 3.0
"""How long a returning `watch --fleet` waits for `/fleet/state` before giving up with
`fleet_unavailable`. Short on purpose: the snapshot rides along with a return and must never delay
the turns it accompanies by more than a moment."""

PANES_REFRESH_S = 30.0
"""How often the server re-reads herdr's pane list for the post-ASR corrections' "who is up" (server._pane_refresh_loop),
off the event loop, so a turn reads the cached list and never waits on herdr (mizar, 2026-11-15, on f4b88ef)."""
PANES_STALE_S = 90.0
"""A pane list older than this (three missed refreshes) is stamped `panes_stale` on a lane correction that used it."""
PANES_DROP_S = 600.0
"""A pane list older than this counts NO pane as up (server._live_agents): fail closed, so a herdr that stays down
can't keep a closed pane's agent 'up' and turn his word into its name (mizar via vela, 2026-11-15 17:19). His page's
lanes still count; a correction the drop withheld is stamped `correction_withheld`."""
STALL_READ_QUIET_S = 20.0
"""A worker's screen is read again once its session log has moved since the last read AND been quiet this long: once
per settled burst. An API error is itself a log entry (`isApiErrorMessage`), so a fresh error moves the log and is read
here (server.stall_read_due; mizar, vela 2026-11-15 18:03)."""
STALL_READ_NET_S = 300.0
"""...and at least this often whatever the log does: a net for a screen that changes with no log write."""
LIAISON_ALERT_TICK_S = 15.0
"""How often the server checks the workers under each lead for spec 058's alerts. The thresholds are
minutes, so 15 s of lateness is invisible; each check costs one `herdr pane read` per worker."""
ALERT_BOARD_FRESH_S = 3.0
"""The alert tick takes the workers' board rows from the last lane_activity push when it is at most this old (the
push runs every FLEET_REFRESH_S, 2 s), rather than building the board a second time; older, it builds as before."""

LIAISON_ALERTS_MAX = 20
"""Most alerts held for one lead (spec 058 FR5), oldest dropped: a lead away for an afternoon gets
the recent picture, not a backlog of every episode."""

RESUME_MAX_LINES = 40
"""The most lines a worker's resume point (`_status.md` in its lane folder) may hold and still pass the teardown gate,
the same cap the lane launcher's teardown (`-Remove`) enforces. JJ: *"I agree with the forty lines
and moving the history to another file"*. The idle and teardown alerts report the gate's verdict so the lead asks
for a rewrite before tearing a worker down (JJ: *"how are you going to make sure that the feedback is
immediate for both agents?"* · *"Yes, that's okay."*)."""

LIAISON_IDLE_S_DEFAULT = 600.0
"""Spec 058: a worker idle this long is reported to its lead (`worker_idle`, or `teardown_ready` when
its work is committed). Ten minutes: JJ's "idle for X time", long enough that a worker between two
steps of its own never trips it."""

LIAISON_BLOCKED_S_DEFAULT = 300.0
"""Spec 058: a worker stopped at a prompt in its terminal (herdr `blocked`) this long is reported.
Shorter than idle: a blocked worker is waiting on someone, which is the lead's to resolve."""

LIAISON_STALL_S_DEFAULT = 90.0
"""Spec 058: an API / connection error left on a worker's screen this long is reported as a stall.
Long enough for Claude Code's own retries to finish first (JJ, of dexter: "it says API
error connection loss mid response. So it might need some nudging")."""

LIAISON_HANG_S_DEFAULT = 900.0
"""The hang alarm (`lane_hung`, alerts.py): a lane the agent-state file calls working whose session log, and
its sub-agents' logs, haven't grown this long. Fifteen minutes, JJ's number (via
magnus). A foreground call can't reach it: the harness caps a Bash or PowerShell call at 10 minutes."""

LIAISON_HANG_JOB_S_DEFAULT = 3600.0
"""The same, for a lane with a background job of its own running: a long test run or render is quiet by
design, so an hour; a hung job is still a hang (vela, 2026-11-13 17:32)."""

FLEET_DIGEST_S_DEFAULT = 900.0
"""Spec 068: how often each lead gets one digest of the lanes under it, state against open asks. Fifteen minutes,
JJ's number ("every I don't know fifteen minutes thirty minutes"; vela: "15 min, his
number"). 0 turns the digest off."""

FLEET_UNASKED_S_DEFAULT = 1800.0
"""Spec 068: a worker working this long with no open ask in todo or doing is flagged `busy_without_ask` (vela,
"Yes, busy_without_ask at 30 min")."""

FLEET_RENAG_N_DEFAULT = 2
"""Spec 068 FR6: a flag carried this many digests in a row wakes the lead again; in between it rides the next exit.
Two, so a flag nobody acted on comes back every 30 minutes, not every 15 (058 found a lead woken 662 times in a week
for nothing)."""

ASKS_TIMEOUT_S_DEFAULT = 20.0
"""Spec 068 FR4: how long the digest waits on COMMAND_BRIDGE_ASKS_CMD (one such command took ~5 s)."""

HEARTBEAT_S_DEFAULT = 300.0
"""How often a lead is woken with the evidence on its quiet lanes. JJ: "it should always tell you". 0 = off."""

HEARTBEAT_QUIET_S_DEFAULT = 300.0
"""A lane working with no session-log progress this long counts as quiet."""

WAIT_TTL_S_DEFAULT = 3600.0
"""A stated wait older than this reads as none (a `ruling` has no limit), so one nobody took back can't
hide a stuck lane for good."""

JOB_IDLE_CPU_S = 5.0
"""...unless every job of the lane's is found (jobcpu.py) and its process tree used less CPU than this over the
whole of LIAISON_HANG_S: then it is a hang at the normal 15 minutes, not an hour. A test run or a render burns far more;
a script blocked on a wait (the 40-minute hang) burns ~0 (vela: "5 CPU-seconds over 15 min is
fine; make it a named constant")."""

JOB_MATCH_SLACK_S = 2.0
"""How far a job's process may be created from its call's start (TNI's `t`) and still be that job's (jobcpu.match):
the harness starts the shell at once; a wider window only lets more strangers in, and two matches judge nothing."""

LIAISON_QUIET_S_DEFAULT = 60.0
"""Spec 058 FR7: a lead's watch with no `--idle` wakes once when he has been quiet this long after the
lead's last clip (spec 024's idle), so the lead brings the next item. 0 turns it off."""

STALL_TAIL_LINES = 15
"""How many of a pane's last lines are searched for an API error (spec 058). The prompt box and status
bar take about seven, so an error the agent stopped on sits inside this; one that scrolled above it
was followed by more output, i.e. the agent carried on."""

STALL_BANNER = r"^[\s⎿│]*API Error(?::|\s*\()"
"""What marks a worker's screen as stalled on the API (spec 058 FR3): CLAUDE CODE'S OWN BANNER, a line that starts, after
the TUI's glyphs, with 'API Error' then ':' ('API Error: 500 ...', 'API Error: Server error mid-response') or ' ('
(the retry line, 'API Error (Connection error.) · Retrying in 8 seconds… (attempt 4/10)'). It replaced a list of bare
phrases ('Connection error', 'fetch failed', ...) that any agent's prose or a test run's output could contain: at
2026-11-15 18:16 mizar, idle and fine, was reported stalled for quoting them (vela)."""


def _env_seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(_env(name) or default))
    except ValueError:
        return default


def live_home() -> str:
    """COMMAND_BRIDGE_LIVE_HOME: the folder holding live-pins.json and the live-run/ copies actions run from. CB's
    config dir by default; never a lane folder (live.py: a pin is what lets a folder's code run on his machine)."""
    return _env("COMMAND_BRIDGE_LIVE_HOME") or _default_path("", kind="config")


def canvas_frame_max_age_s() -> float:
    """COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H in seconds. 0 keeps every frame on the page, as before."""
    return _env_seconds("COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H", CANVAS_FRAME_MAX_AGE_H_DEFAULT) * 3600.0


CONTEXT_WARN_PCT_DEFAULT = 80.0
CONTEXT_FULL_PCT_DEFAULT = 92.0
"""Where an agent card's context-window bar turns amber, then red (JJ: "I need to see in each
agent's context window"). Settings, not literals, so he can move them (vela, 2026-11-13)."""


def context_warn_pct() -> float:
    return _env_seconds("COMMAND_BRIDGE_CONTEXT_WARN_PCT", CONTEXT_WARN_PCT_DEFAULT)


def context_full_pct() -> float:
    return _env_seconds("COMMAND_BRIDGE_CONTEXT_FULL_PCT", CONTEXT_FULL_PCT_DEFAULT)


CONTEXT_WINDOWS_DEFAULT = "claude-opus-5-5=1000000"
"""model id -> its context window, for a card whose pane shows no status bar (mizar, 2026-11-13: every real
pane runs the verbose transcript view, so no lane ever had a footer to read). The footer still wins when it
shows. Only what today's footers read is here; a model he has not stated stays tokens-only (claude-fable-5-2
today) rather than a guessed window. ⚠ One id can run a 1M or a 200k window, which is why this is HIS map."""


def context_windows() -> dict[str, int]:
    """`{model id: window tokens}` from COMMAND_BRIDGE_CONTEXT_WINDOWS (`id=tokens,...`). An entry that is not
    a whole positive number is skipped, never guessed."""
    raw = _env("COMMAND_BRIDGE_CONTEXT_WINDOWS", CONTEXT_WINDOWS_DEFAULT) or CONTEXT_WINDOWS_DEFAULT
    out: dict[str, int] = {}
    for part in raw.split(","):
        name, sep, val = part.strip().partition("=")
        if sep and name.strip() and val.strip().isdigit() and int(val.strip()) > 0:
            out[name.strip()] = int(val.strip())
    return out
ATTENTION_WARN_MIN_DEFAULT = 30.0
ATTENTION_STARVED_MIN_DEFAULT = 90.0
"""Minutes since his last word with an agent (an addressed turn, or a clip of its that played to him) before
its card shows the attention-starvation cue, then its stronger form (JJ: "an indicator ... that
shows when I haven't given attention to an agent in quite a while"). Starting guesses; he tunes them."""


def attention_warn_min() -> float:
    return _env_seconds("COMMAND_BRIDGE_ATTENTION_WARN_MIN", ATTENTION_WARN_MIN_DEFAULT)


def attention_starved_min() -> float:
    return _env_seconds("COMMAND_BRIDGE_ATTENTION_STARVED_MIN", ATTENTION_STARVED_MIN_DEFAULT)


def liaison_idle_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_LIAISON_IDLE_S", LIAISON_IDLE_S_DEFAULT)


def liaison_blocked_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_LIAISON_BLOCKED_S", LIAISON_BLOCKED_S_DEFAULT)


def liaison_stall_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_LIAISON_STALL_S", LIAISON_STALL_S_DEFAULT)


def liaison_hang_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_LIAISON_HANG_S", LIAISON_HANG_S_DEFAULT)


def liaison_hang_job_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_LIAISON_HANG_JOB_S", LIAISON_HANG_JOB_S_DEFAULT)


def fleet_digest_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_FLEET_DIGEST_S", FLEET_DIGEST_S_DEFAULT)


def deaf_s() -> float:
    """How long a lane's oldest brief may wait, with no watch, before the lane is deaf (deaf.py)."""
    return _env_seconds("COMMAND_BRIDGE_DEAF_S", 120.0)


def deaf_alert_on() -> bool:
    """A deaf lane's lead is told (COMMAND_BRIDGE_DEAF_ALERT=0 turns it off)."""
    return (_env("COMMAND_BRIDGE_DEAF_ALERT") or "").strip() != "0"


def deaf_nudge_on() -> bool:
    """A deaf lane idle at an empty prompt gets one line typed in (COMMAND_BRIDGE_DEAF_NUDGE=0 turns it off)."""
    return (_env("COMMAND_BRIDGE_DEAF_NUDGE") or "").strip() != "0"


def fleet_unasked_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_FLEET_UNASKED_S", FLEET_UNASKED_S_DEFAULT)


def fleet_renag_n() -> int:
    try:
        return max(1, int(_env("COMMAND_BRIDGE_FLEET_RENAG_N") or FLEET_RENAG_N_DEFAULT))
    except ValueError:
        return FLEET_RENAG_N_DEFAULT


def asks_timeout_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_ASKS_TIMEOUT_S", ASKS_TIMEOUT_S_DEFAULT)


def asks_argv() -> list[str]:
    """COMMAND_BRIDGE_ASKS_CMD as argv (spec 068 FR4): the command that prints the open asks. It points at his live
    data, so an isolated run ignores a value the settings file applied (`_live_setting`)."""
    return _argv_of(_live_setting("COMMAND_BRIDGE_ASKS_CMD").strip())


def heartbeat_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_HEARTBEAT_S", HEARTBEAT_S_DEFAULT)


def heartbeat_quiet_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_HEARTBEAT_QUIET_S", HEARTBEAT_QUIET_S_DEFAULT)


def wait_ttl_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_WAIT_TTL_S", WAIT_TTL_S_DEFAULT)


def slot_argv() -> list[str]:
    """COMMAND_BRIDGE_SLOT_CMD as argv: the command that prints the run-slot queue. Live data, as
    `asks_argv`."""
    return _argv_of(_live_setting("COMMAND_BRIDGE_SLOT_CMD").strip())


def liaison_quiet_s() -> float:
    return _env_seconds("COMMAND_BRIDGE_LIAISON_QUIET_S", LIAISON_QUIET_S_DEFAULT)

RECEIPT_MARGIN_S = 8.0
"""A clip sent to his page is AWAITING its receipt until `played` / `clip_played` arrives. Past the moment it could
have finished (its length, after whatever was on the air before it) plus this margin with no receipt, it goes back
on its lane's hold as unheard (server._return_overdue; mizar's G2, JJ "I didn't hear this last
turn"). Generous on purpose: returning a clip he DID hear makes him hear it twice."""

PARK_MAX_S = 60.0
"""How long a clip handed back before it was sent may take to reach its hold (`server._parking`): the wait for the clip
lock, and the rest of a stream rendered. Its lane's newer clips wait behind it meanwhile. Longer than any render seen, it
only ends the wait for a sender that died."""
RECEIPT_SWEEP_S = 2.0
"""How often the serve looks for clips past their receipt deadline."""
BARGE_UNHEARD_FATE = "cut"
"""The fate of a clip he barged over that draws no receipt by its deadline (server._barged_unheard): "cut" retires it
as cut with nothing heard and tells its agent; "return" puts it back on its lane's hold unheard, like any clip with no
receipt. Ruled "cut", so the agent answers what he has said since and re-says only what still
matters; a barge usually means he is redirecting."""
LIVE_SCHEDULE_TICK_S = 30.0
"""How often the serve looks for a live frame action that is due on its schedule (a manifest's `every_s`, never under
live.EVERY_MIN_S). A run waits at most this long past its due time; each look lists the lane folders, nothing more."""
LIVE_UNSEEN_EVERY_S = 600.0
"""While no page of his is on screen, a live frame runs on its schedule at most this often: a 60 s board run every
minute with nobody able to see it cost about 0.9 s of CPU a minute at rest.
It still keeps itself current while hidden, ten minutes old at most, far inside the canvas's 24 h; and the
moment a page comes on screen, every frame older than its own `every_s` runs at once."""
HELLO_FLUSH_BOUND_S = 3.0
"""A new socket gets what was said while nobody listened on its `hello`, after the `hello_ack` that carries the
channel (server._connect_flush; vela 2026-11-18 10:04): an app adopts the channel from that ack, and one still reading
closed drops audio with no receipt. A client that never sends `hello` (an older app) gets the flush after this long
instead, stamped `undelivered_flush_no_hello`. Both shipped clients send it the moment the socket opens, so this is
only the bound for one that doesn't; short, because until it fires his replies wait."""
NATIVE_READY_BOUND_S = 3.0
"""How long his replies wait for a driven phone app to report its call route held on the output the policy wants
(native.player_ready) before they go anyway, stamped `native_ready_bound`. Until that report a clip plays to no
route, or the earpiece, and still receipts `played`; the wait is normally one report round trip. The bound is only
for an app whose report never matches (an output it cannot take), so a stuck report delays his replies and never
holds them for good. Short for the same reason as HELLO_FLUSH_BOUND_S: until it fires, nothing plays."""
UNDELIVERED_MAX = 8
"""How many clips a lane may have waiting before its reminder calls the queue long and asks the agent to thin it
(`alerts.clips_waiting`), and how many notices each per-lane record keeps. It no longer drops a clip.

🔴 **NO CLIP EXPIRES ANY MORE, BY AGE OR BY COUNT** (JJ: *"I don't want a expiration. I want you
To you know get a reminder and have the ability to edit the queueed up turns"*). The age bounds `LANE_HELD_MAX_AGE_S`
and `UNDELIVERED_MAX_AGE_S` (10 min, then 30, then 8 h) and this count cap all dropped clips,
the undelivered queue silently. What replaced them: a reminder every COMMAND_BRIDGE_CLIP_REMIND_S (`clip_remind_s`), so
the agent rewrites or drops what went old while he was away, and every clip plays the moment he is back
(`server._flush_undelivered`). Their history is in git and in specs/voice-tunnel/021."""

PEAK_CEILING = 0.89
"""Synthesized audio is scaled to this peak before it is sent.

Piper output measured at peak 1.000 — clipped. Clipping generates broadband harmonics, which is
exactly what "white noise" sounds like, and speeding the voice up makes it worse by packing more
transients per second. Leaving ~1 dB of headroom costs nothing audible and removes a whole class
of distortion that is easy to misdiagnose as a bad model or a bad connection."""

SPEECH_SPEED = 1.18
"""How fast the agent talks, as a multiple of the voice's native pace. Higher is faster.

**SPEED is the unit this codebase speaks, everywhere** — settings file, `command-bridge rate`, the `/rate`
endpoint, `status`. Piper's own knob is `length_scale`, which is INVERTED (lower is faster), and
letting that leak out was a real defect: the owner asked for 2.0 expecting twice as fast and got half
speed. The inversion now exists in exactly one line, `length_scale_for` below, and nothing above
the piper boundary ever sees it.

1.18 (= 1/0.85) because en_GB-alan-medium — the voice the owner picked — reads noticeably slowly at
native pace ("I kind of liked Alan, it's just he speaks too slowly"). This scales duration, not
pitch, so the voice keeps its character. Above ~1.33 it starts clipping consonants and sounding
rushed. Override with COMMAND_BRIDGE_SPEECH_SPEED, or live and persistently with `command-bridge rate --speed`."""

SPEED_MIN, SPEED_MAX = 0.5, 2.5
"""Accepted speed range: half speed to 2.5x. Bounded because a speed of 0 divides by zero on the
way to length_scale, and anything past ~2.5 is not speech any more."""

PAUSE_MAX = 1.5
"""Longest accepted sentence pause. Past this a reply stops sounding like one thought."""


def length_scale_for(speed: float) -> float:
    """Convert SPEED (higher is faster) to piper's length_scale (lower is faster).

    THE ONLY PLACE THE INVERSION EXISTS. Every caller above the piper boundary passes speed."""
    return 1.0 / max(SPEED_MIN, min(SPEED_MAX, float(speed)))


def speech_speed() -> float:
    """Persisted speech speed, so a preference tuned by ear survives a restart.

    The owner had to re-set this on every server start, which meant the value that was right for him
    lived only in a running process — the definition of a setting that will be lost."""
    raw = _env("COMMAND_BRIDGE_SPEECH_SPEED")
    if raw:
        try:
            return max(SPEED_MIN, min(SPEED_MAX, float(raw)))
        except ValueError:
            pass
    # Backwards compatibility: honour a hand-written length_scale, converted. Retired because a
    # persisted setting in the inverted unit re-creates the exact confusion SPEECH_SPEED removes.
    legacy = _env("COMMAND_BRIDGE_PIPER_LENGTH_SCALE")
    if legacy:
        try:
            return max(SPEED_MIN, min(SPEED_MAX, 1.0 / float(legacy)))
        except (ValueError, ZeroDivisionError):
            pass
    return SPEECH_SPEED


PAUSE_FLOOR_S = 0.2
"""The shortest a sentence gap gets as speech speeds up (spec 039 follow-up): below this, sentences
run together and a spoken list stops being parseable."""


def effective_pause(pause: float, speed: float) -> float:
    """The silence actually put between sentences: the stored pause is the gap at NATIVE pace
    (1.0x), and it shrinks with the speed. JJ, at 1.6: the gaps "should shrink
    proportionally to the speed you are applying." Never below PAUSE_FLOOR_S — unless the stored
    pause is itself smaller, which is his explicit choice (0 means no gap at all)."""
    pause = max(0.0, float(pause))
    scaled = pause / max(SPEED_MIN, float(speed))
    return max(min(pause, PAUSE_FLOOR_S), scaled)


def sentence_pause() -> float:
    """Persisted pause between sentences. Same reason as speech_speed: tuned by ear, so it has
    to outlive the process that was tuned."""
    raw = _env("COMMAND_BRIDGE_SENTENCE_PAUSE")
    if raw:
        try:
            return max(0.0, min(PAUSE_MAX, float(raw)))
        except ValueError:
            pass
    return SENTENCE_SILENCE_S

CONSONANT_BOOST = 0.0
"""How hard to lift consonants so they survive fast speech. 0 disables, 1 is the maximum.

**Defaults to OFF because it failed its own listening test**, and the reason is worth keeping:
companding raises everything quiet, and a TTS model's noise floor is quiet. Lifting consonants
lifted the hiss with them. JJ, at strength 0.6: *"the voice sounds weird... as if it's
coming through an old speaker that has white noise in it"* — and the consonants he was still
missing did not come back. The idea addresses a real measured problem (see `tts._articulate`) and
may be salvageable with a band-limited or gated version that only lifts 2-8 kHz during transients,
but the naive broadband form is a net loss and must not be switched on by default again.

The problem it was aimed at is still open: intelligibility and pace are in direct conflict here.
At 1.25x JJ could hear every word and called it too slow; at 1.6x he liked the pace and could not
hear "the first consonant of each word". The working setting is the slower one."""


def consonant_boost() -> float:
    """Persisted consonant-boost strength, clamped to [0, 1]. Tuned by ear, so it must persist."""
    raw = _env("COMMAND_BRIDGE_CONSONANT_BOOST")
    if raw:
        try:
            return max(0.0, min(1.0, float(raw)))
        except ValueError:
            pass
    return CONSONANT_BOOST


DEESS = 0.6
"""How hard to tame sibilance — the piercing 's'. 0 disables, 1 is the maximum.

**Defaults ON, unlike CONSONANT_BOOST above, and the asymmetry is deliberate.** That one lifted
the whole quiet part of the signal including the model's noise floor, so it made everything worse
to fix one thing. This one attenuates a single band and only while that band is dominant, so on
every frame that is not an 's' the gain is exactly 1.0 — a listener who does not have the problem
hears nothing change.

Reported 2026-08-15: *"whenever you pronounce an S, it sounds very high and it's harsh to
listen to."* The complaint came from someone who was not even the user, which is worth
recording: this tool gets played out loud in rooms with other people in them, and fatigue for a
bystander is a real failure even when the operator is comfortable.

0.6 rather than 1.0 because full strength starts to lisp. Tuned by ear like everything else in
this file, so it persists."""


def deess() -> float:
    """Persisted de-esser strength, clamped to [0, 1]."""
    raw = _env("COMMAND_BRIDGE_DEESS")
    if raw:
        try:
            return max(0.0, min(1.0, float(raw)))
        except ValueError:
            pass
    return DEESS


TTS_SR = 22050
"""Output rate for synthesized audio. SAPI and Piper both produce this comfortably."""

DEFAULT_PIPER_VOICE = "en_GB-alan-medium"
"""Which voice piper uses when nothing names one.

Alan is the voice the owner picked ("I kind of liked Alan") — the same choice SPEECH_SPEED above
was tuned for. Naming a default here is what lets `COMMAND_BRIDGE_TTS=piper` be the ONLY setting a piper
session needs: with no default the backend refused to start unless the caller also threaded
COMMAND_BRIDGE_PIPER_VOICE through every invocation, which is precisely the env-var tax this file exists to
remove. Falls back to the sole installed voice if Alan is not on disk, and to nothing if the
choice would be a guess between several."""

# ------------------------------------------------------------------ networking

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

# ------------------------------------------------------------------ sessions

DEFAULT_SESSION = "main"
"""The session every call goes to when it names none (spec 059 FR5/FR8).

ONE place, because the name used to be a `"dev"` literal in ~30 argparse defaults, the server, the
canvas and the audit trail, and a rename had to find every one. JJ: *"instead of dev I
would like to call it main."* Read it from here (or through `store.resolve_session`), never retype it."""

SESSION_ALIASES = {"dev": DEFAULT_SESSION}
"""Retired session names and the session each one now means. `dev` was the default until spec 059;
agents, scripts and muscle memory still say `--session dev`, so it keeps working rather than quietly
opening an empty second session. `store.resolve_session` applies it everywhere a name is accepted,
and `store.migrate_legacy_sessions` renames the retired name's files on disk once, at `serve`."""

# Spec 030: the Android companion app's debug APK, served at GET /android/command-bridge.apk so he
# installs it from the same link he already opens. A checkout path on purpose: the APK is built from
# `android/` in this repo (`gradlew assembleDebug`) and an installed wheel has no app to serve.
ANDROID_APK_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "android", "app", "build", "outputs", "apk", "debug", "app-debug.apk",
)

LOOPBACK_CIDRS = ("127.0.0.0/8", "::1/128")
"""Always allowed. Everything else is opt-in."""

TAILSCALE_CIDRS = ("100.64.0.0/10",)
"""The CGNAT range covering any tailnet. Only routable inside your own tailnet, which is what
makes it a reasonable thing to allow for phone access."""

PATHS_REFRESH_S = 15.0
"""How often the server re-detects the addresses it can be reached on (spec 049): the home Wi-Fi, an
ngrok tunnel, a `tailscale serve` handler. A free ngrok URL changes on every ngrok start, and the app
learns the new one only from a server it is connected to, so this bounds how stale the phone's list can
be while it is connected on any path. Detection is two loopback/local probes, so 15 s costs nothing."""

PATHS_NGROK_TIMEOUT_S = 0.5
"""ngrok's local agent API is loopback: it answers or refuses at once (the same bound `status` uses)."""

PATHS_TAILSCALE_TIMEOUT_S = 3.0
"""`tailscale serve status --json` talks to the local daemon; a stopped one fails fast, a busy one
must not hold the detector longer than this."""

# ------------------------------------------------------------------------- canvas

CANVAS_READABLE_PX = 10.0
"""The readable floor for a focused frame's smallest text (spec 019).

Lowered 12 → 10 on 2026-10-19: during the chief-of-staff hero recording the gate refused frames at
10.2, 10.7 and 11.8 px that JJ read fine on his phone, costing magnus and orion several redraw rounds
on camera. JJ: *"I think the canvas was rejecting your edits because of the font size.
On the phone, we might need to tweak that because I could read fine. The extra iterations were not
necessary."* · *"It rendered like three paragraphs, and that was perfect ... But then it rewrote it
again because I guess the tool told it it was unreadable. But that's not true. I could read it."*
A 6.1 px chart was still refused, rightly.

`status.canvas` reports, per frame, `min_font_px` — the frame's smallest text element times spec
018's contain-fit scale, i.e. the px that text renders at WHEN `look` frames the frame on his
screen — and `readable = min_font_px >= CANVAS_READABLE_PX`. Below 12 effective px the smallest
label on a focused frame is a strain to read at arm's length on a phone; `readable: false` is the
agent's signal to redraw smaller-scope (fewer nodes, a split into overview + detail, or a wider
layout — spec 018's author-to-ratio) BEFORE JJ ever focuses the frame.

Calibrated with `scripts/fontfit.py`: a dense 1600x1200 frame with 14 px labels contains into a
412x915 phone at ~0.21, so its smallest text renders at ~3 effective px (unreadable); a lean
500x350 frame with 18 px text contains into a 1280x800 desktop at ~2.0, ~37 effective px
(comfortable). 12 sits in the wide gap between those clusters. It is a rendering floor like
page.py's `READABLE` contain threshold — a plain constant, not a `COMMAND_BRIDGE_*` per-run knob,
so it is not in `SETTINGS`."""

CANVAS_TALL_X = 2.0
"""How many canvas heights a frame may be when its width fills the canvas, before it is `too_tall`.

A frame he calls too tall is a rule he set, not a taste. His page measures `tall_x =
(frame h / frame w) / (canvas h / canvas w)`: 1.0 is a frame the canvas's own shape. A frame much taller
fails both ways the camera can land on it: contain-fit shrinks a column of pictures to a strip, and
width-fit turns a document into scrolling. The column of twelve pictures he called out measured about 6.
2.0 is twice the canvas's shape. It refuses a say that shows the frame, like `too_small`, for every
drawing kind (html, svg, mermaid, vega, anim, live). It is advice only for a document he scrolls from the
top (markdown, text) and for a picture, whose shape is the picture's, except a markdown frame that is
mostly pictures, over `CANVAS_TALL_IMAGE_SHARE` of its height: that is a gallery in a column, the very
kind of frame he called too tall, and it is refused. A plain constant like `CANVAS_READABLE_PX`, not a
per-run knob."""

CANVAS_TALL_IMAGE_SHARE = 0.5
"""How much of a tall markdown frame's height may be pictures before it is refused like a drawing.

A markdown frame is a document he reads from the top, so `too_tall` is only advice for it, unless it is mostly
pictures: then it is a gallery stacked in a column, which is exactly what he called too tall (that frame was
markdown, twelve pictures under headings). His page measures
`image_share`, the union of the pictures' vertical spans over the frame's height. 0.5 is "mostly", taken
literally: more than half the height is pictures. A text email with a header picture sits well under it, the
a product gallery well over (headings are a few lines against twelve square pictures)."""

CANVAS_CONTRAST_MIN = 4.5
"""The lowest contrast ratio (WCAG 2) a frame's text may have against what is behind it before `low_contrast`.

Black text over a black background, on a frame drawn for the other theme, is a frame he cannot read. His
page measures each text element's colour against the colour actually painted behind it, in the theme
it is showing, and reports the worst. 4.5 to 1 is WCAG's floor for body text; the frame he called out was about 1 to 1. Text over a picture or a gradient is
not judged (unmeasured, never a pass). It refuses a say that shows the frame, like `too_small`. A plain
constant, not a per-run knob."""

CANVAS_REPACK_GAP_PX = 4000
"""An empty vertical band wider than this between a lane's pinned frames re-packs the lane by itself.

The board is sticky (spec 022 FR6): no frame moves while he reads. But on 2026-10-15 ~118 frames
were archived out of the magnus lane and the 4 survivors kept their spots at y=19059, 35321, 41579
and 41884 — tens of thousands of px of nothing, and the roster frame could not be found until a hand
`relayout`. The page packs in reading order toward the screen's shape with a 48px gutter (shelves,
2026-11-14; a skyline before), so an ordinary delete opens a hole one frame tall or wide, and the band is
checked on both axes. 4000px is
about four screen heights at 1:1 — a band no single delete opens on a lane of normal frames. The
empty space before the first frame counts (the packer starts at 0,0). A plain constant like
`CANVAS_READABLE_PX`, not a per-run knob."""

PAGE_VIEW_STALE_S = 75.0
"""How old a page's report of what it shows (`canvas_view`) may be before it counts as no report. The page
beats every 30 s while it is visible (VIEW_HEARTBEAT_MS in web/index.html), so this outlasts one lost beat and
a slow timer, and a page that died without a word (a crash, a phone gone out of signal) stops being
believed after this. Going hidden and closing a tab are said at once. Since 2026-11-10 the end of the page's
last `/events` stream also ends it, found at that stream's next keep-alive write, up to aio.KEEPALIVE_S
(15 s) later: measured for a crash (FIN or RST, 14.6 s). A phone that loses signal without the connection
being reset is NOT proven to end sooner: a write can still be acknowledged by a relay in between, and then
it is this backstop that ends it (mizar, 2026-11-10)."""

LOOK_ANSWER_GRACE_S = 2.0
"""How long an agent's camera move (`point --look`, `look`, `say --show`) may go with no word from the page he is
on before `canvas_view` names it `not_landed`. A live page answers a look the moment it arrives (framed, parked
while hidden, waiting for its frame, another lane): the log measured 0-16 ms of page time, plus the network.
JJ, the Android app minimized: *"I had command bridge minimized and the frame didn't move."*
The look went to a page that could not run it, the server had the proof (no answer), and `canvas_view` kept
the last frame the page had reported for up to PAGE_VIEW_STALE_S, so the agent read the move as done."""

CANVAS_SAY_GATE_S = 180.0
"""How long after a frame is SHOWN (`point`ed or `look`ed at) a `say` on that lane
is gated on it landing. Long enough to cover the explanation that follows a draw; short enough that a
frame he moved past an hour ago never blocks speech. Only the shown frame gates — never the rest of the
canvas, where old too-small frames are common and are `canvas_check`'s advisory business."""

CANVAS_SAY_RENDER_WAIT_S = 2.0
"""How long a `say` right after a show waits for the page's verdict on that frame (a mermaid render
report, a legibility measurement) before deciding. A localhost round trip plus a mermaid render is
well under a second; after this a diagram the page never reported on is refused (the page is wedged
or not drawing it — the 2026-10-15 `inspect` 504), and a merely unmeasured one is let through."""

CANVAS_POINT_FILE_WAIT_S = 1.0
"""How long a `point` / `look` at a frame whose FILE is in the lane folder, but which the watcher has not
ingested yet, keeps trying to register it before answering. The point ingests the file itself, so this
only covers a file still being written (zero bytes, or bytes that do not decode yet) or the watcher
mid-ingest on its own thread. JJ: `canvas copy` then an immediate `point --look` beat the
watcher's poll + settle, the page had no such frame, and he was left on one from two hours before."""

CANVAS_FILE_HASHED_CACHE = "private, max-age=31536000, immutable"
"""`Cache-Control` for a canvas file asked for by its content hash (`/canvas/file/<lane>/<name>?v=<hash>`, the URL
an image frame carries). That URL can never name other bytes, so the browser keeps them for good and a canvas reload
no longer pulls every picture again (dexter's PNGs are up to 25 MB each). `private`: a phone's tunnel must not
cache it. A request without `v` stays `no-store`, because a bare name is overwritten in place."""

CANVAS_REPACK_GAP_FRAMES = 2.0
"""…or wider than this many of the lane's largest frame on that axis, whichever is larger: a lane of 5000px-tall
documents opens a 5000px hole on one delete, and that is still a normal hole, not a scatter."""

CANVAS_FRAME_MAX_AGE_H_DEFAULT = 24.0
"""A frame whose file was last edited (or which was last shown) more than this many hours ago is not sent to the
canvas page. JJ: "we should filter out frames that are older than twenty-four hours and not render
them." The page held all 1,344 files of every lane, 62,000 DOM nodes and 215 MB of heap, and his long-open page sat
at "Nothing drawn yet" until a full refresh; 1,235 of those files were over a day old. See `canvas_frame_max_age_s`."""

CANVAS_EDIT_MAX_BYTES = 400_000
"""The largest markdown frame he may save from the canvas editor (canvas.server.edit_frame): far above any note, and a
bound on what one page request can make the server write. The request carries this text AND the text the editor
started from, so two of these stay under aiohttp's default 1 MiB body."""

CANVAS_FRAME_SWEEP_S = 15.0
"""How often the canvas watcher looks for frames that have crossed that line, so one drops off an open page without
a reload. Every frame of the session is two dict reads, about a millisecond at 1,344 frames, and nothing needs the
drop to be prompter than this: it only ever removes what nobody has touched for a day."""

TYPED_TURN_MAX_CHARS = 4000
"""The longest line he may type on his page as a turn (server `_on_typed`). A long spoken turn is about 1,500
characters, so this is room for a pasted paragraph or an error message, and a bound on what one socket message can
append to the turn log. A longer line is refused whole, never cut: a turn that silently lost its end would read to
the agent as everything he wrote."""

TYPED_DUPLICATE_S = 6.0
"""An identical typed line from the same socket within this long of the last one is the same line sent again, not a
new turn (server `_on_typed`): it is answered with the first turn's ack and logged as a dropped duplicate. It is the
page's own wait for an answer (index.html TYPED_CONFIRM_MS): inside it his box still reads "Sending…" with his words
in it, so a second send is a resend; past it the box says "Not confirmed. Send again?", and a send after that is his
choice. One typed line over a slow tailscale path became four turns, the last three 3.75 s after the first.

Only for a double press: a line sent again unconfirmed keeps its ref, and the ref is what makes it the same send on
any socket and at any delay (`TYPED_REFS_KEPT`). The same text with a new ref later is a new turn."""

TYPED_REFS_KEPT = 50
"""How many of a page's typed sends the server remembers by ref, to answer one sent again after a reconnect with its
first turn. A page numbers its lines from 1 per load and a reconnect keeps the instance, so fifty covers any session
he types in, and the memory stays bounded."""

TYPED_MOVES_LANE = False
"""Does a typed line that opens on "hey <lane>" move him to that lane, as the spoken one does? False: a typed line
always lands on the lane he is on, name and all, and nothing moves; he is looking at the page while he types, so the
lane he sees is the lane he means. True: the typed line is routed exactly as speech is (`lanes.resolve`): an exact
name switches and takes the line with it, a bare name moves him and asks nobody, a bare near miss is refused."""

TYPED_WHILE_MUTED_OR_OFF = True
"""Is a typed line taken while he is muted, or with the orb off? True, his call: typing goes through regardless, since
it is not audio and the room cannot type; neither switch is changed by it, so mute and the orb still mean "nothing
of my voice reaches an agent". False would refuse it with the reason (`muted`, `orb_off`)."""

# --------------------------------------------------------------- env overrides


def _env(name: str, default: str = "") -> str:
    return (_resolve_env(name) or default).strip()


def home_dir() -> str:
    """One root that scopes EVERYTHING: settings, models, and turn logs.

    `COMMAND_BRIDGE_DIR` scopes only the session directory, which reads like isolation and is not.
    A cold-start audit on 2026-08-10 set it, believed the environment was pristine, and found
    `COMMAND_BRIDGE_WAKE_NAME=codex` already applied — leaked from a different installation through
    the machine-wide settings file, which that variable never covered.

    That is the split-brain failure in miniature: two copies of the tool sharing state neither one
    mentions. `COMMAND_BRIDGE_HOME` is the switch that actually means "keep this copy to itself",
    and the individual variables still win over it so a single override stays possible.
    """
    return _env("COMMAND_BRIDGE_HOME")


def _process_set(name: str) -> bool:
    """`name` is set by this process's own environment, not applied from the settings file (`_LOAD_REPORT`)."""
    return bool(os.environ.get(name, "").strip()) and name not in (_LOAD_REPORT.get("applied") or [])


def isolated() -> bool:
    """A SCRATCH serve or command: `COMMAND_BRIDGE_DIR` given by the process (never by `.env`) and pointing away from
    the real session dir, as every page harness and isolated probe does.

    🔴 A RIG NEVER READS HIS REAL DATA (vela, after the probe: an isolated serve on 8794 with a
    scratch dir and home drew hadar and the rest of his live fleet). The settings file still applied his live roots,
    `COMMAND_BRIDGE_FLEET_REGISTRY`, and the gatherer's default URL is his live one. So on an isolated run the settings
    that point at his live data (`_live_setting`) honour only what the process itself set."""
    if not _process_set("COMMAND_BRIDGE_DIR"):
        return False
    home = home_dir()
    real = os.path.join(home, "sessions") if home else _default_path("sessions")
    norm = lambda p: os.path.normcase(os.path.abspath(p))  # noqa: E731
    return norm(_env("COMMAND_BRIDGE_DIR")) != norm(real)


def _live_setting(name: str) -> str:
    """A setting that points at his live data: its value, except on an isolated run (`isolated`), where a value the
    settings file applied is ignored and only the process's own counts."""
    if isolated() and not _process_set(name):
        return ""
    return _env(name)


def session_dir() -> str:
    """Where turn logs and voiceprints live. Repo-local in a checkout, per-user when installed."""
    explicit = _env("COMMAND_BRIDGE_DIR")
    if explicit:
        return explicit
    home = home_dir()
    return os.path.join(home, "sessions") if home else _default_path("sessions")


VOICE_PROFILES_DEFAULT = "solocast=solocast,hyperx=solocast,headset=headset,headphone=headset"


def voice_profile_for(label: str | None, native: bool = False) -> str:
    """Which voiceprint profile a microphone feeds (spec 066): the app is `phone`; a page's device label goes
    through COMMAND_BRIDGE_VOICE_PROFILES, `substring=profile` pairs, case-insensitive; anything else `other`."""
    if native:
        return "phone"
    table = _env("COMMAND_BRIDGE_VOICE_PROFILES", VOICE_PROFILES_DEFAULT) or VOICE_PROFILES_DEFAULT
    low = str(label or "").lower()
    for pair in table.split(","):
        key, _, name = pair.partition("=")
        if key.strip() and name.strip() and key.strip().lower() in low:
            return name.strip()
    return "other"


def echo_guard_enabled() -> bool:
    """Drop a transcript that matches a clip an agent just played (see `echo.py`). OFF by default:
    JJ, *"let's build it inside of a feature toggle so that we can properly test this."*"""
    return (_env("COMMAND_BRIDGE_ECHO_GUARD", "0") or "0") not in ("0", "false", "no", "off")


def transcribing_cue_enabled() -> bool:
    """The chime that plays when transcription STARTS. On by default (the old behaviour); off on his
    desk-mic setup, where it fired on any sound — including its own echo (JJ)."""
    return (_env("COMMAND_BRIDGE_TRANSCRIBING_CUE", "1") or "1") not in ("0", "false", "no", "off")


def keep_turn_audio() -> bool:
    """Keep his turns' audio for TURN_AUDIO_DAYS. ON by default, his call: the last days are kept so the words he has
    to repeat can be tested against a better recognizer, and the size is revisited as it grows. Read LIVE
    (`_env_live`): `config set COMMAND_BRIDGE_KEEP_TURN_AUDIO 0` stops a running server keeping his voice at once,
    rather than at its next restart, and its upkeep deletes the store (server._turn_audio_upkeep)."""
    return (_env_live("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1") or "1") not in ("0", "false", "no", "off")


TURN_JOIN_MAX_S = 30.0
"""The longest a turn is held for the rest of what he is saying (turn_join.py). Past it the part goes out alone, so a
long stretch of talking still reaches the agent in parts. Most joins are done well before it; a shorter
limit only holds more parts for nothing, since a part held to the limit still goes out cut."""

TURN_JOIN_LOOK_S = 0.1
TURN_JOIN_GRACE_S = 0.5
"""How often a held turn is looked at again, and how long after it is held a sound that has not yet been heard to be a
voice still counts: a word needs that long to be told from a click."""


TURN_JOIN_VOICE_S = 3.0
"""What is being said is checked to be in his voice once this much of it is in: a television or a child never keeps a
turn held longer. At 2 s a voice is often still unsure."""


def turn_join() -> bool:
    """Join what he says next to a turn that closed while he was still talking. ON by default, his trial. Read LIVE
    (`_env_live`): `config set COMMAND_BRIDGE_TURN_JOIN 0` stops it on a running server, no restart."""
    return (_env_live("COMMAND_BRIDGE_TURN_JOIN", "1") or "1") not in ("0", "false", "no", "off")


def _env_live(name: str, default: str = "") -> str:
    """A setting as the settings file says NOW, for a running server, with load_env_file's precedence kept: a value
    the process itself was given (not applied from the file at start) still wins. Every other setting is read once,
    at start; this is for the ones where waiting for a restart would be wrong (his voice kept after he said stop)."""
    applied = (_LOAD_REPORT or {}).get("applied") or []
    if name in os.environ and name not in applied:
        return _env(name, default)
    try:
        value = read_env_file(env_file_path()).get(name)
    except Exception:                                   # noqa: BLE001 — an unreadable file is the default
        value = None
    return (value if value is not None else default).strip()


def cues_enabled() -> bool:
    """Audio cues on by default. They exist so a pause is legible without looking at the page —
    disable with COMMAND_BRIDGE_CUES=0 if they ever become noise rather than information."""
    return (_env("COMMAND_BRIDGE_CUES", "1") or "1") not in ("0", "false", "no", "off")


def owner_name() -> str:
    """Whose voice this tunnel belongs to. One operator, so a constant is enough — but it is a
    name rather than a boolean so a gallery can hold other speakers later (to *exclude* them)."""
    return _env("COMMAND_BRIDGE_OWNER", "me")


def models_dir() -> str:
    """Where downloaded models live (Piper voices, Parakeet). Never vendored — a Parakeet
    checkpoint is ~600 MB, which belongs in a cache the user owns, not in a wheel.

    SHARED ACROSS INSTALLATIONS by default, and that is deliberate: re-downloading 600 MB per copy
    of the tool would be worse than the confusion it can cause. `COMMAND_BRIDGE_HOME` scopes it when
    isolation matters more than disk, and `doctor` names it under `runtime.shared` so nobody has
    to discover the sharing by being surprised.
    """
    explicit = _env("COMMAND_BRIDGE_MODELS_DIR")
    if explicit:
        return explicit
    home = home_dir()
    return os.path.join(home, "models") if home else _default_path("models")


def roster_path() -> str:
    """The agent roster JSON (`agents: {name: {hue, ...}}`), or "" when none is configured.

    JJ: *"agent names and colors need to be persistent with their responsibilities …
    so that I can clearly see blue and think magnus and think command bridge."* A lane's colour used
    to be its POSITION in the lane list, so a day running only some agents repainted them all. With a
    roster, the colour belongs to the NAME; lanes not in the roster keep the positional fallback.
    His roster from the settings file never reaches a scratch run (`_live_setting`, mizar on ready-first)."""
    return _live_setting("COMMAND_BRIDGE_ROSTER") or ""


def lane_roles() -> dict[str, str]:
    """name -> the agent's ROLE from the roster (`agents.<name>.role`), shown beside the name on its
    card (JJ: "display the agent's role next to its name in the agent cards … until I know
    … what name goes with what responsibility"). Same file and same never-fail rule as lane_colors."""
    path = roster_path()
    if not path:
        return {}
    try:
        import json as _json
        import re as _re
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if path.lower().endswith(".md"):
            m = _re.search(r"```json\s*\n(.*?)\n```", text, _re.S)
            if not m:
                return {}
            text = m.group(1)
        agents = (_json.loads(text) or {}).get("agents") or {}
        return {str(n): str(a["role"]) for n, a in agents.items()
                if isinstance(a, dict) and isinstance(a.get("role"), str) and a["role"]}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _roster_doc() -> dict:
    """The whole roster document, or {} on no roster or a bad file (never fails)."""
    path = roster_path()
    if not path:
        return {}
    try:
        import json as _json
        import re as _re
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if path.lower().endswith(".md"):
            m = _re.search(r"```json\s*\n(.*?)\n```", text, _re.S)
            if not m:
                return {}
            text = m.group(1)
        doc = _json.loads(text) or {}
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _roster_agents() -> dict:
    """The roster's `agents` object in file order, or {} on no roster or a bad file (never fails)."""
    agents = _roster_doc().get("agents") or {}
    return agents if isinstance(agents, dict) else {}


def roster_boot_file_agents() -> set[str]:
    """Agents whose role runs from a boot file (`roles.<role>.boot_file`, e.g. mira's): they keep no resume point,
    so the teardown gate (herdr-grid `-Remove`, and the alerts that report it) never asks them for one."""
    doc = _roster_doc()
    roles = doc.get("roles")
    if not isinstance(roles, dict):
        return set()
    out: set[str] = set()
    for n, a in _roster_agents().items():
        role = roles.get(a.get("role")) if isinstance(a, dict) else None
        if isinstance(role, dict) and role.get("boot_file"):
            out.add(str(n))
    return out


def lane_earcon_pins() -> dict[str, int]:
    """name -> the earcon slot the roster pins (`agents.<name>.earcon`), like its `hue` pins its colour."""
    return {str(n): a["earcon"] for n, a in _roster_agents().items()
            if isinstance(a, dict) and isinstance(a.get("earcon"), int)}


def lane_earcons() -> bool:
    """COMMAND_BRIDGE_LANE_EARCONS: each agent's "reply ready" sound is its own (default on, JJ's ask).
    0 restores the one shared sound."""
    return (_env("COMMAND_BRIDGE_LANE_EARCONS", "1") or "1") not in ("0", "false", "no", "off")


def lane_colors() -> dict[str, str]:
    """name -> `#rgb`/`#rrggbb` colour from the roster at `roster_path()`. Empty on no roster or a bad file —
    colours are cosmetic and must never stop the server.

    The roster may be a `.json` file or a MARKDOWN note holding it in a ```json block: JJ keeps it in
    one of his notes so the roster is written down once (2026-10-01: *"so that we don't duplicate
    text"*). The first ```json block in a `.md` is the roster."""
    path = roster_path()
    if not path:
        return {}
    try:
        import json as _json
        import re as _re
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if path.lower().endswith(".md"):
            m = _re.search(r"```json\s*\n(.*?)\n```", text, _re.S)
            if not m:
                return {}
            text = m.group(1)
        agents = (_json.loads(text) or {}).get("agents") or {}
        # Only hues the one rule passes (colors.is_hex): this is what the page paints and the attention history
        # charts, so nothing leaves here that clashes and doctor didn't compare. doctor names the rest.
        from .colors import hex_colour
        hues = {str(n): hex_colour(a.get("hue")) for n, a in agents.items() if isinstance(a, dict)}
        return {n: h for n, h in hues.items() if h}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def fleet_registry_dir() -> str:
    """Where the per-lane fleet registry lives — the session<->lane bridge `fleet` reads to derive
    objective activity (spec 021). One JSON file per pane, written by whoever launches the lanes.

    Default is `<session dir>/.agent-fleet/panes`, so it sits beside the turn logs and moves with
    COMMAND_BRIDGE_DIR. Point COMMAND_BRIDGE_FLEET_REGISTRY at an EXISTING registry — e.g. a herdr
    grid that already registers its panes elsewhere — to read those lanes without re-registering.
    """
    explicit = _live_setting("COMMAND_BRIDGE_FLEET_REGISTRY")   # his live registry never reaches a scratch run
    if explicit:
        return explicit
    return os.path.join(session_dir(), ".agent-fleet", "panes")


def fleet_past_dir() -> str:
    """Superseded registrations, beside the registry (`<registry>/../past`): a lane's ended sessions, which
    `history` reads and the board never does. Archived, not deleted, by both registers (magnus, 2026-11-17 15:39)."""
    return os.path.join(os.path.dirname(os.path.normpath(fleet_registry_dir())), "past")


def parakeet_dir() -> str:
    """Path to a sherpa-onnx Parakeet TDT model directory, if present.

    Parakeet is the default engine when the model is on disk. Benchmarked on this machine over
    the same 3 s utterance, all producing identical text:

        whisper small.en   2.64 s  (RTF 0.88)
        whisper base.en    0.86 s  (RTF 0.28)
        parakeet-tdt-0.6b  0.34 s  (RTF 0.115)   <- default when present

    8x faster than small.en from a *larger*, more accurate model — NVIDIA's TDT transducer is
    simply a better architecture for this than an encoder-decoder that must generate tokens
    autoregressively. Whisper stays as the fallback so a fresh clone still works with nothing
    downloaded beyond faster-whisper's own model.
    """
    explicit = _env("COMMAND_BRIDGE_PARAKEET_DIR")
    if explicit:
        return explicit
    if cohere_final():
        # BEHIND COHERE, THE PREVIEW'S CPU MODEL (preview_asr; `none` keeps v2's for a turn that falls back), never the GPU's
        pick = os.path.join(models_dir(), PREVIEW_DIRS.get(preview_asr(), PREVIEW_DIRS["v2-cpu"]))
        if os.path.isdir(pick):
            return pick
    # ON THE GPU, THE FP32 BUILD (spec 041). The CUDA provider runs no int8 integer matmuls, so
    # the int8 model on CUDA hands those nodes back to the CPU and is barely faster (measured p50
    # 487 vs 469 ms); the published fp16 export computes in fp16 on CUDA and returned 20 of 21 of
    # his turns empty or `<unk>`. So the GPU gets fp32 (`scripts/parakeet_fp32.py` builds it from
    # the fp16 export) and NEVER fp16. The CPU keeps the int8 model it is fast on.
    if asr_provider() == "cuda":
        gpu = os.path.join(models_dir(), PARAKEET_GPU_DIR)
        if os.path.isdir(gpu):
            return gpu
    default = os.path.join(models_dir(), "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8")
    return default if os.path.isdir(default) else ""


_CUDA_DLL_DIRS_ADDED: int | None = None


def add_cuda_dll_dirs() -> int:
    """Put the nvidia-* wheels' DLL folders (cuDNN 9, cuBLAS 12, the CUDA runtime) on this process's
    DLL search path, ONCE, before any CUDA session is created (spec 041). Windows only; returns how
    many folders were added.

    Measured 2026-10-09: without it, sherpa-onnx's CUDA provider fails to load ("Failed to load
    shared library") even after onnxruntime's own `preload_dlls()`, because cuDNN loads its
    sub-libraries lazily by name — and onnxruntime-gpu 1.24 SILENTLY put Kokoro on the CPU (933 ms
    against 373 ms). With it, Kokoro on 1.24 is bit-identical to 1.22 at the same speed."""
    global _CUDA_DLL_DIRS_ADDED
    if _CUDA_DLL_DIRS_ADDED is not None:
        return _CUDA_DLL_DIRS_ADDED
    import glob
    import sys as _sys

    added = 0
    if _sys.platform == "win32":
        for root in _sys.path:
            for bin_dir in sorted({os.path.dirname(p) for p in glob.glob(
                    os.path.join(root, "nvidia", "*", "bin", "*.dll"))}):
                try:
                    os.add_dll_directory(bin_dir)
                except OSError:
                    continue
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
                added += 1
            if added:
                break
    _CUDA_DLL_DIRS_ADDED = added
    return added


PARAKEET_GPU_DIR = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-fp32"
"""The GPU's model (spec 041): sherpa-onnx's fp16 export with its weights upcast to fp32 by
`scripts/parakeet_fp32.py`, so CUDA computes in fp32."""


def have_module(name: str) -> bool:
    """Is an optional runtime package importable? Checked WITHOUT importing it.

    `sherpa-onnx` and `piper-tts` are extras (`pip install command-bridge[all]`), so unlike in a
    checkout — where everything arrived together and this question never came up — either can be
    absent at runtime. `find_spec` answers it for the price of a path search rather than loading
    an ONNX runtime to find out.
    """
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def asr_engine() -> str:
    """`parakeet` when its model AND its runtime are both present, else `whisper`.

    **Both halves, and the second one is why this is not a one-liner.** Selecting on the model
    alone means `download asr` — which fetches 600 MB — flips the engine to Parakeet on an
    install that has no `sherpa-onnx` to load it with, and the failure lands at the first spoken
    word rather than at the download. A checkout always had both, so the distinction did not
    exist until this became installable with extras.

    An explicit COMMAND_BRIDGE_ASR is still obeyed either way: someone who names an engine deserves
    the error rather than a silent substitution. `doctor` reports the mismatch.
    """
    forced = _env("COMMAND_BRIDGE_ASR").lower()
    if forced in ("parakeet", "whisper"):
        return forced
    return "parakeet" if (parakeet_dir() and have_module("sherpa_onnx")) else "whisper"


def asr_threads() -> int:
    try:
        return max(1, int(_env("COMMAND_BRIDGE_ASR_THREADS", "4")))
    except ValueError:
        return 4


def gpu_headroom_mib() -> int:
    """Free GPU memory under which `doctor` and `status` call the GPU LOW (gpustat.py).

    ``COMMAND_BRIDGE_GPU_HEADROOM_MIB``, default 1024. Another team's upscale left 316 of 8,192 MiB free
    and one of his decodes hung for nine minutes; a first inference after a start grew his engines from about 1 GB to
    6-7 GB. 1 GB of headroom is a floor to warn under, until the per-engine stamps (engine_loaded, first_use) measure
    what the engines really take."""
    try:
        return max(0, int(_env("COMMAND_BRIDGE_GPU_HEADROOM_MIB", "1024")))
    except ValueError:
        return 1024


GPU_STATUS_MAX_AGE_S = 60.0
"""How old the GPU reading in `status` may get before one refresh is started (gpustat.cached): one nvidia-smi pair a
minute at most, and only while status is being read."""


def asr_stall_s() -> float:
    """How long one turn's decode may run before it counts as HUNG (`asr_stalled`; server._transcribe_turn).

    ``COMMAND_BRIDGE_ASR_STALL_S``, default 30. one decode hung 554.8 s while another team's upscale held
    the GPU, five of his turns queued behind it, and nobody knew. Over the two weeks before (1,288 turns) a decode took
    p50 0.16 s, p99 1.41 s, at most 9.63 s (a server's cold first turn); so 30 s is three times the worst real decode and
    still catches a stall inside half a minute (vela: "N = 30 s is right")."""
    try:
        return max(0.05, float(_env("COMMAND_BRIDGE_ASR_STALL_S", "30")))
    except ValueError:
        return 30.0


def clip_remind_s() -> float:
    """``COMMAND_BRIDGE_CLIP_REMIND_S``, default 600: while a lane has clips waiting for him (held off-lane, or
    undelivered), it is reminded this often with each one's id, age and full text (`clips_waiting`), so the agent
    can edit or retract what no longer makes sense. Nothing is ever dropped by age (JJ)."""
    try:
        return max(30.0, float(_env("COMMAND_BRIDGE_CLIP_REMIND_S", "600")))
    except ValueError:
        return 600.0


def clip_remind_late_s() -> float:
    """``COMMAND_BRIDGE_CLIP_REMIND_LATE_S``, default 3600: while he is away the reminder repeats, every
    ``clip_remind_s`` for the first hour after the newest clip began to wait and then this often, so a night costs an
    agent about a dozen wakes and not fifty."""
    try:
        return max(clip_remind_s(), float(_env("COMMAND_BRIDGE_CLIP_REMIND_LATE_S", "3600")))
    except ValueError:
        return 3600.0


CLIP_REMIND_OFTEN_S = 3600.0
"""How long after its newest clip a lane is reminded every `clip_remind_s`; from then on, every `clip_remind_late_s`."""

CLIP_REMIND_TICK_S = 30.0
"""How often the serve looks for a lane whose waiting clips are due a reminder (`clip_remind_s`)."""


def memory_stamp_s() -> float:
    """``COMMAND_BRIDGE_MEMORY_STAMP_S``, default 600, at least 30: how often a serve stamps its own memory
    (`proc_memory`: rss, private bytes, peak, the GPU's used MiB; memstat.py). One psutil read and one nvidia-smi call
    every 10 min, a curve fine enough to see a leak over a day (vela: the review found nothing had
    recorded it). A setting, not a constant, so ONE measured run can tick every minute and place a step the 10-min tick
    can't (vela, for telling a leak from growth on boot 7e88), then go back to 600."""
    try:
        v = float(_env("COMMAND_BRIDGE_MEMORY_STAMP_S", "600"))
    except ValueError:
        return 600.0
    # "inf" parses and clears the floor, and that serve would never stamp memory again; "nan" compares false with
    # everything (the review of f01812f). Anything not finite reads as the default.
    return max(30.0, v) if math.isfinite(v) else 600.0

GPU_RECYCLE_CHECK_S = 60.0
"""How often the server reads the GPU's used memory for the recognizer recycle (one nvidia-smi call, ~0.1 s)."""


GPU_RECYCLE_GROWTH_MIB_DEFAULT = 2048
GPU_RECYCLE_QUIET_S_DEFAULT = 300.0


def gpu_recycle_growth_mib() -> int:
    """``COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB``: reload the speech recognizer, once he has been quiet a while and
    nothing of his is in flight, when the GPU's used memory has grown this much over its base. 0 turns it off.

    Default 2048 (JJ: recycle "once the arena has grown past about 2 GB over
    its load size"). It was 1024 while it ran only with the orb off; now that it runs with the orb on and costs his
    next turn ~5 s, it waits for a bigger growth: commit grew ~2,200 MiB in an hour with no model load.
    (gpu_recycle.py has the rest.)"""
    try:
        return max(0, int(_env("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", str(GPU_RECYCLE_GROWTH_MIB_DEFAULT)) or 0))
    except ValueError:
        return GPU_RECYCLE_GROWTH_MIB_DEFAULT


def gpu_recycle_quiet_s() -> float:
    """``COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S``: how long he must have said nothing before the recognizer recycle may
    run, orb on or off. Default 300 (JJ, "after several quiet minutes"): the reload takes ~5 s, and a turn
    he starts in that time waits for it. Not finite or below 0 reads as the default."""
    try:
        v = float(_env("COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S", str(GPU_RECYCLE_QUIET_S_DEFAULT)) or 0)
    except ValueError:
        return GPU_RECYCLE_QUIET_S_DEFAULT
    return v if math.isfinite(v) and v >= 0 else GPU_RECYCLE_QUIET_S_DEFAULT


def tts_threads() -> int:
    """ONNX intra-op threads for kokoro TTS synthesis. 0 (default) = onnxruntime's own default (every
    core). ``COMMAND_BRIDGE_TTS_THREADS``. Cap it to bound the CPU a synthesis burst uses (JJ,
    CPU caps for TTS only) — the synth queue already serializes synthesis to one at a
    time; this limits how much of the machine that one synth grabs. Applied only when > 0, via a
    thread-capped onnxruntime session handed to ``Kokoro.from_session``."""
    try:
        return max(0, int(_env("COMMAND_BRIDGE_TTS_THREADS", "0")))
    except ValueError:
        return 0


def tts_stream() -> bool:
    """Stream a live-lane reply piece by piece (default on). ``COMMAND_BRIDGE_TTS_STREAM=0`` sends
    every clip whole again — the switch back if a page ever mishandles the streamed protocol."""
    return _env("COMMAND_BRIDGE_TTS_STREAM", "1").strip().lower() not in ("0", "false", "off", "no")


SHORT_TURN_WORDS = 4
"""A turn of this many words or fewer is a SHORT ANSWER, held to `short_turn_voice_min()` instead of the voiceprint's
0.50: a word or two gives the embedder little of a voice, so it scores lower than a sentence."""

SHORT_TURN_VOICE_MIN = 0.40
"""HIS SHORT ANSWERS ARE TAKEN AS HIS (JJ: "especially for short sentences. Or single words like approved."). Outside
the conversation window a turn is his only at the voiceprint's 0.50, and a word or two can fall under it. 0.40 takes
those, and stays well above what other voices and the room score. COMMAND_BRIDGE_SHORT_TURN_VOICE_MIN; 0.50 turns it off."""


SHORT_TURN_LEAD_S = 0.0
"""OFF BY DEFAULT; 0.5 is the value to try, its cost stamped when on.

A SHORT COMMAND'S FIRST SOUND IS READ RIGHT. The first sound of a turn of a word or two can be misread right after
silence. The kept audio holds the sound; decoded again with more silence in front, the model reads it. So a turn whose final decode comes back at
SHORT_TURN_WORDS words or fewer is decoded once more with its lead-in brought to this many seconds, and that text is
kept. The evidence that it helps is thin, and every short turn, a "yes"
included, would pay a second decode before it is logged (`short_relead` stamps its `ms`). `scripts/short_redos.py`
counts the redone short commands per day. COMMAND_BRIDGE_SHORT_TURN_LEAD_S=0.5 turns it on; 0 (the default) is off."""


def short_turn_lead_s() -> float:
    """The lead-in a short turn's final decode is brought to, in seconds; 0 = off. Held to 0..2: no more silence than
    the turn model would ever wait. Not a number: the default."""
    try:
        v = float(_env("COMMAND_BRIDGE_SHORT_TURN_LEAD_S", str(SHORT_TURN_LEAD_S)))
    except ValueError:
        return SHORT_TURN_LEAD_S
    if not math.isfinite(v):
        return SHORT_TURN_LEAD_S
    return min(2.0, max(0.0, v))


def short_turn_voice_min() -> float:
    """The voiceprint score a short answer (SHORT_TURN_WORDS words or fewer) needs to be his without a wake phrase.
    Held between the stranger line and the voiceprint's own bar: never below WINDOW_STRANGER_MAX (a confident stranger
    stays one) and never above 0.50 (a short answer is never held stricter than a sentence). Not a number: the default."""
    try:
        v = float(_env("COMMAND_BRIDGE_SHORT_TURN_VOICE_MIN", str(SHORT_TURN_VOICE_MIN)))
    except ValueError:
        return SHORT_TURN_VOICE_MIN
    if not math.isfinite(v):
        return SHORT_TURN_VOICE_MIN
    return min(0.50, max(WINDOW_STRANGER_MAX + 0.01, v))


def voiceprint_max_s() -> float:
    """The longest stretch of an utterance the voiceprint embeds, in seconds; 0 (the default) embeds it whole.

    ``COMMAND_BRIDGE_VOICEPRINT_MAX_S``. When set, the N seconds with the most voiced frames are embedded
    (voiceprint.scored_slice; energy breaks ties, the middle when none holds more). Not speaker-aware: a TV or other
    voices through the whole turn are voiced frames too. Why it exists: the
    embedder's CPU memory pool keeps the size of the longest audio it has seen and never gives it back
    (2026-11-13, measured: +131 MB at 15 s, +264 MB more at 30 s, flat after), so one long turn raised the
    server's memory until a restart. The value is a voiceprint-accuracy call (magnus), set after a replay of
    his turns compares scores at N seconds against whole. Anything that is not a finite number reads as 0:
    ``inf`` made every embed raise, and voice unmute swallows that, so he could never unmute by voice."""
    try:
        v = float(_env("COMMAND_BRIDGE_VOICEPRINT_MAX_S", "0") or 0)
    except ValueError:
        return 0.0
    return v if math.isfinite(v) and v > 0 else 0.0


def tts_provider() -> str:
    """ONNX execution provider for kokoro TTS: ``cpu`` (default) or ``cuda``.

    ``COMMAND_BRIDGE_TTS_PROVIDER``. ``cuda`` moves the forward pass, which is the whole synth cost,
    off the CPU: measured 2026-10-06 on the RTX A2000 laptop, 9.4 s of speech in 0.83 s on the GPU
    against 3.0 s on the CPU. It needs ``onnxruntime-gpu`` built for CUDA 12 plus the matching
    ``nvidia-*-cu12`` pip libraries; 🔴 cuDNN must match the build (onnxruntime-gpu 1.22 runs on cuDNN
    9.8 and fails on 9.27 with ``CUDNN_BACKEND_API_FAILED``). A failure falls back to the CPU, and
    ``doctor`` names the provider the session actually got."""
    return (_env("COMMAND_BRIDGE_TTS_PROVIDER", "cpu").strip().lower() or "cpu")


# CUDA options for the kokoro session. onnxruntime's default pool grows to the NEXT POWER OF TWO for a longer
# input and never gives memory back, and on Windows every MB on the GPU is charged again to the process's
# commit, so a long day ratchets the server up until a restart (2026-11-13: one +533 MB step that stayed, the
# server at 8.8 GB; JJ: "why are we paging so much?"). kSameAsRequested grows the pool only by what a run
# asks. No gpu_mem_limit: a limit turns growth into a failed synthesis (vela, 2026-11-13).
KOKORO_CUDA_OPTIONS = {"arena_extend_strategy": "kSameAsRequested"}

KOKORO_CUDA_SHRINK = "gpu:0"
"""onnxruntime's `memory.enable_memory_arena_shrinkage` run option for every kokoro run on the GPU: at the end of
the run the pool frees the chunks it no longer uses, so a long clip's memory goes back instead of staying for the
server's life. kSameAsRequested alone only slowed the growth: the server held 6,011 MiB of GPU and
9,480 MiB of commit with ~970 MiB resident, its commit grown ~2,200 MiB in an hour with no model load (procyon's
measurement; magnus: bound the voice model's arena). The cost is a cudaMalloc per run for what it needs."""


def asr_provider() -> str:
    """ONNX execution provider for Parakeet ASR: ``cpu`` (default), ``cuda`` or ``directml``.

    ``COMMAND_BRIDGE_ASR_PROVIDER``. Moving off ``cpu`` takes the 0.6B transducer decode off the
    CPU (the 2026-09-21 CPU-load fix). 🔴 A CUDA/cuDNN mismatch makes sherpa-onnx **silently fall
    back to cpu** with no error, so verify with ``nvidia-smi`` that the GPU is actually engaged
    rather than trusting absence-of-error. ``cuda`` needs a sherpa-onnx CUDA build
    (``pip install sherpa-onnx==...+cuda12.cudnn9``); ``directml`` needs no CUDA toolkit."""
    if final_asr() == "cohere-2b":
        return "cpu"            # 2B holds the GPU: parakeet beside it and Kokoro is over an 8 GB card
    return (_env("COMMAND_BRIDGE_ASR_PROVIDER", "cpu").strip().lower() or "cpu")


def asr_commit_pause_ms() -> int:
    """Transcribe the turn in pieces at his pauses WHILE he is still talking. 0 turns it off.

    ``COMMAND_BRIDGE_ASR_COMMIT_PAUSE_MS``. Parakeet is an offline model, so a whole-turn decode
    costs ~0.1 s per second of speech, all of it AFTER he stops: measured 2026-10-06, a 25 s turn
    waited 2.4 s and a 100 s turn 11.5 s, and the live log showed 11-20 s on minute-long turns
    because the old preview also re-decoded the whole turn. Committing a piece at each pause of at
    least this long leaves only the last piece for after he stops (44 s of speech: 5.4 s -> 0.34 s,
    identical text at 700 ms, a few commas turned to full stops at 350 ms). Keep it below
    ``COMMAND_BRIDGE_TURN_MIN_SILENCE_MS``, or the turn ends before a pause can commit."""
    if cohere_final() and preview_asr() == "none":
        return 0                # no preview: nothing of parakeet decodes while he speaks, Cohere reads the whole turn
    try:
        return max(0, int(_env("COMMAND_BRIDGE_ASR_COMMIT_PAUSE_MS", "600")))
    except ValueError:
        return 600


def asr_commit_min_s() -> float:
    """Shortest piece worth committing on its own, in seconds of audio since the last commit.

    ``COMMAND_BRIDGE_ASR_COMMIT_MIN_S``. A short turn decodes in a fraction of a second whole, so
    splitting it buys nothing and risks a sentence break at a mid-sentence pause."""
    try:
        return max(0.5, float(_env("COMMAND_BRIDGE_ASR_COMMIT_MIN_S", "3.0")))
    except ValueError:
        return 3.0


ASR_EMPTY_PIECE_STAMP_S = 1.5
"""A piece (or the tail) at least this long that decodes to NOTHING is stamped `asr_piece_empty` with its turn, so a
later replay can find the turns where seconds of his speech inside a heard line came back blank (the empty-turn
investigation; vela). It keeps no audio: the clip, if any, is the turn-audio store's, behind
COMMAND_BRIDGE_KEEP_TURN_AUDIO. Shorter empty pieces (a breath, a click) are left out, as in the parked whole-turn
fallback (692b863)."""


def asr_shadow() -> bool:
    """``COMMAND_BRIDGE_ASR_SHADOW``: decode a turn with an empty piece (ASR_EMPTY_PIECE_STAMP_S or more) again WHOLE
    after it is handed on, and stamp `asr_shadow` with the word counts, pieces vs whole (server._shadow_redecode).
    OFF by default: a shadow decode already running can add up to about a second to his next piece, so switching it on
    is a product decision, never a default. Only a plain 1 / true / yes / on turns it on."""
    return _env("COMMAND_BRIDGE_ASR_SHADOW", "0").strip().lower() in ("1", "true", "yes", "on")


ASR_SHADOW_WAIT_S = 120.0
"""How long a shadow re-decode waits for the recognizer to be idle and him quiet before it gives up
(`asr_shadow` with skipped="busy"). It is data, not his turn: a busy stretch loses it, never delays him."""

ASR_SHADOW_POLL_S = 0.25
"""How often a waiting shadow re-decode looks again."""


def second_pass() -> str:
    """``COMMAND_BRIDGE_SECOND_PASS``: `shadow` reads each of his kept turns again with a second recognizer and logs
    both readings, his turn unchanged (second_pass.py); anything else is `off`, the default."""
    return "shadow" if _env("COMMAND_BRIDGE_SECOND_PASS", "off").strip().lower() == "shadow" else "off"


def second_pass_python() -> str:
    """``COMMAND_BRIDGE_SECOND_PASS_PYTHON``: the Python that has the second pass's torch and transformers."""
    return _env("COMMAND_BRIDGE_SECOND_PASS_PYTHON", "").strip()


FINAL_ASR_ENGINES = ("parakeet", "cohere-2b", "cohere-nano")


def final_asr() -> str:
    """``COMMAND_BRIDGE_FINAL_ASR``: what writes his turn's text. `parakeet` (the default, as always), `cohere-2b`
    (Cohere Transcribe 2B in nf4 on the GPU) or `cohere-nano` (Cohere Transcribe Nano on the CPU, for a machine with no
    GPU). Either Cohere runs in a worker process (final_asr.py), with parakeet on the CPU behind it for
    the preview he picks and for any turn Cohere misses. Anything else is parakeet, so a typo never leaves him unheard."""
    v = _env("COMMAND_BRIDGE_FINAL_ASR", "parakeet").strip().lower()
    return v if v in FINAL_ASR_ENGINES else "parakeet"


def cohere_final() -> bool:
    """A Cohere model writes his turns (either size): the preview pick, the CPU parakeet behind it and the worker apply.
    Only what is about the GPU (asr_provider, the VRAM guard) asks for `cohere-2b` by name."""
    return final_asr() != "parakeet"


FINAL_NANO_THREADS = 4
"""CPU threads the Nano final's worker takes (of 16, say). Parakeet's live preview and his voice's TTS share the
same CPU, so Nano gets a quarter. Enough: at 4 threads and below-normal priority
(scripts/cohere_shadow.py) a decode ends well inside final_2b_timeout, a long turn's too."""

FINAL_NANO_NICE = 10
"""How far the Nano worker lowers its own CPU priority (POSIX nice), as it was measured: his live preview, the server and
his voice come first, and a Nano decode that runs late only falls back to parakeet's text."""


PREVIEW_ASR_CHOICES = ("none", "v2-cpu", "v3-cpu")


def preview_asr() -> str:
    """``COMMAND_BRIDGE_PREVIEW_ASR``, read only while a Cohere model writes the final: the live words on his page while he
    speaks. `v2-cpu` (parakeet v2 int8 on the CPU, English; the default), `v3-cpu` (parakeet v3 int8, Spanish too) or
    `none` (no live words; nothing decodes a partial). Parakeet leaves the GPU either way: v2 on the GPU beside 2B and
    Kokoro is over the 8 GB card."""
    v = _env("COMMAND_BRIDGE_PREVIEW_ASR", "v2-cpu").strip().lower()
    return v if v in PREVIEW_ASR_CHOICES else "v2-cpu"


PREVIEW_DIRS = {"v2-cpu": "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8",
                "v3-cpu": "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"}
"""The CPU parakeet each preview choice loads (and every fallback final uses); `none` loads v2's only when a turn falls
back."""


def cohere_2b_python() -> str:
    """``COMMAND_BRIDGE_COHERE_2B_PYTHON``: the Python with torch, transformers and bitsandbytes for the 2B worker;
    the second pass's when unset (the same asr-cohere venv)."""
    return _env("COMMAND_BRIDGE_COHERE_2B_PYTHON", "").strip() or second_pass_python()


FINAL_2B_VRAM_MIN_MIB = 2560
"""Free GPU memory the 2B worker needs before it loads: its nf4 peak was about 2.0 GB beside Kokoro, plus margin. Below it the final stays parakeet's, said in status and once as degraded."""
FINAL_2B_PARAKEET_GRACE_S = 1.0
"""When 2B's text wins, how much longer parakeet's final of the same turn (decoding beside it on the CPU) is waited
for, for the turn's readings. Parakeet's CPU decode is usually done long before 2B; past this it is left out
(`final_parakeet_late`), never holding the turn."""
FINAL_2B_LOAD_S = 300.0
"""How long the worker may take to say it is ready, its warm-up decode included. The slow case is a
start at below-normal priority on a busy machine, the weights read cold from disk: several times a start with them in
the disk cache. The budget holds that slow start with room to spare."""


def final_2b_timeout(audio_s: float) -> float:
    """How long a turn waits for 2B's text before it takes parakeet's: max(4 s, half the turn's length). In
    measurement it never fired; the tightest was the first turn after a load."""
    return max(4.0, 0.5 * max(0.0, audio_s))


def second_pass_device() -> str:
    """``COMMAND_BRIDGE_SECOND_PASS_DEVICE``: `cpu` (default, the GPU holds the live voice) or `cuda`."""
    return "cuda" if _env("COMMAND_BRIDGE_SECOND_PASS_DEVICE", "cpu").strip().lower() == "cuda" else "cpu"


SECOND_PASS_CAP_S = 2.0
"""How long after he stops speaking a second reading would still be waited for. In shadow it only marks a row."""

SECOND_PASS_QUEUE = 8
"""Turns waiting for the second pass; one past it is logged as `backlog` and not read. It is data, not his turn."""

SECOND_PASS_LOAD_S = 180.0
SECOND_PASS_DECODE_S = 60.0
"""How long the worker may take to load, and to answer one turn, before the shadow is off until a restart."""

SECOND_PASS_STOP_S = 3.0
"""How long a stopping server waits for the worker to end by itself before it is killed."""


def asr_force_greedy() -> bool:
    """Force ``greedy_search`` decoding, bypassing hotword biasing.

    ``COMMAND_BRIDGE_ASR_FORCE_GREEDY``. Hotword biasing requires ``modified_beam_search``, which on
    NeMo TDT is documented to hallucinate or return empty text ~20% of the time (sherpa-onnx#3267)
    and costs more CPU than greedy. When biasing is not worth that, this flag keeps the plain greedy
    path even while ``hotwords.txt``/``bpe.vocab`` are present (JJ)."""
    return _env("COMMAND_BRIDGE_ASR_FORCE_GREEDY", "0").strip().lower() in ("1", "true", "yes", "on")


def hotwords_file() -> str:
    """The curated hotword list — one phrase per line, `#` comments ignored.

    COMMAND_BRIDGE_HOTWORDS_FILE, or `hotwords.txt` at the repo root. Its own resolver AND the value
    `hotword_phrases` reads, so `config get` cannot describe a file the decoder does not open.
    """
    import os

    return _env("COMMAND_BRIDGE_HOTWORDS_FILE") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hotwords.txt")


VISION_GRANT_S = 1800.0
"""A screen-capture grant lapses this long after he said it unless he says it again (JJ, call
(b), via magnus): consent he never revokes still ends. The orb going off ends it sooner (call (a))."""
VISION_SWEEP_S = 60.0
"""How often the serve revokes lapsed grants and deletes their captures on its own (server._vision_sweep_loop), so a
lapse takes back what was seen within a minute, not when consent is next touched (mizar, 2026-11-15)."""
VISION_BLACKLIST_DEFAULT = ("1password,bitwarden,keepass,lastpass,dashlane,proton pass,authenticator,"
                            "online banking,chase,wells fargo,bank of america,citibank,paypal,venmo,fidelity,"
                            "vanguard,schwab")
"""Window titles that stop a screen capture while visible (vision.py): password managers and money. Substrings,
case-insensitive. Refused, never redacted: a redaction that misses one field has leaked it (vela 2026-11-15)."""


def vision_blacklist() -> list[str]:
    return [p.strip() for p in (_env("COMMAND_BRIDGE_VISION_BLACKLIST") or VISION_BLACKLIST_DEFAULT).split(",")
            if p.strip()]


VISION_WATCH_WINDOW_S = 600.0
"""Keep an eye (JJ; vela): a watch wakes its lane at most
vision_watch_wakes() times in this window, however often the picture changes."""


def vision_watch_distance() -> int:
    """How far apart (bits of 64) two pictures' difference hashes must be to count as a change. vela's starting value
    10; COMMAND_BRIDGE_VISION_WATCH_DISTANCE tunes it."""
    try:
        return max(1, min(63, int(_env("COMMAND_BRIDGE_VISION_WATCH_DISTANCE", "10"))))
    except ValueError:
        return 10


def vision_watch_wakes() -> int:
    """At most this many wakes per VISION_WATCH_WINDOW_S per watch (vela's start: 6); COMMAND_BRIDGE_VISION_WATCH_WAKES."""
    try:
        return max(1, int(_env("COMMAND_BRIDGE_VISION_WATCH_WAKES", "6")))
    except ValueError:
        return 6


def vision_keep() -> int:
    try:
        return max(1, int(_env("COMMAND_BRIDGE_VISION_KEEP", "50")))
    except ValueError:
        return 50


def vision_max_age_s() -> float:
    """How long a screen capture may live (COMMAND_BRIDGE_VISION_MAX_AGE_H, default 6 h): pruned at serve start, on each
    capture and on revoke. A count alone kept old captures of his screen indefinitely (mizar, 2026-11-15)."""
    try:
        return max(0.01, float(_env("COMMAND_BRIDGE_VISION_MAX_AGE_H", "6"))) * 3600
    except ValueError:
        return 6 * 3600.0


def hotword_names_file() -> str:
    """The MEASURED include list of agent names to bias toward: one roster name per line, `#` comments
    ignored. COMMAND_BRIDGE_HOTWORD_NAMES_FILE, or `hotwords-names.txt` at the repo root."""
    return _env("COMMAND_BRIDGE_HOTWORD_NAMES_FILE") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hotwords-names.txt")


def corrections_file() -> str:
    """The post-ASR correction map (corrections.py): COMMAND_BRIDGE_CORRECTIONS_FILE, or `corrections.json` at the
    repo root. vela, 2026-11-15 14:30: his measured mishearings are corrected here, context-bound, because beam plus
    hotwords inserted names he never said. An empty value in .env means the default; a path to nothing corrects
    nothing."""
    return _env("COMMAND_BRIDGE_CORRECTIONS_FILE") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "corrections.json")


def _phrase_lines(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return [ln.strip() for ln in fh if ln.strip() and not ln.strip().startswith("#")]
    except OSError:
        return []


def hotword_names() -> list[str]:
    """Agent names to bias toward: the measured include list, kept only while the agent is on the roster, as
    the recogniser should write them (capitalised). procyon, 2026-11-14 (vela 13:42): roster names are
    CANDIDATES, biased only once measured misheard — boosting a name already heard right inserts it on short
    turns ("Claude Claude Claude", hotwords.txt, 2026-08-31)."""
    roster = {str(n).lower() for n in _roster_agents()}
    out: list[str] = []
    for n in _phrase_lines(hotword_names_file()):
        # A NAME, never hotword syntax (mizar, 2026-11-14): sherpa reads ':' as a per-phrase score and '/' in a
        # line, so a roster key carrying either is refused rather than passed to the decoder as syntax.
        if not _HOTWORD_NAME.match(n):
            continue
        if n.lower() in roster and n.capitalize() not in out:
            out.append(n.capitalize())
    return out


_HOTWORD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9' -]{0,39}$")


def hotword_candidates() -> list[str]:
    """Roster names not in the measured include list: what a measurement could add next."""
    have = {n.lower() for n in _phrase_lines(hotword_names_file())}
    return sorted(str(n).lower() for n in _roster_agents() if str(n).lower() not in have)


_PHRASES_CACHE: dict = {"key": None, "value": ""}


def hotword_phrases() -> str:
    """Every phrase to bias toward, newline-joined: the curated `hotwords.txt`, then the measured agent names
    not already in it. Re-read whenever one of the three files changes (their mtimes are the key), so a roster
    change reaches the next final decode without a restart."""
    paths = (hotwords_file(), hotword_names_file(), roster_path() or "")
    key = []
    for p in paths:
        try:
            key.append((p, os.path.getmtime(p)) if p else (p, None))
        except OSError:
            key.append((p, None))
    if _PHRASES_CACHE["key"] == key:
        return _PHRASES_CACHE["value"]
    curated = _phrase_lines(hotwords_file())
    seen = {c.lower() for c in curated}
    value = "\n".join(curated + [n for n in hotword_names() if n.lower() not in seen])
    _PHRASES_CACHE.update(key=key, value=value)
    return value


def hotwords_score() -> float:
    """How hard to bias toward a hotword on final decodes. 2.0, measured on his voice as the point
    that fixes his terms without the repetition artefact a higher score produces on overlapping
    phrases. Falls back to 2.0 on a non-numeric override rather than raising."""
    try:
        return float(_env("COMMAND_BRIDGE_HOTWORDS_SCORE", "2.0"))
    except ValueError:
        return 2.0


def parakeet_biasing():
    """Contextual-biasing config for Parakeet ({bpe_vocab, score}), or None to stay on plain greedy decoding.

    Two things have to line up before biasing is even expressible, and any gap means None so the
    engine is byte-identical to what it was before this existed:

      - a **bpe.vocab** inside the model dir, which sherpa needs to tokenise a hotword phrase the
        way the model itself would — the checkpoint ships only `tokens.txt`, so this is the file
        extracted from NVIDIA's `.nemo` on 2026-08-31 (the July "dead end" was exactly its absence);
      - **modified_beam_search**, which the caller selects because greedy cannot use hotwords.

    Score defaults to 2.0 — measured on his own voice as the point that fixes Codex/Grok/his
    name without the repetition artefact a higher score produces on overlapping phrases.
    """
    import os

    d = parakeet_dir()
    if not d:
        return None
    bpe = os.path.join(d, "bpe.vocab")
    if not os.path.isfile(bpe):
        return None
    # The phrases are NOT part of whether biasing is on (mizar, 2026-11-14): the decoder reads the current list,
    # `hotword_phrases()`, on every final decode, so a list that empties stops biasing and one that fills starts
    # it, with no reload. They ride per stream, FINAL decodes only — never the live preview, where a short
    # partial over-boosts a hotword into "Claude Claude Claude" (measured 2026-08-31).
    return {"bpe_vocab": bpe, "score": hotwords_score()}


def parakeet_hotwords():
    """The old name, kept for any caller outside the package: `parakeet_biasing()`."""
    return parakeet_biasing()


def whisper_model() -> str:
    """base.en, not small.en. Benchmarked on this machine over a 3 s utterance:

        small.en  2.64 s  (RTF 0.88)
        base.en   0.86 s  (RTF 0.28)   <- default
        tiny.en   0.43 s  (RTF 0.14)

    All three transcribed the test utterance identically, so small.en was buying nothing but
    latency. Drop to tiny.en if you want faster still and can accept more errors on hard audio;
    raise to small.en only if base starts making mistakes that matter.
    """
    return _env("COMMAND_BRIDGE_WHISPER_MODEL", "base.en")


def asr_beam_size() -> int:
    """Beam width. Benchmarked as near-irrelevant to speed here (0.88 vs 0.92 RTF) — model
    size dominates by ~3x — so this stays at 1 rather than being a tuning knob anyone reaches
    for expecting a win."""
    try:
        return max(1, int(_env("COMMAND_BRIDGE_ASR_BEAM", "1")))
    except ValueError:
        return 1


def tts_backend() -> str:
    """`piper` when both a voice and an engine to play it are present, else `sapi`.

    THE SAME RULE `asr_engine` HAS USED ALL ALONG, and the asymmetry between them was a real
    defect. ASR upgraded itself the moment Parakeet was downloadable; TTS returned a hardcoded
    "sapi" no matter what was installed. So `command-bridge setup` could install Piper, download a
    neural voice, report `ok: true` on every step — and leave synthesis on the robotic system
    voice, with `describe` still calling setup "one command to make a fresh install fully
    capable". Found by a cold-start audit that had to infer `config set COMMAND_BRIDGE_TTS piper`
    by analogy with the ASR remedy, because nothing in the tool ever named it.

    Both halves are required for the same reason they are in `asr_engine`: selecting on the voice
    file alone would flip an install with no `piper` package onto a backend that cannot load,
    moving the failure from the download to the first spoken word.

    An explicit COMMAND_BRIDGE_TTS still wins — naming a backend earns you its error rather than a
    silent substitution — and `sapi` remains the answer when nothing better is installed.
    """
    forced = _env("COMMAND_BRIDGE_TTS").lower()
    if forced:
        return forced
    usable = piper_voice() and (
        (piper_inprocess() and have_module("piper")) or bool(piper_bin())
    )
    return "piper" if usable else "sapi"


def kokoro_cannot_start() -> str | None:
    """Why the kokoro voice can't run in this interpreter, or None. Only when kokoro is the backend.

    A server on the wrong python used to come up healthy and drop every `say` (2026-11-09). Kokoro has
    no fallback, so there is no degraded server worth starting."""
    if tts_backend() != "kokoro":
        return None
    if not have_module("kokoro_onnx"):
        return f"the kokoro-onnx package is not importable by {sys.executable}"
    missing = [n for n, p in (("kokoro-v1.0.onnx", kokoro_model()), ("voices-v1.0.bin", kokoro_voices_bin())) if not p]
    if missing:
        return f"{' and '.join(missing)} not found in {models_dir()}"
    broken = kokoro_import_error()
    return f"kokoro-onnx is installed for {sys.executable} but won't import: {broken}" if broken else None


def kokoro_import_error() -> str | None:
    """Why `import kokoro_onnx` (and the onnxruntime it loads) fails in this interpreter, or None.

    `have_module` only finds the package: a broken onnxruntime (a DLL that won't load, a missing dependency) passed
    it, the server came up, and the first `say` was lost (vela, 2026-11-13). The server imports it anyway to speak,
    so doing it before serving costs nothing it wouldn't spend."""
    try:
        import kokoro_onnx  # noqa: F401
        import onnxruntime  # noqa: F401
    except Exception as exc:   # noqa: BLE001 — any failure to load is the answer, an ImportError or a DLL's OSError
        return f"{type(exc).__name__}: {exc}"
    return None


def module_import_error(*names: str) -> str | None:
    """Why importing these modules fails in this interpreter, or None: `kokoro_import_error`'s check, for the engines
    that hear him. Found is not loadable (a DLL that won't load, a missing dependency)."""
    import importlib
    try:
        for name in names:
            importlib.import_module(name)
    except Exception as exc:   # noqa: BLE001 — any failure to load is the answer
        return f"{type(exc).__name__}: {exc}"
    return None


def asr_forced() -> str:
    """The engine COMMAND_BRIDGE_ASR names ("parakeet" or "whisper"), or "" when it is chosen automatically."""
    forced = _env("COMMAND_BRIDGE_ASR").lower()
    return forced if forced in ("parakeet", "whisper") else ""


def asr_cannot_start() -> str | None:
    """Why the transcriber he relies on can't run in this interpreter, or None (magnus: "The
    broken install that loses his first word counts as broken = refuse").

    Parakeet is relied on once it is set up: named by COMMAND_BRIDGE_ASR, or its model on disk. Then sherpa-onnx must
    load. Before, a model with no runtime quietly picked whisper, and a runtime that wouldn't load failed at his first
    word. Whisper (a core dependency) must load when it is the engine. With no Parakeet set up, whisper is a soft
    fallback, said aloud once per start (degraded.py), not refused."""
    model = parakeet_dir()
    engine = asr_forced() or ("parakeet" if model else "whisper")
    if engine == "parakeet":
        if not model:
            return f"COMMAND_BRIDGE_ASR=parakeet but no Parakeet model in {models_dir()}"
        if not have_module("sherpa_onnx"):
            return f"the Parakeet model is in {model} but sherpa-onnx is not importable by {sys.executable}"
        broken = module_import_error("sherpa_onnx")
        return f"sherpa-onnx is installed for {sys.executable} but won't import: {broken}" if broken else None
    if not have_module("faster_whisper"):
        return f"faster-whisper is not importable by {sys.executable}"
    broken = module_import_error("faster_whisper")
    return f"faster-whisper is installed for {sys.executable} but won't import: {broken}" if broken else None


def extra_allow_cidrs() -> tuple[str, ...]:
    raw = _env("COMMAND_BRIDGE_ALLOW_CIDRS")
    return tuple(c.strip() for c in raw.split(",") if c.strip())


def trusted_proxies() -> tuple[str, ...]:
    """Empty by default — see ai-docs/reference/security.md. An empty tuple means
    X-Forwarded-For is ignored entirely and the direct TCP peer decides."""
    raw = _env("COMMAND_BRIDGE_TRUSTED_PROXIES")
    return tuple(c.strip() for c in raw.split(",") if c.strip())


def public_url() -> str:
    """The https URL a phone actually opens, when something outside this tool is forwarding to it.

    A WAY TO ASSERT WHAT CANNOT BE DETECTED. `status.phone.ready` is derived from the bind host,
    and every working way to reach a phone — ngrok, `tailscale serve`, cloudflared, any reverse
    proxy — forwards from LOOPBACK. So the field was false on a tunnel that had been working for
    hours, and the remedy beside it told the owner to go and do the thing he had already done.
    A remedy that survives being followed is a remedy people stop reading.

    ngrok is detected directly from its local agent API, so it needs no setting. Everything else
    is invisible from in here: the forwarder is a separate process with no common interface, and
    guessing from an open socket would be a different claim than the one being made. Setting this
    says "I have fronted this port, and here is the URL" — which is the one fact the tool cannot
    learn and the operator always knows.

    It changes no behaviour beyond the verdict. Nothing binds to it and nothing routes through it.
    """
    return _env("COMMAND_BRIDGE_PUBLIC_URL").strip()


# ------------------------------------------------------------------------ the colony tab
#
# Tokens Not Included is a separate app; the page's colony tab reaches it through `/tni/` (server.py).
DEFAULT_TNI_URL = "http://127.0.0.1:8790"
TNI_CONNECT_TIMEOUT_S = 1.0     # local: a port nobody listens on must not hold the tab (Windows retries for 2 s)
TNI_TOTAL_TIMEOUT_S = 30.0      # long enough for the art over a phone's tunnel; bounds a hung TNI
TNI_STREAM_IDLE_S = 300.0       # an event stream through /tni/ has no total bound; silent this long between events, it ends
TNI_DOWN_RETRY_MS = 3000        # how often the "isn't running" page checks whether it came back
TNI_ART_CACHE_S = 300           # switching tabs must not re-download its art; a redraw lands within this
# Shown on that page, for the person at the keyboard. CB runs a start command itself only when one is set,
# COMMAND_BRIDGE_COMPANION_CMD below (JJ: "I would like TNI to start together with
# Command Bridge." · "Always."); unset, starting TNI stays his, by this line.
TNI_START_COMMAND = "<tokens-not-included checkout>/scripts/serve.ps1"
COMPANION_RESTART_S = 60.0
"""At most one companion start per this long, whatever asked (the serve's start, a refused `/tni/` request): a
companion that dies as it starts mustn't be relaunched on every request of the colony tab's 3 s retry. It is also the
STARTING LEASE every one of CB's own starts writes (companion.py), so a CB restart inside it keeps it."""
COMPANION_LEASE_DEFAULT_S = 120.0
"""How long `command-bridge companion starting` holds the watch off when no `--for` is given: a restart of the companion
by someone else (TNI's serve.ps1). Its port stayed refused ~20 s through a serve.ps1 restart (TNI itself binds
within ~1 s, regulus, so the gap is before its node is up; being timed); the lease ends early
the moment it answers, so this only bounds a start that never comes up."""
COMPANION_LEASE_MAX_S = 600.0
"""The longest lease the CLI takes: a mistyped `--for 6000` would leave a crashed companion down for over an hour."""


def tni_url() -> str:
    """Where the colony tab's app listens, with no trailing slash."""
    return (_env("COMMAND_BRIDGE_TNI_URL").strip() or DEFAULT_TNI_URL).rstrip("/")


def companion_cmd() -> str:
    """The command that starts the app beside this one (here Tokens Not Included's page server), as one line, or
    empty: nothing is started. Its health is `tni_url()` answering (companion.py). A scratch run never starts his
    companion from the settings file: only a command its own process names (`_live_setting`, mizar)."""
    return _live_setting("COMMAND_BRIDGE_COMPANION_CMD").strip()


def companion_argv() -> list[str]:
    """`companion_cmd` as argv, the program resolved on PATH, as `agents_argv` does."""
    return _argv_of(companion_cmd())


# ------------------------------------------------------------------------ the gatherer's sunflower
#
# The repo canvas's `sunflower ²` tab draws from the gatherer's `GET /entities` (TNI spec 005), proxied by
# `GET /fleet/gatherer` (server.py), so the two sunflowers can be compared (JJ).
DEFAULT_GATHERER_URL = "http://127.0.0.1:8792"
GATHERER_TIMEOUT_S = 3.0        # local and a 300 KB document: past this the gatherer is hung, and the tab says so.
#                                 The WHOLE fetch, connect to last byte: a per-read timeout let a gatherer sending one
# byte a second hold the board's fetch for minutes (the stage-2 verifier).
GATHERER_REFRESH_S = 1.0        # the board's document is fetched again once it is this old (the push is every 2 s)
GATHERER_STALE_S = 10.0         # the push draws the last good document up to this old, then fleet.py's parser
BOARD_REUSE_MAX_S = 60.0        # a board built from an unchanged gatherer document is reused at most this long: git (a
#                                 commit made by hand) and the window's cutoff move with no change to the document, so
#                                 a ring or a 24 h edge is at most this late; the alert tick (every 16 s) builds 1 in 4


def herdr_exe() -> str | None:
    """The herdr every pane list and pane read runs (fleet._herdr_run): COMMAND_BRIDGE_HERDR when set, else `herdr` on
    PATH. On an ISOLATED run, only one the process itself names (`_live_setting`), never PATH's: herdr's panes are his
    live agents, and a rig never reads his real data (vela, after procyon's fleet-digest probe on a
    scratch serve could still call `herdr pane list`: herdr is installed in two PATH folders, and removing one left the
    other). A name is resolved on PATH, a path is used as it is.

    RESOLVED ONCE, NOT ON EVERY CALL: every pane list and pane read asks, and `shutil.which` walks PATH with a disk
    check per folder (a profile of the running server found these checks among its busy samples). The answer is kept
    for the same setting, isolation and PATH; a kept path that has gone from disk is looked up again."""
    named = _live_setting("COMMAND_BRIDGE_HERDR").strip()
    iso = isolated()
    key = (named, iso, os.environ.get("PATH", ""))
    hit = _HERDR_CACHE.get(key, _MISS)
    if hit is not _MISS and (hit is None or os.path.exists(hit)):
        return hit
    if named:
        found: str | None = shutil.which(named) or named
    elif iso:
        found = None
    else:
        found = shutil.which("herdr")
    _HERDR_CACHE.clear()
    _HERDR_CACHE[key] = found
    return found


_MISS = object()
_HERDR_CACHE: dict = {}


def gatherer_url() -> str:
    """Where the agent-state gatherer serves its contract (`/entities`), with no trailing slash. Empty on an isolated
    run that named none (`isolated`): the default is his live gatherer, which a scratch run never reads."""
    url = _live_setting("COMMAND_BRIDGE_GATHERER_URL").strip()
    if not url and isolated():
        return ""
    return (url or DEFAULT_GATHERER_URL).rstrip("/")


# Where the board's per-file and per-command totals come from (TNI spec 005 stage 2, "migrate"). JJ:
# "Everything from the session logs without the need for a hook" -- the gatherer is the one reader of the
# session logs, and `fleet.cached_board` (the repo canvas, the cards, the dots, `command-bridge fleet`) reads its
# `/entities`. fleet.py's own parser stays for this stage: it is the fallback while the gatherer is down, and the
# comparison beside it (AC8). Stage 3 removes it.
FLEET_SOURCES = ("gatherer", "fleet")
GATHERER_RETRY_S = 10.0
"""After a failed `/entities` fetch the board reads fleet.py's parser this long before trying the gatherer again, so a
hung gatherer costs one GATHERER_TIMEOUT_S per 10 s, not one per broadcast (FLEET_REFRESH_S, 2 s)."""
FLEET_COMPARE_EVERY_S = 0.0
"""How often the server, reading the gatherer, also reads the logs with fleet.py and logs the per-lane comparison
(spec 005 AC8). OFF in the server (0): a full read of every lane's 24 h window took 19 s of pure-Python parsing (one
lane alone 168 MB past the tail cap) and, sharing the GIL, starved the event loop every 5 minutes, so the canvas
stopped loading (JJ: "Now your canvas is empty."). The comparison runs out of process instead:
`scripts/fleet_compare.py` samples densely for AC8's 10 minutes."""


def fleet_source() -> str:
    """`gatherer` (default) or `fleet`. Anything else reads as the default rather than failing the board: the board
    is the home view, and `config show` names the value in force."""
    if not gatherer_url():
        return "fleet"   # an isolated run with no gatherer of its own: fleet.py's parser, on the scratch registry
    v = _env("COMMAND_BRIDGE_FLEET_SOURCE").strip().lower()
    return v if v in FLEET_SOURCES else FLEET_SOURCES[0]


def fleet_compare_log() -> str:
    """The AC8 comparison log: one JSON line per lane per comparison. Local, beside the hidden repos."""
    return os.path.join(session_dir(), ".agent-fleet", "compare.jsonl")


def agents_cmd() -> str:
    """The command that starts the agent-state gatherer (TNI spec 002 FR12), as one line. Set wins;
    else `node` on the TNI checkout's `dist/agents.js` when it exists; else `tni-agents` on PATH; else
    empty (nothing to start, and the agent state reads unavailable until something else starts it)."""
    set_ = _live_setting("COMMAND_BRIDGE_AGENTS_CMD").strip()
    if set_:
        return set_
    if isolated():
        return ""        # a scratch run never starts his gatherer, which reads his live session logs
    if os.path.isfile(DEFAULT_TNI_AGENTS_JS):
        return f"node {DEFAULT_TNI_AGENTS_JS}"
    return "tni-agents" if shutil.which("tni-agents") else ""


def agents_argv() -> list[str]:
    """`agents_cmd` split into argv, the program resolved on PATH (an npm `tni-agents` is a `.cmd`
    shim, which a bare CreateProcess never finds). Quotes group a path with spaces."""
    return _argv_of(agents_cmd())


def _argv_of(line: str) -> list[str]:
    """One command line as argv: quotes group a path with spaces, the program resolved on PATH. Empty for empty."""
    import shlex

    if not line:
        return []
    argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in "\"'" else a
            for a in shlex.split(line, posix=False)]
    exe = shutil.which(argv[0])
    return [exe or argv[0], *argv[1:]]


# ------------------------------------------------------------------------ piper
#
# Resolution lives here rather than in tts.py because AGENTS.md convention 5 says tunables live
# in config with their reason. The practical payoff is that `piper` stops needing three env vars
# threaded through every call: the binary and the voice are both DERIVABLE from the checkout.


def piper_voices() -> list:
    """Piper voice NAMES installed in the models dir.

    A Piper voice is an `.onnx` **plus a sidecar `.onnx.json`** describing its phonemes and
    sample rate; piper refuses to load one without the other. Requiring the sidecar is therefore
    not a heuristic, it is the format — and it is what keeps unrelated ONNX models that share the
    directory (the titanet speaker embedder the voiceprint gallery uses) out of `command-bridge voices`,
    where they read as a voice you could select and then fail at synthesis time.
    """
    d = models_dir()
    if not os.path.isdir(d):
        return []
    names = []
    for f in os.listdir(d):
        if f.endswith(".onnx") and os.path.isfile(os.path.join(d, f + ".json")):
            names.append(f[:-5])
    return sorted(names)


DEFAULT_KOKORO_VOICE = "bm_daniel"
"""Which Kokoro voice speaks when nothing names one.

Daniel is one of the two the owner picked when he auditioned all six (the other was `bf_emma`).
Same role `DEFAULT_PIPER_VOICE` plays: it is what lets `COMMAND_BRIDGE_TTS=kokoro` be the only
setting a Kokoro session needs."""

KOKORO_SR = 24000
"""Kokoro synthesizes at 24 kHz, NOT the 22.05 kHz `TTS_SR` that SAPI and Piper share.

Not a constant to "fix" by resampling: every backend already returns its own rate alongside the
audio and every caller threads that rate through, so the honest thing is to carry 24 kHz to the
sink rather than degrade it on the way out."""

KOKORO_SPEED_MAX = 2.0
"""Kokoro's OWN speed ceiling, which is lower than this project's `SPEED_MAX` of 2.5.

`kokoro_onnx.Kokoro.create` opens with `assert speed >= 0.5 and speed <= 2.0`, so a persisted
2.5 does not come back slightly-too-fast — it raises an `AssertionError` deep inside the package
and every reply fails. That is a latent crash rather than a tuning question: the value is
*already accepted and written to disk* by `command-bridge rate --speed 2.5`, which validates
against `SPEED_MAX`, and the backend it will be handed to only exists on some installs.

**Why this is a per-backend ceiling and not a lower `SPEED_MAX`.** Piper accepts 2.5 and the
owner uses high speeds deliberately — dropping the global maximum to satisfy Kokoro would take a
setting away from the backend that handles it fine, to fix a limit that belongs to the other one.
So the clamp lives at the Kokoro boundary, the same place `length_scale_for` contains piper's
inverted unit."""


def kokoro_speed(speed: float) -> float:
    """Clamp a project speed to what Kokoro will actually accept.

    Clamping rather than raising, because the alternative is a reply that fails outright when a
    slightly-slower one would have been fine — and the caller is usually the server, mid-sentence.
    Since spec 039 the backend asks `kokoro_speed_plan` instead, which never gets near this."""
    return max(SPEED_MIN, min(KOKORO_SPEED_MAX, float(speed)))


KOKORO_NATIVE_SPEED_MAX = 1.3
"""The fastest the Kokoro MODEL is ever asked to speak (spec 039). Anything faster is a time-stretch
of its audio, not a faster model.

**Why not just let the model go to 2.0.** A model asked for speed compresses unevenly, and the
shortest, quietest sounds lose first: measured 2026-10-09 at 2.0, "Atlas finished..." came back as
"has finished..." and "The API" lost "The" (Parakeet as the judge) — the sentence-opening consonants
`tts._articulate` was written about. JJ heard every consonant at 1.25. A time-stretch
compresses every sound by the same factor, so the consonant the model made at 1.3 survives."""


def kokoro_speed_plan(speed: float) -> tuple[float, float]:
    """`(native, stretch)` for a project speed: the model runs at `native` (never above
    KOKORO_NATIVE_SPEED_MAX), and its audio is time-stretched by `stretch` (1.0 = untouched), so
    `native * stretch` is the speed asked for, up to SPEED_MAX."""
    speed = max(SPEED_MIN, min(SPEED_MAX, float(speed)))
    native = min(speed, KOKORO_NATIVE_SPEED_MAX)
    return native, (speed / native if speed > native else 1.0)


KOKORO_TIMESTAMPED_MODEL = "kokoro-v1.0-timestamped.onnx"
"""The export that returns per-token durations beside the waveform (spec 020).

**Preferred over the plain export because it is the same weights.** Measured 2026-08-26 on this
machine: identical inputs produce audio with `max abs diff 0.0` against `kokoro-v1.0.onnx`, so
choosing it costs nothing in sound and buys the schedule `say --timings` reports. When it is
absent the plain model still loads and timings are reported as unavailable rather than estimated.

⚠ **It is NOT a drop-in for `kokoro_onnx.Kokoro.create`.** It names its first input `input_ids`
rather than `tokens`, and on that branch kokoro-onnx 0.5.0 sends `speed` as `np.int32` — so a
1.2 becomes 1 and every reply is silently slower. The resident backend issues its own model call
for exactly this reason; see `tts._ResidentKokoro`."""


def kokoro_model() -> str:
    """Path to the Kokoro `.onnx`, or "" if it is not on disk.

    Kokoro is ONE model plus ONE voice pack, a different shape from Piper's one-file-per-voice.
    So there is no directory scan here: the voices live inside `kokoro_voices_bin()` and only the
    loaded model can enumerate them.

    **The timestamped export wins when both are present** — same audio, plus the durations. An
    explicit `COMMAND_BRIDGE_KOKORO_MODEL` still outranks both, so pinning a specific file remains
    possible.
    """
    explicit = _env("COMMAND_BRIDGE_KOKORO_MODEL")
    if explicit:
        return explicit
    # ONE DEFINITION OF WHICH MODEL IS LIVE. `doctor`, `status` and the loader all read this, and
    # they were briefly allowed to disagree — the backend loading the timestamped export while
    # `doctor` reported the plain one. A tool that misreports what it is running is the specific
    # failure a runtime check (`doctor`, then a real `say`) exists to catch.
    for name in (KOKORO_TIMESTAMPED_MODEL, "kokoro-v1.0.onnx"):
        path = os.path.join(models_dir(), name)
        if os.path.isfile(path):
            return path
    return ""


def kokoro_timestamped_model() -> str:
    """Path to the durations-bearing export, or "" if it is not on disk (spec 020).

    ⚠ **This file is NOT a drop-in for `kokoro_onnx.Kokoro.create`, and the failure is loud.**
    Measured 2026-08-26:

        InvalidArgument: Unexpected input data type. Actual: (tensor(int32)), expected: (tensor(float))

    It names its first input `input_ids`, and on that branch kokoro-onnx 0.5.0 sends `speed` as
    `np.int32` while the graph declares it float — so every reply raises instead of speaking.
    `tts._ResidentKokoro` issues its own model call for exactly this reason and takes that path
    only when the loaded graph reports durations. **Preferring this export was held back until
    that caller existed**, because flipping it first would have armed a tunnel that went silent on
    its next restart.
    """
    path = os.path.join(models_dir(), KOKORO_TIMESTAMPED_MODEL)
    return path if os.path.isfile(path) else ""


def kokoro_voices_bin() -> str:
    """Path to the Kokoro voice pack (`voices-v1.0.bin`), or "" if absent.

    Required as well as the model: the `.onnx` alone synthesizes nothing, because a voice is a
    style vector looked up in this file. Model-without-pack is a real state — the same
    engine-without-model trap `download` already warns about — so both are checked separately.
    """
    explicit = _env("COMMAND_BRIDGE_KOKORO_VOICES")
    if explicit:
        return explicit
    path = os.path.join(models_dir(), "voices-v1.0.bin")
    return path if os.path.isfile(path) else ""


DEFAULT_PHONON_VOICE = "Edwin"
"""His pick by ear, over Piper's alan and Pocket TTS, at his listening speed: "I like Edwin." A British
male voice from Phonon's catalog."""


def phonon_voice() -> str:
    """The default Phonon voice NAME: a voice of the checkpoint or of Phonon's voice catalog."""
    return _env("COMMAND_BRIDGE_PHONON_VOICE") or DEFAULT_PHONON_VOICE


def phonon_model() -> str:
    """The Phonon model: a local directory, or `hf://owner/name[@revision]`. Empty means the `ptts` package's own
    default (phonon-31m-en, Apache-2.0), downloaded once on first use and cached."""
    return _env("COMMAND_BRIDGE_PHONON_MODEL")


def kokoro_voice() -> str:
    """The default Kokoro voice NAME — not a path, unlike `piper_voice()`.

    The asymmetry is the format's, not a design choice: a Piper voice IS a file, a Kokoro voice
    is a key inside one.
    """
    return _env("COMMAND_BRIDGE_KOKORO_VOICE") or DEFAULT_KOKORO_VOICE


KOKORO_LANGS = {"a": "en-us", "b": "en-gb", "e": "es", "f": "fr-fr", "h": "hi", "i": "it", "j": "ja", "p": "pt-br",
                "z": "cmn"}
"""The espeak language for each of Kokoro's voice prefixes, as the pack names them: `ef_dora` is Spanish, `zf_xiaobei`
Mandarin. A Spanish voice phonemized with English rules reads Spanish words as English ones."""


def kokoro_lang_for(voice: str) -> str:
    """Kokoro needs a language for phonemization, and it is derivable from the voice name.

    Kokoro names voices `<language><gender>_<name>`: `b` British, `a` American, `e` Spanish, `z` Mandarin
    (KOKORO_LANGS). Phonemizing a British voice with `en-us` rules makes the accent audibly slip, and a Spanish one
    with English rules reads every word wrong, so this is derived rather than left as one more setting to get wrong.
    An unknown prefix reads as en-us, as every voice did before the table.
    """
    return KOKORO_LANGS.get(voice[:1], "en-us")


SAY_LANGS = ("en", "es")
"""The languages `say --lang` takes. English is his voice as configured; Spanish is Kokoro's Spanish voice, his pick
(kokoro_voice_es)."""
DEFAULT_KOKORO_VOICE_ES = "em_alex"


def kokoro_voice_es() -> str:
    """The Kokoro voice for a clip in Spanish (`say --lang es`): his pick by ear among em_alex, ef_dora and em_santa,
    em_alex ("I like Alex", after hearing all three). English stays his voice as configured."""
    return _env("COMMAND_BRIDGE_KOKORO_VOICE_ES") or DEFAULT_KOKORO_VOICE_ES


def voice_for_lang(lang: str | None) -> str | None:
    """The voice a clip in `lang` is spoken with: None (the configured voice) for English or no language, the Spanish
    voice for `es`. Raises ValueError for any other, so a typo never speaks in the wrong voice."""
    if lang in (None, "", "en"):
        return None
    if lang == "es":
        return kokoro_voice_es()
    raise ValueError(f"unknown language {lang!r}: one of {', '.join(SAY_LANGS)}")


def speech_lang(voice: str | None) -> str:
    """The language the speech normaliser writes words in for a clip in Kokoro voice `voice` (two letters; None means
    the configured voice). Only kokoro has voices in another language: a caller on another backend uses English."""
    lang = kokoro_lang_for(voice or kokoro_voice())
    return "zh" if lang == "cmn" else lang[:2]


def piper_bin() -> str:
    """Path to the piper executable, or "" if it cannot be found.

    Order: explicit env > THIS interpreter's own scripts dir > the repo venv > PATH.

    The running interpreter comes first because `pip install command-bridge[piper]` puts
    `piper.exe` beside it, and that is by definition the copy this process's packages were
    installed with. It used to be missing from this list entirely, so a fully isolated
    installation still resolved a `piper.exe` belonging to some other Python on PATH — a
    cross-installation dependency inside a copy that had gone to the trouble of isolating
    everything else. Harmless only while the in-process path is preferred, which is not a
    guarantee worth resting on.

    PATH stays last for the original reason: a globally-installed piper of a different version
    should never silently beat the one installed alongside this package.
    """
    explicit = _env("COMMAND_BRIDGE_PIPER_BIN")
    if explicit:
        return explicit
    here = os.path.dirname(sys.executable)
    for candidate in (
        os.path.join(here, "piper.exe"),                      # this interpreter, Windows
        os.path.join(here, "piper"),                          # this interpreter, POSIX
        os.path.join(ROOT, "venv", "Scripts", "piper.exe"),   # Windows venv layout
        os.path.join(ROOT, "venv", "bin", "piper"),           # POSIX venv layout
    ):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("piper") or ""


def piper_inprocess() -> bool:
    """Load the piper voice into THIS process instead of spawning `piper.exe` per reply.

    On by default because the subprocess was the slowest thing in the whole loop by an order of
    magnitude. Measured on this machine, same voice, same text:

        subprocess   3.6 - 4.3 s   (a near-constant tax; ~3.5 s of it is process + model startup)
        in-process   0.17 - 0.58 s (scales with text length, which is the real synthesis cost)

    That is 7-26x, and it made TTS slower than transcription by more than 10x — Parakeet does its
    half in 0.23 s. The model loads once and is reused, so the tax is paid at `serve` time.

    Set COMMAND_BRIDGE_PIPER_INPROCESS=0 to go back to spawning the binary. Kept as an escape hatch because
    COMMAND_BRIDGE_PIPER_BIN may point at a non-Python piper (the C++ releases), for which the resident path
    is a different implementation, not the same one held open."""
    return (_env("COMMAND_BRIDGE_PIPER_INPROCESS", "1") or "1") not in ("0", "false", "no", "off")


def piper_voice() -> str:
    """Path to the default `.onnx` voice, or "" if the choice would be a guess.

    Returns a PATH, unlike the `--voice` flag which takes a NAME — see tts.resolve_voice for why
    the flag refuses paths (it is reachable over the tunnel, and a path turns text-to-speech into
    a file probe). This value is not caller-supplied, so it may be a path.
    """
    explicit = _env("COMMAND_BRIDGE_PIPER_VOICE")
    if explicit:
        return explicit
    d = models_dir()
    named = os.path.join(d, f"{DEFAULT_PIPER_VOICE}.onnx")
    if os.path.isfile(named):
        return named
    installed = piper_voices()
    # One installed voice is not a choice, so take it. Several is a choice, and guessing which
    # voice someone wants to hear is worse than saying "name one" — `command-bridge doctor` says how.
    return os.path.join(d, f"{installed[0]}.onnx") if len(installed) == 1 else ""


# ============================================================ the settings file
#
# THE PROBLEM THIS SOLVES. Before this existed, driving the tunnel with piper looked like:
#
#     COMMAND_BRIDGE_DIR=... COMMAND_BRIDGE_TTS=piper COMMAND_BRIDGE_PIPER_BIN=... COMMAND_BRIDGE_PIPER_VOICE=... python -c "import sys; ..."
#
# on EVERY call, because nothing persisted and the repo shipped a `.env.example` telling you to
# "copy to .env" that no code ever read. Four variables re-typed per invocation is not a
# configuration story, it is a ritual — and a ritual an agent performs from memory is a ritual it
# will eventually perform wrong.
#
# The format is `.env` rather than TOML or JSON deliberately:
#   * The repo already documents it (`.env.example`) and already gitignores it.
#   * Keys ARE environment variable names, so "env overrides file" needs no mapping layer —
#     it is one `setdefault` call and there is no second name for anything.
#   * Python 3.11's tomllib is READ-ONLY, so `command-bridge config set` would have needed a hand-rolled
#     TOML writer: a new way to corrupt a file, bought for no behaviour anyone asked for.

def env_file_default() -> str:
    """`<repo>/.env` in a checkout, `<user config dir>/.env` once installed.

    A function rather than the module-level constant this used to be: the answer depends on how
    the tool was installed, and a constant froze it at import time.
    """
    return _default_path(".env", kind="config")

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
"""What counts as a variable name when READING the file — the POSIX shell rule, permissive."""

_WRITABLE_KEY_RE = re.compile(r"^COMMAND_BRIDGE_[A-Z0-9_]+$")
"""What `command-bridge config set` is allowed to WRITE — strict, this tool's own namespace only.

Permissive on read, strict on write, and the asymmetry is the point: a file a human hand-edited
should not be second-guessed, but a machine writing into it must stay in its lane. An agent that
hallucinates `command-bridge config set PATH ""` should be refused, not obeyed."""

_LOAD_REPORT: dict = {}
"""What the last load_env_file() actually did, so `config show` can attribute each value to env
or file. Once a value is in os.environ the two are indistinguishable, so this has to be recorded
at load time or not at all."""


def env_file_path() -> str:
    """Where persisted settings live, or COMMAND_BRIDGE_ENV_FILE if pointed elsewhere.

    In a checkout: `<repo>/.env`, gitignored, for the same reason session logs are repo-local —
    settings that travel with the working tree need no per-machine setup, and a shared secret
    that never leaves it cannot be committed by accident. Installed: the per-user config
    directory, because there is no working tree to travel with.

    COMMAND_BRIDGE_ENV_FILE exists so tests can point somewhere disposable — a suite that reads the
    developer's real settings is not a suite, it's a mood.

    THE INSTALLED PATH IS SHARED BY EVERY INSTALLED COPY, which is how a wake name set by one
    agent turned up pre-applied in another copy's supposedly fresh environment. Preferences
    following the user is the intent; it stops being the intent when two tools disagree about
    whose preferences they are. `COMMAND_BRIDGE_HOME` scopes this too.
    """
    explicit = _env("COMMAND_BRIDGE_ENV_FILE")
    if explicit:
        return explicit
    home = home_dir()
    return os.path.join(home, ".env") if home else env_file_default()


def parse_env_text(text: str) -> dict:
    """Parse `.env` text into {KEY: value}. Never raises — a malformed line is skipped.

    Tolerant on purpose: this file is hand-edited, and refusing to start because line 12 has a
    stray word would be a worse failure than ignoring line 12. Anything skipped is reported by
    `command-bridge config show` under `ignored`, so nothing is silently swallowed.

    Understands: `#` comments, blank lines, an optional `export ` prefix, and values wrapped in
    matching single or double quotes. An unquoted value may carry a trailing ` # comment`;
    a quoted one may not, because inside quotes a `#` is just a character.
    """
    out: dict = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            comment = value.find(" #")
            if comment != -1:
                value = value[:comment].rstrip()
        out[key] = value
    return out


def read_env_file(path: str | None = None) -> dict:
    """{KEY: value} from the settings file, or {} if there isn't one."""
    path = path or env_file_path()
    try:
        with open(path, encoding="utf-8") as fh:
            return parse_env_text(fh.read())
    except OSError:
        return {}


def load_env_file(path: str | None = None) -> dict:
    """Apply the settings file to os.environ, NEVER overwriting a variable already set.

    Precedence is **process env > file > built-in default**, and that direction is the entire
    contract. A caller has to be able to override one setting for one invocation without editing
    a file every other session shares — scripts/e2e.py depends on exactly this, handing its child
    a COMMAND_BRIDGE_DIR/COMMAND_BRIDGE_TOKEN/COMMAND_BRIDGE_TTS triple that must beat whatever the developer has persisted.

    Idempotent: a second call is a no-op, because the first call is what set the variable.

    Returns a report rather than None so `config show` and `doctor` can explain themselves:
    which keys were applied, which the environment already shadowed, which lines were ignored.
    """
    global _LOAD_REPORT
    path = path or env_file_path()
    values = read_env_file(path)
    applied, shadowed, ignored = [], [], []
    for key, value in values.items():
        if not _ENV_NAME_RE.match(key):
            ignored.append(key)
            continue
        if key in os.environ:
            shadowed.append(key)
            continue
        os.environ[key] = value
        applied.append(key)
        # Back-compat (spec 001 FR4): a pre-rename .env carries VOICE_TUNNEL_* names. Populate the
        # new COMMAND_BRIDGE_* twin so EVERY reader sees it — including the few that read os.environ
        # directly rather than through _resolve_env — and warn once so the operator learns the name.
        if key.startswith(_LEGACY_PREFIX):
            new_key = _PREFIX + key[len(_LEGACY_PREFIX):]
            if new_key not in os.environ:
                os.environ[new_key] = value
                applied.append(new_key)
                if key not in _warned_legacy:
                    _warned_legacy.add(key)
                    print(f"[command-bridge] {key} in {path} is deprecated; use {new_key}",
                          file=sys.stderr)
    _LOAD_REPORT = {
        "file": path,
        "exists": os.path.exists(path),
        "applied": applied,
        "shadowed": shadowed,
        "ignored": ignored,
    }
    return dict(_LOAD_REPORT)


def load_report() -> dict:
    """What the last load_env_file() did. {} if it was never called this process."""
    return dict(_LOAD_REPORT)


def validate_setting(key: str, value: str) -> None:
    """Refuse a key/value that must not reach a file on disk. Raises ValueError with a remedy.

    The threat model is a hallucinating caller, not a hostile one (see "Rewrite Your CLI for AI
    Agents", pattern 4: treat agents like untrusted API users). A newline in a value would forge
    an extra setting on the next line; a control character would produce a file that reads back
    as something no one wrote; a stray quote would be re-parsed as a delimiter. All three are
    cheap to reject and expensive to debug.
    """
    if not _WRITABLE_KEY_RE.match(key or ""):
        raise ValueError(
            f"{key!r} is not a settable key. `command-bridge config set` writes only this tool's own "
            f"namespace: an upper-case name starting with COMMAND_BRIDGE_ (e.g. COMMAND_BRIDGE_TTS). "
            f"Run `command-bridge config show` for the full list."
        )
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError(
            "a setting value cannot contain a newline or control character — it would forge a "
            f"second setting on the next line of {env_file_path()}"
        )
    if '"' in value or "'" in value:
        raise ValueError(
            "a setting value cannot contain a quote character; the reader treats quotes as "
            f"delimiters. Edit {env_file_path()} by hand if you really need one."
        )


def _format_env_value(value: str) -> str:
    """Quote only when the reader would otherwise mis-read it — bare values stay readable."""
    if value == "" or value != value.strip() or any(c in value for c in " \t#"):
        return f'"{value}"'
    return value


def _line_key(line: str) -> str:
    """The key a raw line assigns, or "" — used to find the line to replace."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ""
    if stripped.startswith("export "):
        stripped = stripped[len("export "):].lstrip()
    key, sep, _ = stripped.partition("=")
    return key.strip() if sep else ""


_HEADER = (
    "# command-bridge settings. Gitignored. Read automatically by every `command-bridge` command.\n"
    "# Process environment variables override anything here.\n"
    "# Managed by `command-bridge config set` / `command-bridge config unset`; hand-editing is fine too.\n"
)


def write_setting(key: str, value: str | None, path: str | None = None) -> dict:
    """Set (or, with value=None, remove) one key in the settings file, in place.

    Rewrites line by line instead of dumping a parsed dict, so comments, ordering and any
    hand-written key survive. A config file that loses its comments the first time a tool touches
    it is a config file people stop letting tools touch.
    """
    path = path or env_file_path()
    if value is not None:
        validate_setting(key, value)
    elif not _WRITABLE_KEY_RE.match(key or ""):
        raise ValueError(f"{key!r} is not a settable key (upper-case, COMMAND_BRIDGE_ prefix)")

    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        existed = True
    except OSError:
        lines = _HEADER.splitlines()
        existed = False

    new_line = None if value is None else f"{key}={_format_env_value(value)}"
    out, replaced = [], 0
    for line in lines:
        if _line_key(line) == key:
            replaced += 1
            if replaced == 1 and new_line is not None:
                out.append(new_line)
            # Later duplicates are dropped: the reader keeps the LAST occurrence, so leaving
            # them would mean the file says one thing and the process does another.
            continue
        out.append(line)
    if new_line is not None and replaced == 0:
        out.append(new_line)

    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out).rstrip("\n") + "\n")
    return {
        "file": path,
        "created": not existed,
        "key": key,
        "action": "unset" if value is None else "set",
        "replaced": replaced,
    }


# -------------------------------------------- the two tunables that live in cli.py
#
# `COMMAND_BRIDGE_WATCH_MAX_S` and `COMMAND_BRIDGE_WATCH_DISCONNECTED_MAX_S` are read by the watch
# backoff, which lives in `cli.py` beside the constants it caps — and it belongs there, because
# the ladder, the `describe` copy that publishes it and the arithmetic that generates that copy
# are one unit. The registry below still has to resolve them, so the resolver DELEGATES rather
# than reimplementing: it calls the very function the ladder calls, so `config show` cannot
# publish a ceiling the code does not use. Three hand-written copies of one of these caps already
# drifted three ways; a fourth living in the settings register would be the worst of them.
#
# The import is inside the functions because `cli` imports `config` — a module-scope import here
# would be a cycle. Nothing calls these at import time (`describe` reads only the `what` strings),
# so the deferred cost is paid once, by `config show` / `config get`.


def watch_backoff_max_s() -> float:
    """The `watch` backoff ceiling, override applied — READ FROM THE LADDER, not recomputed.

    Reports the REACHABLE cap (`cli.WATCH_BACKOFF_MAX_S`), which is the path a normal quiet watch
    takes. `COMMAND_BRIDGE_WATCH_MAX_S` replaces the unreachable cap as well, and the two constants
    are the same 540 s today, so one number answers for both — but they are separate constants on
    purpose, and if they ever diverge this value is the connected one.
    """
    from . import cli

    return cli._backoff_cap(reachable=True)


def watch_disconnected_max_s() -> float:
    """The FLAT ceiling used when no turn can arrive at all, override applied.

    Same delegation, same reason: `cli._disconnected_ceiling` is what `_watch_ceiling` calls, so
    this cannot describe a wait the watch does not take.
    """
    from . import cli

    return cli._disconnected_ceiling()


# ------------------------------------------------------------ settings registry


def _setting(key: str, what: str, resolve, secret: bool = False) -> dict:
    return {"key": key, "what": what, "resolve": resolve, "secret": secret}


SETTINGS: tuple = (
    _setting("COMMAND_BRIDGE_ENV_FILE", "path to this settings file itself (default <repo>/.env)",
             env_file_path),
    _setting("COMMAND_BRIDGE_TOKEN", "shared secret for the WS handshake; generated at serve time if unset",
             lambda: _env("COMMAND_BRIDGE_TOKEN"), secret=True),
    _setting("COMMAND_BRIDGE_ALLOW_CIDRS", "extra CIDRs allowed (add 100.64.0.0/10 for Tailscale)",
             lambda: ",".join(extra_allow_cidrs())),
    _setting("COMMAND_BRIDGE_TRUSTED_PROXIES", "leave empty unless a real proxy fronts this",
             lambda: ",".join(trusted_proxies())),
    _setting("COMMAND_BRIDGE_PUBLIC_URL",
             "the https URL a phone opens, when something you started is forwarding to this port "
             "(tailscale serve, cloudflared, any reverse proxy). ngrok is detected on its own. "
             "Setting it makes `status.phone.ready` true and stops the remedy repeating advice "
             "you have already followed",
             public_url),
    _setting("COMMAND_BRIDGE_TNI_URL",
             "where Tokens Not Included listens: the page's colony tab shows it through `/tni/`, "
             "so a phone reaches it over the tunnel too",
             tni_url),
    _setting("COMMAND_BRIDGE_COMPANION_CMD",
             "a command `serve` starts beside it, detached, when nothing listens at COMMAND_BRIDGE_TNI_URL: at "
             "the server's start and when a `/tni/` request is refused, at most once per "
             f"{COMPANION_RESTART_S:g} s. Only a refused connection is down; a busy app is left alone. A hung one "
             "(accepts, but sends back nothing to `GET /` for 10 s, three looks in a row over a minute or more, "
             "checked every 30 s) is started again too: the command must replace whatever holds its port. It "
             "outlives this server (`stop`, `stop --restart`), and a restart that finds it listening starts "
             "nothing. Every start writes this command, as split, to the timing log (`companion_started`), so "
             "never put a secret in it: pass one through the app's own settings instead. Unset = nothing is "
             "started",
             companion_cmd),
    _setting("COMMAND_BRIDGE_GATHERER_URL",
             "where the agent-state gatherer serves `/entities` (Tokens Not Included spec 005): the repo "
             "canvas's `sunflower ²` tab draws from it through `/fleet/gatherer`",
             gatherer_url),
    _setting("COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H",
             "hours since a frame's file was last edited, or it was last shown, after which the canvas page "
             "stops rendering it. The file stays in the lane folder; `say --show` or `point` brings it back; "
             "`_`-prefixed files are exempt; 0 keeps everything on the page",
             lambda: "%g" % (canvas_frame_max_age_s() / 3600.0)),
    _setting("COMMAND_BRIDGE_LIVE_HOME",
             "the folder holding live-pins.json (which live frames may run code) and live-run/ (the verified copies "
             "their actions run from). CB's config dir by default; never a lane folder",
             live_home),
    _setting("COMMAND_BRIDGE_FLEET_SOURCE",
             "gatherer | fleet: where the repo canvas, the cards, the dots and `command-bridge fleet` take each "
             "lane's per-file and per-command totals. `gatherer` (default) reads its `/entities`, sub-agents "
             "included, and falls back to `fleet` (Command Bridge's own session-log parser) while it is down",
             fleet_source),
    _setting("COMMAND_BRIDGE_AGENTS_CMD",
             "the command that starts the agent-state gatherer (Tokens Not Included's `tni-agents`), "
             "which writes ~/.agent-state/agents.json: what every agent is doing, read by `/fleet/state`, "
             "the cards and the lead alerts. Started when that file is missing or over "
             f"{AGENT_STATE_STALE_S:g} s old. Default: `node {DEFAULT_TNI_AGENTS_JS}` when it exists, "
             "else `tni-agents` on PATH",
             agents_cmd),
    _setting("COMMAND_BRIDGE_DIR", "where turn logs live", session_dir),
    _setting("COMMAND_BRIDGE_MODELS_DIR", "where downloaded models live", models_dir),
    _setting("COMMAND_BRIDGE_ROSTER",
             "path to the agent roster JSON (agents: {name: {hue}}); a lane in it keeps its own "
             "colour whatever its position. Unset = colours by position",
             roster_path),
    _setting("COMMAND_BRIDGE_LANE_EARCONS",
             "1 | 0 — each agent's \"reply ready\" sound (the `synthesized` cue, the audible hand-raise) is "
             "its own rising motif, so he can tell who has a reply waiting without looking (JJ, "
             "2026-09-23). 16 shapes; a roster `earcon` (0-15) pins one, and 0-7 are for pins only (5-7 "
             "kept free for future ones). Any other lane hashes its name onto 8-15, so unpinned lanes "
             "share sounds; accepted, because he hears only the lanes he talks to (the pinned ones), "
             "never a worker under a lead. Default 1; 0 restores the one shared sound",
             lambda: "1" if lane_earcons() else "0"),
    _setting("COMMAND_BRIDGE_HERDR",
             "the herdr the server and CLI run for pane lists and pane reads (a name on PATH or a path). Unset = "
             "`herdr` on PATH; on an isolated run (a scratch COMMAND_BRIDGE_DIR) unset = no herdr at all, and a "
             "value from the settings file is ignored, so a rig never reads his live panes",
             lambda: herdr_exe() or ""),
    _setting("COMMAND_BRIDGE_FLEET_REGISTRY",
             "directory of per-lane fleet registry files (the session<->lane bridge `fleet` reads "
             "to derive objective activity); default <session dir>/.agent-fleet/panes. Point it at "
             "an existing registry to read those lanes without re-registering",
             fleet_registry_dir),
    # `kokoro` was missing from this description while it was the backend in production use, so
    # the one list an agent reads to find out what it may set omitted the answer. Same defect as
    # the unregistered Kokoro keys below: shipped, honoured, undiscoverable.
    _setting("COMMAND_BRIDGE_TTS", "sapi | piper | kokoro | phonon | none", tts_backend),
    _setting("COMMAND_BRIDGE_PHONON_VOICE",
             f"phonon voice NAME, from the checkpoint or Phonon's voice catalog (default {DEFAULT_PHONON_VOICE}). "
             f"`command-bridge voices` lists the English ones",
             phonon_voice),
    _setting("COMMAND_BRIDGE_PHONON_MODEL",
             "phonon model: a local directory or hf://owner/name[@revision]. Empty means the ptts package's "
             "default, downloaded on first use",
             phonon_model),
    _setting("COMMAND_BRIDGE_PIPER_BIN", "piper executable; auto-found in the repo venv or on PATH",
             piper_bin),
    _setting("COMMAND_BRIDGE_PIPER_VOICE", "default .onnx voice; auto-found in the models dir", piper_voice),
    _setting("COMMAND_BRIDGE_PIPER_INPROCESS",
             "1 | 0 — hold the voice model in this process (7-26x faster than spawning piper)",
             lambda: "1" if piper_inprocess() else "0"),
    # THE THREE KOKORO VARIABLES WERE READ AND NEVER REGISTERED — the same defect the turn
    # variables carried below, found the same way and worth recording twice rather than once.
    # `kokoro_voice`, `kokoro_model` and `kokoro_voices_bin` have read the environment since the
    # backend landed, so `config get COMMAND_BRIDGE_KOKORO_VOICE` answered "unknown setting" for a
    # key that was live, honoured, and sitting in the owner's own `.env` selecting the voice he
    # was listening to. A knob you cannot reach through the documented interface is not tunable,
    # whatever the code does.
    _setting("COMMAND_BRIDGE_KOKORO_VOICE",
             f"kokoro voice NAME, not a path — a voice is a style vector inside the one pack, "
             f"unlike piper where a voice IS a file (default {DEFAULT_KOKORO_VOICE}). "
             f"`command-bridge voices` lists what the pack holds",
             kokoro_voice),
    _setting("COMMAND_BRIDGE_KOKORO_VOICE_ES",
             f"kokoro voice NAME for a clip in Spanish (`say --lang es`): his pick among em_alex, ef_dora and "
             f"em_santa (default {DEFAULT_KOKORO_VOICE_ES}); the language follows the voice's first letter",
             kokoro_voice_es),
    _setting("COMMAND_BRIDGE_KOKORO_MODEL",
             "kokoro-v1.0.onnx; auto-found in the models dir. Empty means it is not downloaded "
             "— `command-bridge download kokoro`",
             kokoro_model),
    _setting("COMMAND_BRIDGE_KOKORO_VOICES",
             "voices-v1.0.bin, the voice pack; auto-found in the models dir. Required AS WELL AS "
             "the model — the .onnx alone synthesizes nothing",
             kokoro_voices_bin),
    _setting("COMMAND_BRIDGE_SPEECH_SPEED",
             f"how fast the agent talks; 1.0 is native pace, higher is faster "
             f"({SPEED_MIN}-{SPEED_MAX}). Set it live with `command-bridge rate --speed`. "
             f"On kokoro the model never runs above {KOKORO_NATIVE_SPEED_MAX} (faster clips "
             f"the first consonants); the rest of the speed is a pitch-preserving time-stretch, "
             f"intelligible to {SPEED_MAX} (spec 039). `status` says when it stretches",
             lambda: str(speech_speed())),
    _setting("COMMAND_BRIDGE_SENTENCE_PAUSE",
             f"seconds of silence between sentences at NATIVE pace (0-{PAUSE_MAX}); the pause IS "
             f"the punctuation in speech. The gap heard is pause / speed, never below "
             f"{PAUSE_FLOOR_S} s. Set it live with `command-bridge rate --pause`",
             lambda: str(sentence_pause())),
    _setting("COMMAND_BRIDGE_CONSONANT_BOOST",
             f"0-1 — how hard to lift consonants so they survive fast speech. Default "
             f"{CONSONANT_BOOST}, i.e. OFF, and that is the sensible value: the broadband form "
             f"lifts the model's noise floor along with the consonants, and at 0.6 it sounded "
             f"'as if it's coming through an old speaker' without recovering the consonants it "
             f"was aimed at. Leave it at 0 unless you are re-testing that measurement",
             lambda: str(consonant_boost())),
    _setting("COMMAND_BRIDGE_DEESS",
             "0-1 — tame the piercing 's'. Only attenuates frames where the high band dominates, "
             "so vowels and consonant attacks are untouched. 0 disables",
             lambda: str(deess())),
    _setting("COMMAND_BRIDGE_ASR", "parakeet | whisper (auto-selects parakeet when its model is present)",
             asr_engine),
    _setting("COMMAND_BRIDGE_PARAKEET_DIR", "sherpa-onnx Parakeet model dir", parakeet_dir),
    # THE TWO HOTWORD VARIABLES WERE READ AND NEVER REGISTERED — the same defect the kokoro and
    # turn-detection keys above carried, recurring the moment the hotword feature landed
    # (2026-08-31) and caught by AC9 the same day. `config get COMMAND_BRIDGE_HOTWORDS_SCORE`
    # answered "unknown setting" for a knob that was live and biasing his transcripts.
    _setting("COMMAND_BRIDGE_HOTWORDS_FILE",
             "contextual-biasing hotword list, one phrase per line (`#` comments ignored); default "
             "<repo>/hotwords.txt. Only takes effect when the parakeet model dir also holds a "
             "bpe.vocab — without it, decoding stays plain greedy and byte-identical",
             hotwords_file),
    _setting("COMMAND_BRIDGE_VISION_BLACKLIST",
             "comma-separated window-title substrings (case-insensitive) that REFUSE a screen capture while any "
             "such window is visible: password managers, banks. Default: a built-in list (config."
             "VISION_BLACKLIST_DEFAULT). Refused, never redacted",
             lambda: ",".join(vision_blacklist())),
    _setting("COMMAND_BRIDGE_VISION_KEEP",
             "how many screen captures to keep per lane under sessions/<session>.vision/<lane>/ (default 50); "
             "older ones are deleted on each capture",
             lambda: str(vision_keep())),          # `config show` prints strings (test_config_file)
    _setting("COMMAND_BRIDGE_VISION_MAX_AGE_H",
             "how many hours a screen capture may live (default 6): pruned at serve start, on each capture and on a "
             "revoke, which also deletes that lane's captures",
             lambda: f"{vision_max_age_s() / 3600:g}"),
    _setting("COMMAND_BRIDGE_VISION_WATCH_DISTANCE",
             "how far apart (bits of 64, 1-63) two pictures' difference hashes must be for `vision watch` to count "
             "a change and wake its lane (default 10); lower wakes on smaller changes",
             lambda: str(vision_watch_distance())),
    _setting("COMMAND_BRIDGE_VISION_WATCH_WAKES",
             f"at most this many wakes per `vision watch` in each {VISION_WATCH_WINDOW_S / 60:g} minutes, however "
             "often the picture changes (default 6)",
             lambda: str(vision_watch_wakes())),
    _setting("COMMAND_BRIDGE_CORRECTIONS_FILE",
             "the post-ASR correction map for his MEASURED mishearings (JSON; default <repo>/corrections.json). "
             "Applied to each final transcript before the wake gate and routing, context-bound (start, address, "
             "before/after a word, a lane that is up), the raw text kept on the turn. Re-read when the file "
             "changes. `corrections check` measures an entry against his logged turns before it goes in",
             corrections_file),
    _setting("COMMAND_BRIDGE_HOTWORD_NAMES_FILE",
             "the MEASURED include list of agent names to bias toward, one roster name per line; default "
             "<repo>/hotwords-names.txt. A name is biased only while it is on the roster, joined to the "
             "curated hotword list and re-read when either list or the roster changes. Other roster names "
             "are candidates: add one only once it is measured as misheard",
             hotword_names_file),
    _setting("COMMAND_BRIDGE_HOTWORDS_SCORE",
             "how hard to bias toward a hotword on FINAL decodes (default 2.0, measured on his "
             "voice). A too-short common token like his wake word should be left OUT of the file "
             "rather than fought with a lower score — boosting a word already recognised makes the "
             "beam prepend it on near-empty turns",
             lambda: str(hotwords_score())),
    _setting("COMMAND_BRIDGE_WHISPER_MODEL", "whisper fallback model (parakeet is preferred)", whisper_model),
    _setting("COMMAND_BRIDGE_ASR_THREADS", "ASR worker threads", lambda: str(asr_threads())),
    _setting("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB",
             "reload the speech recognizer (he quiet for COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S, orb on or off, nothing "
             "of his in flight) once the GPU's used memory has grown this many MB over its base after start; 0 = off. "
             "Default 2048: its GPU pool only ever grows",
             lambda: str(gpu_recycle_growth_mib())),
    _setting("COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S",
             "seconds he must have said nothing before that recognizer reload may run, orb on or off; the ~5 s "
             "reload is paid by a turn he starts during it. Default 300",
             lambda: f"{gpu_recycle_quiet_s():g}"),
    _setting("COMMAND_BRIDGE_GPU_HEADROOM_MIB",
             "free GPU memory (MiB) under which `doctor` and `status` (gpu_memory) call the GPU low. Default "
             "1024: on 11-26 another process left 316 MiB free and one of his decodes hung for nine minutes",
             lambda: str(gpu_headroom_mib())),
    _setting("COMMAND_BRIDGE_ASR_STALL_S",
             "seconds one turn's decode may run before it counts as hung: `asr_stalled` is raised, the turn "
             "goes to one CPU recognizer and the hung one's late text is dropped. Default 30, three times "
             "the slowest real decode in two weeks (9.6 s, a cold first turn)",
             lambda: str(asr_stall_s())),
    _setting("COMMAND_BRIDGE_CLIP_REMIND_S",
             "seconds between reminders to a lane that has clips waiting for him (each one's id, age and full "
             "text). Default 600, at least 30",
             lambda: str(clip_remind_s())),
    _setting("COMMAND_BRIDGE_CLIP_REMIND_LATE_S",
             "seconds between those reminders while he is away, once the first hour after the newest clip is over. "
             "Default 3600",
             lambda: str(clip_remind_late_s())),
    _setting("COMMAND_BRIDGE_MEMORY_STAMP_S",
             "seconds between a serve's own memory stamps (`proc_memory`: rss, private bytes, GPU MiB). Default 600, "
             "at least 30. Set 60 for one measured run to place a step, then back to 600; takes effect on the next "
             "serve (a graceful restart)",
             lambda: str(memory_stamp_s())),
    _setting("COMMAND_BRIDGE_TTS_THREADS",
             "ONNX intra-op threads for kokoro TTS synthesis; 0 = onnxruntime default (every core). "
             "Cap it to bound the CPU a synthesis burst uses — the synth queue already serializes to "
             "one at a time; this limits how much of the machine that one grabs",
             lambda: str(tts_threads())),
    _setting("COMMAND_BRIDGE_SHORT_TURN_VOICE_MIN",
             f"the voiceprint score a short answer ({SHORT_TURN_WORDS} words or fewer) needs to be taken as his "
             "without a wake phrase, outside the conversation window; longer turns need 0.50. Default 0.40; "
             "0.50 turns it off; held above the stranger line",
             lambda: str(short_turn_voice_min())),
    _setting("COMMAND_BRIDGE_SHORT_TURN_LEAD_S",
             f"a turn whose final decode is {SHORT_TURN_WORDS} words or fewer is decoded again with this many "
             "seconds of silence in front, and that text is kept (a short command's first sound is misread right "
             "after silence). Default 0 (off); 0.5 is the value to try; 0..2",
             lambda: str(short_turn_lead_s())),
    _setting("COMMAND_BRIDGE_VOICEPRINT_MAX_S",
             "the longest stretch of an utterance the voiceprint embeds, in seconds (the N s with the most voiced "
             "frames, frames over the silence floor, energy breaking ties, the middle when none has more; not "
             "speaker-aware: a TV or other voices through the whole turn count as voiced too); "
             "0 = the whole utterance (default). Bounds the embedder's memory, which keeps the size of "
             "the longest audio it has embedded",
             lambda: str(voiceprint_max_s())),
    _setting("COMMAND_BRIDGE_TTS_PROVIDER",
             "cpu (default) | cuda — ONNX execution provider for kokoro synthesis. cuda needs "
             "onnxruntime-gpu for CUDA 12 with a matching cuDNN (1.22 runs on cuDNN 9.8); a failure "
             "falls back to the cpu, and `status` names the device the session actually got",
             tts_provider),
    _setting("COMMAND_BRIDGE_TTS_STREAM",
             "1 (default) | 0 — stream a live-lane reply piece by piece so he hears its first "
             "phrase while the rest synthesizes; 0 sends every clip whole",
             lambda: "1" if tts_stream() else "0"),
    # THE TWO PARAKEET DECODE KNOBS WERE READ AND NEVER REGISTERED (2026-09-21 CPU-load work),
    # the same AC9 defect class as the hotword and turn keys above — `config get
    # COMMAND_BRIDGE_ASR_PROVIDER` answered "unknown setting" for a knob that decides whether the
    # 0.6B transducer decodes on the CPU or the GPU.
    _setting("COMMAND_BRIDGE_ASR_PROVIDER",
             "cpu (default) | cuda | directml — ONNX execution provider for the Parakeet decode. "
             "A CUDA/cuDNN mismatch makes sherpa-onnx SILENTLY fall back to cpu, so verify the GPU "
             "is engaged with nvidia-smi rather than trusting absence-of-error",
             asr_provider),
    _setting("COMMAND_BRIDGE_ASR_COMMIT_PAUSE_MS",
             "transcribe the turn in pieces at pauses at least this long (ms) while he is still "
             "talking, so only the last piece is decoded after he stops; 0 = whole turn at the end. "
             "Keep it below COMMAND_BRIDGE_TURN_MIN_SILENCE_MS",
             lambda: str(asr_commit_pause_ms())),
    _setting("COMMAND_BRIDGE_ASR_COMMIT_MIN_S",
             "shortest piece (seconds of audio since the last one) worth committing on its own",
             lambda: str(asr_commit_min_s())),
    _setting("COMMAND_BRIDGE_ASR_SHADOW",
             "0 (default) | 1 — a turn with an empty piece of 1.5 s or more is decoded again whole after it is handed "
             "on, off the reply path and only while the recognizer is idle; stamps asr_shadow word counts, no text. "
             "A shadow decode already running can delay his next piece by up to about a second",
             lambda: "1" if asr_shadow() else "0"),
    _setting("COMMAND_BRIDGE_SECOND_PASS",
             "off (default) | shadow — a second recognizer reads each of his kept turns again, in a process of its own, "
             "and sessions/<session>.second-pass.jsonl gets every reading; his turn is unchanged. Read at serve start",
             second_pass),
    _setting("COMMAND_BRIDGE_SECOND_PASS_PYTHON",
             "the Python with torch and transformers the second pass's worker runs on; needed for shadow",
             lambda: second_pass_python() or "(none)"),
    _setting("COMMAND_BRIDGE_FINAL_ASR",
             "what writes his turn's text: parakeet (default), cohere-2b (2B nf4 on the GPU) or cohere-nano (Nano on "
             "the CPU), Cohere in a worker with parakeet on the CPU behind it for the preview and any turn it misses",
             final_asr),
    _setting("COMMAND_BRIDGE_PREVIEW_ASR",
             "with a Cohere final, the live words while he speaks: v2-cpu (default), v3-cpu or none",
             preview_asr),
    _setting("COMMAND_BRIDGE_COHERE_2B_PYTHON",
             "the Python with torch and transformers (bitsandbytes too for 2B) for the Cohere final's worker, 2B or "
             "Nano (default: the second pass's)",
             lambda: cohere_2b_python() or "(none)"),
    _setting("COMMAND_BRIDGE_SECOND_PASS_DEVICE",
             "cpu (default) | cuda — where the second pass decodes; the GPU also holds the live voice",
             second_pass_device),
    _setting("COMMAND_BRIDGE_ASR_FORCE_GREEDY",
             "1 | 0 — force greedy_search decoding even when hotwords.txt/bpe.vocab are present. "
             "Hotword biasing needs modified_beam_search, which on NeMo TDT hallucinates or returns "
             "empty ~20% of the time (sherpa-onnx#3267) and costs more CPU; 1 keeps plain greedy",
             lambda: "1" if asr_force_greedy() else "0"),
    _setting("COMMAND_BRIDGE_ASR_BEAM", "whisper beam width; size dominates speed, not this",
             lambda: str(asr_beam_size())),
    _setting("COMMAND_BRIDGE_END_OF_UTTERANCE_MS", "silence that ends a turn; raise it if you get cut off",
             lambda: str(END_OF_UTTERANCE_MS)),
    # THE THREE TURN-DETECTION VARIABLES WERE READ AND NEVER REGISTERED. `config.turn_threshold`,
    # `turn_detect_enabled` and `turn_threads` have read the environment since spec 004, so
    # `config set COMMAND_BRIDGE_TURN_THRESHOLD 0.7` answered "unknown setting" for a key that was
    # live and honoured — the same defect class as 0.2.1's unreachable `[turn]` extra. A knob you
    # cannot reach through the documented interface is not tunable, whatever the code does.
    _setting("COMMAND_BRIDGE_VOICE_CHECK",
             "1 | 0 — a real voice check (Silero, CPU) decides whether an open utterance can refuse a "
             "`say` or hold a clip, so noise can't. 0 falls back to energy alone. Nothing that keeps "
             "his words reads it: a turn is transcribed and logged either way, and a restart, "
             "session switch or mute still waits on energy",
             lambda: "1" if voice_check_enabled() else "0"),
    _setting("COMMAND_BRIDGE_STALE_CLOSE_TICK_MS",
             "ms between checks for a sentence his page stopped sending mid-way, which the server then "
             "closes and logs. For tests of the mute, switch and stop backstops, which set it to hours",
             lambda: str(int(STALE_CLOSE_TICK_S * 1000))),
    _setting("COMMAND_BRIDGE_VOICE_CLOSE",
             "1 | 0 — under noise, close his turn VOICE_CHECK_HOLD_MS after his voice stops rather than "
             "waiting for the noise to end. A longer pause over noise splits the turn, losing no words. "
             "Needs the voice check; 0 waits for the noise. 0 doesn't change `noise_only`: a listening "
             "watch still doesn't wait on an utterance that has held no voice",
             lambda: "1" if voice_close_enabled() else "0"),
    _setting("COMMAND_BRIDGE_TURN_DETECT",
             "1 | 0 — let the learned turn model decide when a turn ends. 0 falls back to the "
             "fixed END_OF_UTTERANCE_MS timer, which was raised from 1000 BECAUSE it cut him off",
             lambda: "1" if turn_detect_enabled() else "0"),
    _setting("COMMAND_BRIDGE_TURN_THRESHOLD",
             "0-1 — probability at or above which an utterance counts as finished. Measured "
             "2026-08-17: raising this does NOT reduce truncation, because the model is "
             "confidently wrong rather than hesitant. Use TURN_MIN_SILENCE_MS instead",
             lambda: str(turn_threshold())),
    _setting("COMMAND_BRIDGE_TURN_MIN_SILENCE_MS",
             "the floor below which no amount of model confidence may close a turn early. THIS "
             "is the knob that stops him being cut off mid-sentence; 800 was measured, not "
             "guessed. Raise it if you are still being truncated",
             lambda: str(turn_min_silence_ms())),
    _setting("COMMAND_BRIDGE_TURN_THREADS", "ONNX intra-op threads for the turn model (4 measured "
             "fastest on this machine; 1 and 8 are both slower)",
             lambda: str(turn_threads())),
    # BARGE-IN WAS READ AND UNREGISTERED TOO, and the pair is worth stating rather than counting:
    # a switch nobody can find and a threshold nobody can find are not one defect twice, they are
    # a feature whose entire tuning surface was invisible. `barge_in_enabled` and
    # `barge_in_threshold` have read the environment since the voiceprint gate landed.
    _setting("COMMAND_BRIDGE_BARGE_IN",
             "1 | 0 — let his voice stop a reply mid-sentence. Default 1, and 1 is almost always "
             "right: a tunnel you cannot interrupt makes you wait out an answer to the wrong "
             "question. Set 0 only when a reply being cut short is worse than being talked over",
             lambda: "1" if barge_in_enabled() else "0"),
    _setting("COMMAND_BRIDGE_BARGE_IN_THRESHOLD",
             f"0-1 — the voiceprint cosine floor for 'this is a person, and NOT the agent's own "
             f"voice coming back through the speakers'. Default {BARGE_IN_THRESHOLD}, measured: "
             f"agent echo scores 0.000, other speakers 0.035-0.096, and his own worst one-second "
             f"window 0.20. Raise it toward 0.2 if the room interrupts the agent; lower it if "
             f"real interruptions are being missed. NOT the 0.50 attention threshold — that one "
             f"decides whether to answer, this one decides whether to stop talking",
             lambda: str(barge_in_threshold())),
    # THE TWO WATCH CEILINGS. Read by `cli._backoff_cap` and `cli._disconnected_ceiling`, and
    # unregistered until now — which is how COMMAND_BRIDGE_WATCH_DISCONNECTED_MAX_S came to be
    # hand-written into the owner's `.env` with an explanatory comment: editing the file was the
    # only way to set a value `config set` called an unknown setting. The resolvers delegate to
    # cli rather than recomputing; see `watch_backoff_max_s` above for why that is load-bearing.
    _setting("COMMAND_BRIDGE_WATCH_MAX_S",
             "seconds — the ceiling the `watch` backoff ladder tops out at (30s doubling: "
             "30 -> 60 -> 2min -> 4min -> 8min -> this). Default 540, i.e. 9min, which is the "
             "largest value that still fits inside a 10-minute harness tool timeout and so keeps "
             "the wait in the FOREGROUND. It replaces the unreachable cap as well; the value "
             "shown here is the reachable one, the path a normal quiet watch takes",
             lambda: str(watch_backoff_max_s())),
    _setting("COMMAND_BRIDGE_WATCH_DISCONNECTED_MAX_S",
             "seconds — the FLAT wait used when no turn can arrive at all: no page open, or the "
             "orb switched off and the microphone released. No ladder, because there is no "
             "evidence to accumulate. Default 3300, i.e. 55 min, which is also the cap: a watch wakes "
             "inside the one-hour prompt cache of a main Claude Code session, and after six quiet wakes "
             "in a row holds 110 minutes. Lower it to 540 to match "
             "COMMAND_BRIDGE_WATCH_MAX_S when your harness pokes an idle agent on a timer — a "
             "detached watch then costs more turns than a blocking one",
             lambda: str(watch_disconnected_max_s())),
    # Spec 058: liaison-mode alerts to a lead's watch about the workers under it.
    _setting("COMMAND_BRIDGE_CONTEXT_WARN_PCT",
             f"percent — an agent card's context-window bar turns amber at this fill (the lane's last "
             f"turn's tokens over the limit its status bar shows). Default {CONTEXT_WARN_PCT_DEFAULT:g}",
             lambda: f"{context_warn_pct():g}"),
    _setting("COMMAND_BRIDGE_CONTEXT_FULL_PCT",
             f"percent — the card's context-window bar turns red at this fill. "
             f"Default {CONTEXT_FULL_PCT_DEFAULT:g}",
             lambda: f"{context_full_pct():g}"),
    _setting("COMMAND_BRIDGE_CONTEXT_WINDOWS",
             "model=tokens, comma-separated — a card's context window by its log's model id, for a pane with no "
             "status bar (the verbose transcript view shows none). The status bar wins when it shows; a model "
             f"not listed is tokens only, never a guess. Default {CONTEXT_WINDOWS_DEFAULT}",
             lambda: ",".join(f"{k}={v}" for k, v in context_windows().items())),
    _setting("COMMAND_BRIDGE_ATTENTION_WARN_MIN",
             f"minutes — an agent card shows the attention-starvation cue (a warm top hairline) once this "
             f"long has passed since his last word with it: an addressed turn to it, or a clip of its that "
             f"played to him. Liaisons only in liaison mode. Default {ATTENTION_WARN_MIN_DEFAULT:g}",
             lambda: f"{attention_warn_min():g}"),
    _setting("COMMAND_BRIDGE_ATTENTION_STARVED_MIN",
             f"minutes — the cue turns to its stronger form (pulsing). "
             f"Default {ATTENTION_STARVED_MIN_DEFAULT:g}",
             lambda: f"{attention_starved_min():g}"),
    _setting("COMMAND_BRIDGE_LIAISON_IDLE_S",
             f"seconds — in liaison mode, a worker idle this long is reported to its lead's watch "
             f"once (`worker_idle`, or `teardown_ready` when nothing it edited is uncommitted). "
             f"Default {LIAISON_IDLE_S_DEFAULT:g}; 0 reports at once",
             lambda: f"{liaison_idle_s():g}"),
    _setting("COMMAND_BRIDGE_DEAF_S",
             "seconds — how long a lane's oldest brief may wait with no watch reading it before the lane is deaf "
             "(deaf.py). Default 120",
             lambda: f"{deaf_s():g}"),
    _setting("COMMAND_BRIDGE_DEAF_ALERT",
             "0 turns off telling a deaf lane's lead that its briefs are not being read. Default on",
             lambda: "on" if deaf_alert_on() else "off"),
    _setting("COMMAND_BRIDGE_DEAF_NUDGE",
             "0 turns off typing one line into a deaf lane idle at an empty prompt, to bring its watch back. "
             "Default on",
             lambda: "on" if deaf_nudge_on() else "off"),
    _setting("COMMAND_BRIDGE_LIAISON_BLOCKED_S",
             f"seconds — a worker herdr reports `blocked` (stopped at a prompt) this long is "
             f"reported to its lead once (`worker_blocked`). Default {LIAISON_BLOCKED_S_DEFAULT:g}",
             lambda: f"{liaison_blocked_s():g}"),
    _setting("COMMAND_BRIDGE_LIAISON_STALL_S",
             f"seconds — a worker whose screen has shown an API / connection error this long is "
             f"reported to its lead once (`worker_stalled`). Default {LIAISON_STALL_S_DEFAULT:g}",
             lambda: f"{liaison_stall_s():g}"),
    _setting("COMMAND_BRIDGE_LIAISON_HANG_S",
             "seconds — a lane the agent-state file calls working whose session log and its sub-agents' "
             "logs haven't grown this long is reported once (`lane_hung`): a worker to its team lead, a lead "
             f"up its team tree to the liaison. Default {LIAISON_HANG_S_DEFAULT:g}",
             lambda: f"{liaison_hang_s():g}"),
    _setting("COMMAND_BRIDGE_LIAISON_HANG_JOB_S",
             "seconds — the same, while the lane has a background job of its own running (a long test "
             f"run is quiet by design). Default {LIAISON_HANG_JOB_S_DEFAULT:g}",
             lambda: f"{liaison_hang_job_s():g}"),
    _setting("COMMAND_BRIDGE_FLEET_DIGEST_S",
             "seconds — in liaison mode, each lead gets one `fleet_digest` alert this often: every lane under it, its "
             "state and how long, against its open asks, with flags (idle_with_work, busy_without_ask, hung, "
             f"blocked, stalled, asks_without_agent). Default {FLEET_DIGEST_S_DEFAULT:g}; 0 turns it off",
             lambda: f"{fleet_digest_s():g}"),
    _setting("COMMAND_BRIDGE_FLEET_UNASKED_S",
             "seconds — a worker working this long with no open ask in todo or doing is flagged busy_without_ask "
             f"in the digest. Default {FLEET_UNASKED_S_DEFAULT:g}",
             lambda: f"{fleet_unasked_s():g}"),
    _setting("COMMAND_BRIDGE_FLEET_RENAG_N",
             "digests — a digest wakes the lead's watch on a flag that is new, or carried this many digests in a "
             f"row; otherwise it rides the next exit. Default {FLEET_RENAG_N_DEFAULT}",
             lambda: f"{fleet_renag_n()}"),
    _setting("COMMAND_BRIDGE_ASKS_CMD",
             "a command that prints the open asks for the fleet digest as one JSON object, `tasks: [{owner, state, "
             "task, asked, key}]` (say, your own tasks tool's). Run out of process, once per digest. Unset = the digest "
             "goes without asks. An isolated run ignores a value from the settings file",
             lambda: " ".join(asks_argv())),
    _setting("COMMAND_BRIDGE_ASKS_TIMEOUT_S",
             f"seconds — how long the digest waits on COMMAND_BRIDGE_ASKS_CMD. Default {ASKS_TIMEOUT_S_DEFAULT:g}",
             lambda: f"{asks_timeout_s():g}"),
    _setting("COMMAND_BRIDGE_HEARTBEAT_S",
             "seconds — in liaison mode, each lead's watch is woken this often with the evidence on every quiet lane "
             "under it (`heartbeat`), unless each one's stated wait is confirmed. "
             f"Default {HEARTBEAT_S_DEFAULT:g}; 0 turns it off",
             lambda: f"{heartbeat_s():g}"),
    _setting("COMMAND_BRIDGE_HEARTBEAT_QUIET_S",
             "seconds — a lane working with no session-log progress this long counts as quiet for the heartbeat. "
             f"Default {HEARTBEAT_QUIET_S_DEFAULT:g}",
             lambda: f"{heartbeat_quiet_s():g}"),
    _setting("COMMAND_BRIDGE_WAIT_TTL_S",
             "seconds — a wait a lane stated with `waiting` reads as none after this long (a `ruling` lasts as long as "
             f"its ask waits). Default {WAIT_TTL_S_DEFAULT:g}",
             lambda: f"{wait_ttl_s():g}"),
    _setting("COMMAND_BRIDGE_SLOT_CMD",
             "a command that prints the run-slot queue for the heartbeat as one JSON object, `queue: [lane, ...]`, the "
             "holder first. Run out of process, once per heartbeat, for COMMAND_BRIDGE_ASKS_TIMEOUT_S at most. Unset = "
             "a stated `slot` can't be confirmed. An isolated run ignores a value from the settings file",
             lambda: " ".join(slot_argv())),
    _setting("COMMAND_BRIDGE_LIAISON_QUIET_S",
             f"seconds — a LEAD's watch with no `--idle` notes, once, that he has been quiet this "
             f"long after the lead's last clip; it does not wake the watch but rides the next exit "
             f"as `idle_since` (2026-11-11). Default {LIAISON_QUIET_S_DEFAULT:g}; 0 turns it off",
             lambda: f"{liaison_quiet_s():g}"),
    _setting("COMMAND_BRIDGE_CUES", "1 | 0 — short non-speech cues so a pause is audible",
             lambda: "1" if cues_enabled() else "0"),
    _setting("COMMAND_BRIDGE_KEEP_TURN_AUDIO",
             "1 | 0 — keep his turns' audio (addressed, not a guest's, not a stranger's voice) as "
             "sessions/<session>.turn-audio/<turn id>.wav, rolling 14 days, local only, so the words he has to "
             "repeat can be replayed and scored. Default 1 (his call); `status` → turn_audio shows the store's size. "
             "0 stops keeping and deletes every store within a minute, read live: no restart needed",
             lambda: "1" if keep_turn_audio() else "0"),
    _setting("COMMAND_BRIDGE_TURN_JOIN",
             "1 | 0 — when a turn closes and he is already speaking again, hold it and join what he says next, up to "
             "30 s, so one thought is one turn. A turn he finished never waits. Default 1; read live, no restart",
             lambda: "1" if turn_join() else "0"),
    _setting("COMMAND_BRIDGE_TRANSCRIBING_CUE",
             "1 | 0 — the chime when transcription starts. It fires on any sound before the voice "
             "check, so a desk mic can pick it back up and loop; set 0 there",
             lambda: "1" if transcribing_cue_enabled() else "0"),
    _setting("COMMAND_BRIDGE_VOICE_PROFILES",
             "label=profile pairs, comma-separated: which voiceprint profile each microphone feeds, by a "
             "case-insensitive substring of its device label. The app is always 'phone', unmatched is 'other'",
             lambda: _env("COMMAND_BRIDGE_VOICE_PROFILES", VOICE_PROFILES_DEFAULT) or VOICE_PROFILES_DEFAULT),
    _setting("COMMAND_BRIDGE_ECHO_GUARD",
             "1 | 0 — drop a transcript that matches a clip an agent just played (its own voice "
             "coming back through a desk mic). Off by default; logged as reason 'echo'",
             lambda: "1" if echo_guard_enabled() else "0"),
    _setting("COMMAND_BRIDGE_OWNER", "name the voiceprint gallery learns under", owner_name),
    _setting("COMMAND_BRIDGE_WAKE_NAME",
             "what you call the agent; 'hey <name>' summons it, and a greeting is always "
             "required. Set it to the agent's own name with `serve --wake <name>`",
             wake_name),
)
"""Every COMMAND_BRIDGE_* variable, in one place, with what it does and how to read its live value.

ONE registry, three consumers: `command-bridge describe`'s env block, `command-bridge config show`, and the test that
asserts `.env.example` documents all of it. Before this, `describe` listed eight variables and
the code read seventeen — so the piper settings an agent could not run without were discoverable
only by reading tts.py. A contract that omits the thing you need is worse than no contract,
because it is trusted."""

REDACTED = "***"
"""Stand-in for a secret's value in a BULK dump.

`config show` redacts; `config get COMMAND_BRIDGE_TOKEN` does not. The rule is that an explicit single-key
read is someone asking for that secret, while a bulk dump is someone asking for orientation and
getting the secret as a side effect — into a transcript, a log, and an agent's context."""


def effective(reveal: bool = False) -> list:
    """Every setting with its live value and WHERE it came from: env, file, or default.

    "Where from" is the question `config show` exists to answer. A value being wrong is easy;
    a value being wrong *because a stale process env is shadowing the file you just edited* is
    the one that costs an hour, and it is invisible unless something says so out loud.
    """
    from_file = set(_LOAD_REPORT.get("applied", ()))
    rows = []
    for spec in SETTINGS:
        key = spec["key"]
        raw = os.environ.get(key)
        if raw is None or not raw.strip():
            source = "default"
        elif key in from_file:
            source = "file"
        else:
            source = "env"
        value = spec["resolve"]()
        if spec["secret"] and value and not reveal:
            value = REDACTED
        rows.append({
            "key": key,
            "value": value,
            "source": source,
            "what": spec["what"],
        })
    return rows
