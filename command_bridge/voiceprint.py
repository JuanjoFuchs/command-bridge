"""command_bridge.voiceprint — learn what the owner sounds like, so the wake word stops being mandatory.

The wake word has been the weakest link in this project. A general-purpose recognizer rendered
"Claude" as Grab, Grub, God, Well, Joe, Clock, Clos, quote, club and Crawley and never once got
it right from the headset — because it is a rare token carried by a fraction of a second of
audio. **Speaker identity is carried by the whole utterance**, so it degrades gracefully exactly
where a wake word fails outright.

Two operations, mirroring a sibling project's implementation, which already proved this stack
here (NeMo TitaNet-large; wespeaker-CAM++ and 3dspeaker-CAM++ collapsed speakers to near chance):

  * **enroll** — merge an utterance's embedding into a running centroid. `count` grows with every
    confirmed turn, so the print strengthens the more it is used. Nothing to sit through: the
    only utterances enrolled are ones already confirmed as the owner by the wake phrase.
  * **match** — cosine-compare a new utterance against the gallery.

**The gate is ADDITIVE, never subtractive** (see :func:`should_address`). A voice match can only
ever *grant* attention, never withhold it. A false positive costs one wasted read; a false
negative would mean being ignored while speaking, which is the failure this whole project keeps
tripping over. The wake phrase therefore keeps working forever, unchanged.

**Voiceprints are biometric.** The gallery is local-only, gitignored, and never leaves the
machine — same rule as the transcript.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import wave
from datetime import datetime, timezone

import numpy as np

from . import config

# Cosine bands. Deliberately conservative to start: below AUTO the wake phrase still works, so
# the cost of being strict is nil, while the cost of being loose is answering the television.
AUTO_THRESHOLD = 0.50
"""At or above this, treat the speaker as the owner without a wake phrase.

Set from measurement, not taste. Against a 180-sample centroid bootstrapped from recordings the
owner already had, scored on audio captured through a *different* device and pipeline (the
headset -> browser -> tunnel path):

    The owner, three tunnel sessions       0.711, 0.782, 0.801   <- accepted
    Three different TTS voices             0.000, 0.066, 0.132   <- rejected
    Three other human speakers             0.035, 0.055, 0.096   <- rejected

Lowest genuine 0.711 against highest impostor 0.132 — a 5.4x margin, with 0.50 sitting near the
midpoint. That the print *generalises across recording setups* is the important part: it was
learned from one microphone chain and still recognises the owner through a completely different
one, which is what makes silent enrolment viable.

Worth noting: the agent's own synthesized replies score 0.00-0.16, so the tunnel cannot mistake
itself for him even when echo cancellation lets its own voice back in."""

STRANGER_MAX = config.WINDOW_STRANGER_MAX
"""At or below this, the speaker is CONFIDENTLY not the owner — enough to overrule the
conversation window, and nothing else. The number and the replay behind it: config.WINDOW_STRANGER_MAX.

The same measurements that set AUTO_THRESHOLD bound this one from the other side: three other
human speakers scored 0.035, 0.055 and 0.096, and the agent's own synthesized voice 0.000-0.132,
while the owner's worst genuine score was 0.711 on a full turn (and 0.20 on a one-second
fragment). It sits above every impostor ever measured here and far below any genuine full turn,
which leaves the band up to 0.50 as "unsure" — and unsure keeps its attention.

**This is the ONE case where identity may withhold attention, and it is deliberately narrow.**
It cannot override a spoken wake phrase; it only overrides the conversation window, which is an
inference rather than an instruction — the guess that whoever is speaking now is the same person
who spoke a moment ago. When someone else in the room is talking, that guess is simply wrong, and
Found live on 2026-08-07 when another person nearby speaking landed as an addressed turn.

Why this does not reopen the false-negative risk the additive rule was protecting against: being
ignored mid-sentence requires the gate to be confident you are a stranger, and the margin between
this and a genuine 0.711 is the same 3-5x that makes the positive direction safe.
"""

ENROLL_MIN_SECONDS = 1.0
"""Utterances shorter than this carry too little voice to learn from."""

MAX_CENTROID_COUNT = 200
"""Cap the running-average weight so the print keeps adapting to how he sounds *now* — a cold,
a different headset, a new room — instead of being frozen by its first hundred samples."""


PROFILE_MIN = 10
"""A microphone's profile (spec 066) joins matching once it holds this many confirmed turns. Until then the
older `all` centroid carries him, so one noisy turn can't become a print."""


def gallery_path() -> str:
    return os.path.join(config.session_dir(), "voiceprints.json")


def cannot_start() -> str | None:
    """Why his voiceprint can't run here while he is enrolled, or None (magnus: "voiceprint set
    up but broken = refuse to start (security gate)").

    With no embedder, `should_address` never scores a turn: the stranger veto never fires, so anyone speaking in the
    conversation window counts as him. Not enrolled, nothing is protected yet, so it serves. The model file must be
    there and sherpa-onnx must load (the Embedder imports it at his first turn)."""
    me = (_load().get("speakers") or {}).get(config.owner_name())
    if not me:
        return None
    emb = Embedder()
    if not emb.available:
        return f"he is enrolled but the voiceprint model is missing: {emb.model_path}"
    if not config.have_module("sherpa_onnx"):
        return f"he is enrolled but sherpa-onnx is not importable by {sys.executable}"
    broken = config.module_import_error("sherpa_onnx")
    return f"he is enrolled but sherpa-onnx won't import for {sys.executable}: {broken}" if broken else None


def _load(path: str | None = None) -> dict:
    path = path or gallery_path()
    if not os.path.exists(path):
        return {"version": 1, "speakers": {}}
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "speakers": {}}


def _save(data: dict, path: str | None = None) -> None:
    """Write the gallery atomically, retrying the rename on Windows lock contention.

    `os.replace` is atomic and a torn gallery would be silently wrong, so the write must go
    through a temp file. But on Windows the rename intermittently raises PermissionError
    (WinError 5) when a scanner or indexer still holds a handle on the file just written — seen
    roughly once in four full test runs. Untreated that means a *silently lost enrolment*: the
    voice sample is computed, the centroid updated in memory, and then never persisted.

    A few short retries clear it; failing loudly afterwards is better than pretending it saved.
    """
    path = path or gallery_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    last: Exception | None = None
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:      # transient handle held by another process
            last = exc
            time.sleep(0.02 * (attempt + 1))
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise RuntimeError(f"could not persist voiceprint gallery: {last}")


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, dtype=np.float32)
    b = np.asarray(b, dtype=np.float32)
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


class Embedder:
    """TitaNet-large speaker embeddings. Loads lazily and is serialized, for the same reason
    the ASR model is: one ONNX session shared by the ingest path and any offline analysis."""

    def __init__(self, model_path: str | None = None) -> None:
        self.model_path = model_path or os.path.join(
            config.models_dir(), "nemo_en_titanet_large.onnx"
        )
        self._extractor = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return os.path.exists(self.model_path)

    def _ensure(self):
        if self._extractor is None:
            import sherpa_onnx  # lazy heavy import

            from . import memstat

            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=self.model_path, num_threads=config.asr_threads()
            )
            with memstat.loading("voiceprint") as facts:  # (which engine owns the first-speech step)
                facts["model"] = os.path.basename(self.model_path)
                self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        return self._extractor

    def embed(self, samples: np.ndarray, sample_rate: int = config.TARGET_SR):
        """Return a float32 embedding, or None if unavailable/too short to be meaningful."""
        if not self.available or samples is None:
            return None
        if samples.size < int(sample_rate * ENROLL_MIN_SECONDS):
            return None
        samples = scored_slice(samples, sample_rate)
        from . import memstat
        with self._lock:
            ex = self._ensure()
            stream = ex.create_stream()
            stream.accept_waveform(sample_rate=sample_rate, waveform=np.ascontiguousarray(samples, dtype=np.float32))
            stream.input_finished()
            if not ex.is_ready(stream):
                return None
            with memstat.first_use(self, "voiceprint"):   # the first embedding (memstat.first_use)
                return np.asarray(ex.compute(stream), dtype=np.float32)


def _merge(rec: dict | None, vec: np.ndarray) -> dict:
    """One running centroid, with its count and time."""
    if rec is None or "centroid" not in rec:
        rec = {**(rec or {}), "centroid": vec.tolist(), "count": 1}
    else:
        prev = np.asarray(rec["centroid"], dtype=np.float32)
        n = min(int(rec.get("count", 1)), MAX_CENTROID_COUNT)
        rec["centroid"] = ((prev * n + vec) / (n + 1)).tolist()
        rec["count"] = int(rec.get("count", 1)) + 1
    rec["updated"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    return rec


def enroll(name: str, embedding, path: str | None = None, profile: str | None = None) -> dict:
    """Merge an embedding into `name`'s running centroid, or into that one microphone's profile (spec 066),
    and return the record it went into. A record from before profiles keeps its centroid as the profile `all`."""
    if embedding is None:
        return {}
    data = _load(path)
    rec = data["speakers"].get(name)
    vec = np.asarray(embedding, dtype=np.float32)
    if profile:
        rec = rec if rec is not None else {}
        profiles = rec.setdefault("profiles", {})
        profiles[profile] = _merge(profiles.get(profile), vec)
        data["speakers"][name] = rec
        _save(data, path)
        return profiles[profile]
    rec = _merge(rec, vec)
    data["speakers"][name] = rec
    _save(data, path)
    return rec


def match_profile(embedding, path: str | None = None) -> tuple[str | None, float, str | None]:
    """Best (name, similarity, profile) across every speaker's every profile, or (None, 0.0, None). A profile
    with fewer than PROFILE_MIN samples doesn't count yet: one noisy turn is not a print."""
    if embedding is None:
        return None, 0.0, None
    data = _load(path)
    best, best_sim, best_profile = None, 0.0, None
    for name, rec in data.get("speakers", {}).items():
        options = [("all", rec)] if "centroid" in rec else []
        options += [(p, r) for p, r in rec.get("profiles", {}).items() if int(r.get("count", 0)) >= PROFILE_MIN]
        for prof, r in options:
            sim = cosine(embedding, np.asarray(r["centroid"], dtype=np.float32))
            if sim > best_sim:
                best, best_sim, best_profile = name, sim, prof
    return best, best_sim, best_profile


def has_print(name: str, path: str | None = None) -> bool:
    """Does `name` have a print `match_profile` would count (a centroid, or a profile of PROFILE_MIN samples or more)?
    Not 'did anyone match': a voice scoring 0 or less against him also matches nobody (mizar on 8811dfe)."""
    rec = _load(path).get("speakers", {}).get(name) or {}
    return "centroid" in rec or any(int(r.get("count", 0)) >= PROFILE_MIN for r in rec.get("profiles", {}).values())


def match(embedding, path: str | None = None) -> tuple[str | None, float]:
    """Best (name, similarity) in the gallery, or (None, 0.0)."""
    name, sim, _ = match_profile(embedding, path)
    return name, sim


def known(path: str | None = None) -> list[dict]:
    data = _load(path)
    return [
        {"name": n, "count": r.get("count", 0), "updated": r.get("updated"),
         "profiles": {p: {"count": v.get("count", 0), "updated": v.get("updated")}
                      for p, v in sorted(r.get("profiles", {}).items())}}
        for n, r in sorted(data.get("speakers", {}).items())
    ]


def forget(name: str, path: str | None = None) -> bool:
    data = _load(path)
    if name in data.get("speakers", {}):
        del data["speakers"][name]
        _save(data, path)
        return True
    return False


def speech_windows(
    samples: np.ndarray,
    sample_rate: int = config.TARGET_SR,
    window_s: float = 4.0,
    max_windows: int = 40,
    floor: float = 0.02,
) -> list[np.ndarray]:
    """Pick the loudest non-overlapping windows that plausibly contain speech.

    Deliberately crude — this is enrolment, not recognition. Taking the loudest windows spread
    across a long recording samples many different sentences and moods, which is what makes a
    centroid general rather than a fingerprint of one sentence.
    """
    n = int(sample_rate * window_s)
    if samples.size < n:
        return []
    scored = []
    for i in range(0, samples.size - n, n):
        w = samples[i : i + n]
        r = float(np.sqrt(np.mean(w * w)))
        if r >= floor:
            scored.append((r, i))
    scored.sort(reverse=True)
    # Spread the picks over the file rather than clustering on the single loudest passage.
    picked = sorted(i for _r, i in scored[: max_windows * 3])
    step = max(1, len(picked) // max_windows) if picked else 1
    return [samples[i : i + n] for i in picked[::step]][:max_windows]


def enroll_from_wav(
    path: str,
    name: str,
    embedder: Embedder,
    channel: int = 0,
    max_windows: int = 25,
    gallery: str | None = None,
    profile: str | None = None,
) -> dict[str, int]:
    """Learn a voice from one recording's channel. Returns `{windows, enrolled}`.

    Built for meeting-recorder WAVs, which are commonly 16 kHz stereo with **mic on the left and
    system audio on the right** — so channel 0 is the owner speaking, already labelled by construction
    with no diarization required. Hours of his real voice, in many rooms and moods, is a far
    better starting print than anything a scripted enrolment sentence would produce.

    **Only embeddings are computed.** No transcription, no audio is copied, and what lands in the
    gallery is a 192-dim centroid from which speech cannot be reconstructed — which is what makes
    it acceptable to point this at confidential meeting recordings.
    """
    with wave.open(path, "rb") as w:
        n_ch, width, rate, n_frames = (
            w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        )
        raw = w.readframes(n_frames)
    if width != 2:
        return {"windows": 0, "enrolled": 0}
    a = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if n_ch > 1:
        a = a[channel::n_ch]
    if rate != config.TARGET_SR:
        from . import asr as _asr

        a = _asr.resample_linear(a, rate, config.TARGET_SR)

    windows = speech_windows(a, config.TARGET_SR, max_windows=max_windows)
    enrolled = 0
    for w_ in windows:
        emb = embedder.embed(np.ascontiguousarray(w_))
        if emb is not None:
            enroll(name, emb, path=gallery, profile=profile)
            enrolled += 1
    return {"windows": len(windows), "enrolled": enrolled}


CLIP_LEVEL = 0.99
"""A sample at or past this magnitude counts as clipped (float PCM in [-1, 1])."""
VOICED_WINDOW_S = 0.03
"""The window `voiced_frac` counts in: 30 ms, about one speech frame."""


def scored_slice(samples: np.ndarray, sample_rate: int = config.TARGET_SR) -> np.ndarray:
    """The part of a turn the voiceprint scores: AT MOST N SECONDS when COMMAND_BRIDGE_VOICEPRINT_MAX_S is set (0 =
    whole), and of a longer turn THE N SECONDS WITH THE MOST VOICED FRAMES (`_loudest_start`: VOICED_WINDOW_S
    frames over the silence floor, energy only breaking ties), the middle one when none holds more. Not speaker-aware:
    a TV or other voices through the whole turn are voiced frames too. The extractor's memory pool keeps the size of the longest audio it
    embeds, so one long turn held the server's memory up until a restart (measured); N bounds that wherever the window
    sits. Never under ENROLL_MIN_SECONDS: live turns ENROLL into his gallery, and a shorter cut would teach it from
    fragments. One definition, so `capture_facts` describes the audio `embed` actually scored.

    Why not the middle alone: a long turn is often long because it holds silence, with his words at one end: its
    middle would score as a stranger's."""
    max_s = config.voiceprint_max_s()
    cap = int(sample_rate * max(max_s, ENROLL_MIN_SECONDS)) if max_s > 0 else 0
    if not 0 < cap < samples.size:
        return samples
    start = _loudest_start(samples, cap, max(1, int(sample_rate * VOICED_WINDOW_S)))
    return samples[start:start + cap]


def _loudest_start(samples: np.ndarray, cap: int, frame: int) -> int:
    """The start (in samples) of the `cap`-sample window holding the MOST VOICED FRAMES (`frame`-sample frames at or
    over SILENCE_RMS_FLOOR, the rule `capture_facts`' voiced_frac reports), on a grid of `frame` samples; energy only
    breaks a tie, and of windows tied on both, the one nearest the middle. When the middle holds as many voiced
    frames and as much energy as the best, the exact middle: audio with nothing standing out is cut where it was.

    Voiced frames first, not energy: a door or a dropped cup is a fraction of a second at a level his voice never
    reaches, and by energy it would outweigh seconds of his quieter words; by voiced frames it is a few frames."""
    middle = (samples.size - cap) // 2
    a = np.asarray(samples, dtype=np.float64)
    n = a.size // frame
    k = max(1, cap // frame)
    if n <= k:
        return middle
    energy = np.square(a[:n * frame]).reshape(n, frame).sum(axis=1)
    voiced = (np.sqrt(energy / frame) >= config.SILENCE_RMS_FLOOR).astype(np.float64)
    ones = np.ones(k)
    v_sums = np.convolve(voiced, ones, mode="valid")                # sums[i]: frames i .. i+k-1
    e_sums = np.convolve(energy, ones, mode="valid")
    starts = np.minimum(np.arange(v_sums.size) * frame, samples.size - cap)
    most = float(v_sums.max())
    tied = np.flatnonzero(v_sums >= most)
    best_e = float(e_sums[tied].max())
    m = a[middle:middle + (cap // frame) * frame].reshape(-1, frame)
    m_voiced = float(np.sum(np.sqrt(np.mean(m * m, axis=1)) >= config.SILENCE_RMS_FLOOR))
    if m_voiced >= most and float(np.square(m).sum()) >= best_e * (1 - 1e-6):
        return middle                          # nothing holds more of him than the middle: exactly where it always was
    near = tied[e_sums[tied] >= best_e * (1 - 1e-6)]
    return int(starts[near[np.argmin(np.abs(starts[near] - middle))]])


def capture_facts(samples, rate: int = 16000) -> dict | None:
    """Numbers about the audio the voiceprint scored, never the audio itself (after a turn of his own, on the phone
    app's speakerphone, scored 0.008, and nothing logged could say whether the capture was
    degraded). `rms_dbfs` (None for digital silence), `peak`, `clipped_frac` (at or past CLIP_LEVEL), `zero_frac`
    (samples exactly 0.0, what a capture that stalls or pads sends), `voiced_frac` (30 ms windows at or over the
    silence floor). None for no samples."""
    a = np.asarray(samples, dtype=np.float32).ravel()
    if a.size == 0:
        return None
    mag = np.abs(a)
    rms = float(np.sqrt(np.mean(a * a)))
    win = max(1, int(rate * VOICED_WINDOW_S))
    n = a.size // win
    if n:
        w = a[: n * win].reshape(n, win)
        voiced = float(np.mean(np.sqrt(np.mean(w * w, axis=1)) >= config.SILENCE_RMS_FLOOR))
    else:
        voiced = float(rms >= config.SILENCE_RMS_FLOOR)
    return {"rms_dbfs": round(20 * float(np.log10(rms)), 1) if rms > 0 else None,
            "peak": round(float(mag.max()), 3),
            "clipped_frac": round(float(np.mean(mag >= CLIP_LEVEL)), 4),
            "zero_frac": round(float(np.mean(a == 0.0)), 4),
            "voiced_frac": round(voiced, 3)}


def should_address(
    wake_said: bool,
    speaker: str | None,
    similarity: float,
    owner: str = "me",
    grant: str | None = None,
    scored: bool = False,
    words: int | None = None,
) -> tuple[bool, str]:
    """Combine the wake gate and the voice gate. Returns `(addressed, reason)`.

    `grant` is how the wake gate addressed it — 'phrase', 'window', or None (see
    `WakeGate.last_grant`). `scored` says whether `similarity` came from a real embedding; a turn
    too short or too quiet to embed reports 0.0, which must never be read as "confidently a
    stranger".

    **Additive, with exactly one exception.** A spoken wake phrase always wins: identity cannot
    take away attention someone explicitly asked for. That asymmetry is the safety argument — a
    false positive wastes one read, a false negative means being ignored mid-sentence, and this
    project has already demonstrated how bad that feels.

    The exception is the conversation WINDOW, which is not an instruction but an inference: that
    whoever is speaking now is whoever spoke a moment ago. A confident stranger (see
    STRANGER_MAX) is direct evidence that the inference is wrong, so it loses. Nothing else about
    the window changes, and an unsure score keeps its attention.
    """
    # `match` returns the BEST entry in the gallery whatever it scores, and the gallery here
    # normally holds one name — the owner. So a stranger comes back as ("me", 0.06), NOT as a
    # different name: keying "is this a stranger" off the NAME would never fire in the case this
    # exists for. The score is the signal; the name only adds the case where someone else is
    # enrolled and confidently recognised.
    nobody_known = scored and similarity <= STRANGER_MAX
    confident_other = scored and speaker != owner and similarity >= AUTO_THRESHOLD
    stranger = nobody_known or confident_other
    if wake_said:
        if grant == "window" and stranger:
            return False, f"not-owner:{similarity:.2f}"
        return True, "wake"
    if speaker == owner and similarity >= AUTO_THRESHOLD:
        return True, f"voice:{similarity:.2f}"
    # A SHORT ANSWER OF HIS IS HIS at a lower score (config.SHORT_TURN_VOICE_MIN): a word or two gives the embedder
    # little of his voice. `words` is the turn's word count; None (not known) keeps the full bar.
    if (scored and speaker == owner and words is not None and 0 < words <= config.SHORT_TURN_WORDS
            and similarity >= config.short_turn_voice_min()):
        return True, f"voice-short:{similarity:.2f}"
    return False, "not-addressed"
