"""command_bridge.voicecheck — is there a voice in this open utterance, or only noise?

**The problem.** The segmenter is energy over an adaptive floor, which is right for deciding where a
turn starts and ends, and wrong for deciding whether he is talking. JJ, soldering at the
desk: *"So I am not speaking, but there's noise around it. I don't know why Command Bridge keeps refusing
your speak. This is just noise."* Sharp sounds in a row add up to SPEECH_CONFIRM_MS of energy, the
utterance counts as him, and every `say` is refused until ASR returns nothing.

**The scope is one question, and it is narrow on purpose:** may a clip speak now? Only
`TunnelState.reply_held` reads this, and with it the `say` refusal, the clip hold and a `--reply` watch. What
protects his words does NOT: `talking` and `speaking_now` (a restart's wait, a session switch, a mute) are
the energy rule, so no answer here can lose them. The first build answered in `speaking_now`, and "words, then
a second of desk noise" let a restart, a switch and a mute through with his words in the buffer. A turn lost is
worse than a phantom one (magnus, 11:44), and barge-in still covers the moment before this confirms.

**What it runs.** Silero VAD v6, the ONNX that `faster-whisper` has shipped since 1.2.1 (a base dependency).
No new package and no download; a voice-activity model, not an LLM. CPU only, one thread: the GPU holds the
live voice. It reads the segmenter's own buffer and keeps no audio of its own, only the model's running state
for the utterance in flight, which is cleared at the close, the mute and the orb.

**Every failure degrades to the energy rule**, which is what ran before this existed: `verdict` answers
`None`, and `reply_held` reads the energy signals. Never to talking over him and never to a crash on the audio
path. `status` and `doctor` both say so. The same shape as `turndetect`, including the sticky failure.

Loaded on a background thread at `serve` (`warm`), so a state that never serves stays on the energy rule.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import threading
import time
from typing import Any

import numpy as np

from . import config

logger = logging.getLogger(__name__)

MODEL_FILE = "silero_vad_v6.onnx"
WINDOW_SAMPLES = 512
"""What the model reads at 16 kHz: 32 ms."""
CONTEXT_SAMPLES = 64
"""The end of the previous window, prepended to each one. The model's own input contract."""


def model_path() -> str | None:
    """The ONNX inside the installed `faster_whisper`, found without importing it: that import pulls
    ctranslate2, and a check on the audio path has no reason to pay for it. None when it isn't there."""
    try:
        spec = importlib.util.find_spec("faster_whisper")
    except (ImportError, ValueError):
        return None
    for root in (spec.submodule_search_locations or []) if spec else []:
        path = os.path.join(root, "assets", MODEL_FILE)
        if os.path.exists(path):
            return path
    return None


def blank_state() -> tuple[np.ndarray, np.ndarray]:
    return np.zeros((1, 1, 128), dtype=np.float32), np.zeros((1, 1, 128), dtype=np.float32)


def probability(value: float) -> float:
    """A number the model can mean. NaN compares false against any threshold, so left alone it reads as
    "no voice", with the check still reporting itself available."""
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"the model answered {value}")
    return value


class VoiceModel:
    """The one ONNX session in a process (it belongs to the `AudioHub`, like the recognizer)."""

    def __init__(self) -> None:
        self._session: Any = None
        self._lock = threading.Lock()
        self.unavailable_reason: str | None = None
        """Set once, on the first failure, then reported rather than re-derived."""
        self.windows = 0
        self.total_ms = 0.0

    @property
    def ready(self) -> bool:
        return self._session is not None and self.unavailable_reason is None

    def warm(self) -> dict:
        """Load NOW. Called on a background thread at serve: a load on the audio path would stall it."""
        with self._lock:
            if self._session is not None or self.unavailable_reason:
                return self.describe()
            path = model_path()
            if path is None:
                self.unavailable_reason = f"{MODEL_FILE} not found in faster_whisper: using the energy rule"
                return self.describe()
            try:
                import onnxruntime as ort

                opts = ort.SessionOptions()
                opts.inter_op_num_threads = 1
                opts.intra_op_num_threads = 1
                opts.log_severity_level = 4
                from . import memstat
                with memstat.loading("voicecheck") as facts:  # (which engine owns the first-speech step)
                    facts["model"] = MODEL_FILE
                    self._session = ort.InferenceSession(path, providers=["CPUExecutionProvider"],
                                                         sess_options=opts)
                # One silent window, so a model that loads and can't answer is found here and not on him.
                probability(self.score(np.zeros(CONTEXT_SAMPLES + WINDOW_SAMPLES, dtype=np.float32),
                                       *blank_state())[0])
            except Exception as exc:
                self.unavailable_reason = f"could not load {MODEL_FILE}: {exc}"
        return self.describe()

    def fail(self, reason: str) -> None:
        if not self.unavailable_reason:
            self.unavailable_reason = reason
            logger.warning("voice check disabled, using the energy rule: %s", reason)

    def score(self, window: np.ndarray, h: np.ndarray, c: np.ndarray) -> tuple[float, np.ndarray, np.ndarray]:
        """The probability one context+window holds a voice, and the next model state."""
        from . import memstat
        t0 = time.perf_counter()
        # (the first window scored, which is warm()'s own silent probe; every later call costs one getattr here)
        with memstat.first_use(self, "voicecheck"):
            p, h, c = self._session.run(None, {"input": window[None, :], "h": h, "c": c})
        self.windows += 1
        self.total_ms += (time.perf_counter() - t0) * 1000.0
        return float(np.asarray(p).ravel()[0]), h, c

    def describe(self) -> dict:
        return {
            "available": self.ready,
            "reason": self.unavailable_reason,
            "windows": self.windows,
            "ms_per_window": round(self.total_ms / self.windows, 3) if self.windows else None,
        }


class VoiceCheck:
    """What the model has heard in the utterance in flight."""

    def __init__(self, model: VoiceModel | None) -> None:
        self.model = model
        self.reset()

    def reset(self) -> None:
        """Forget the utterance, the model's running state included. The mute and the orb come here."""
        self._base: int | None = None
        self._upto = 0
        self._voiced_windows = 0
        self._last_voice_end = 0
        self._h, self._c = blank_state()
        self._context = np.zeros(CONTEXT_SAMPLES, dtype=np.float32)

    def update(self, buffer: Any) -> None:
        """Read what the segmenter has buffered since the last call. On the audio path, so it never raises."""
        if not bool(getattr(buffer, "utterance_open", False)):
            if self._base is not None:
                self.reset()
            return
        model = self.model
        if model is None or not model.ready:
            return
        try:
            self._read(buffer, model)
        except Exception as exc:
            model.fail(f"inference failed: {exc}")
            self.reset()

    def _read(self, buffer: Any, model: VoiceModel) -> None:
        size = buffer.buffered_samples
        if self._base != buffer.utterance_id:
            self.reset()
            self._base = buffer.utterance_id
            # From his first sound, preroll included. Bounded because the model can finish loading in
            # the middle of a long utterance, and the audio path must not stop to read all of it.
            self._upto = max(buffer.onset_index(), size - int(buffer.sr * config.VOICE_CHECK_CATCHUP_S))
        count = (size - self._upto) // WINDOW_SAMPLES
        if count <= 0:
            return
        audio = buffer.span(self._upto, self._upto + count * WINDOW_SAMPLES)
        for i in range(count):
            window = audio[i * WINDOW_SAMPLES:(i + 1) * WINDOW_SAMPLES]
            p, self._h, self._c = model.score(np.concatenate([self._context, window]), self._h, self._c)
            self._context = window[-CONTEXT_SAMPLES:]
            if probability(p) >= config.VOICE_CHECK_THRESHOLD:
                self._voiced_windows += 1
                self._last_voice_end = self._upto + (i + 1) * WINDOW_SAMPLES
        self._upto += count * WINDOW_SAMPLES

    def _read_this_one(self, buffer: Any) -> bool:
        """`update` has read this utterance. Anything else is no opinion, and that covers a failed model:
        it was reset on the failure and isn't read again."""
        return self._base is not None and self._base == getattr(buffer, "utterance_id", None)

    def verdict(self, buffer: Any) -> bool | None:
        """May a clip treat this open utterance as him speaking? `None` is no opinion: the energy rule decides.

        False before a voice is confirmed, and False again once VOICE_CHECK_HOLD_MS have passed since his last
        voiced window, whatever the room did in them: that much silence would have closed the utterance."""
        if not self._read_this_one(buffer):
            return None
        if self._voiced_windows < config.VOICE_CHECK_CONFIRM_WINDOWS:
            return False
        return buffer.buffered_samples - self._last_voice_end < int(buffer.sr * config.VOICE_CHECK_HOLD_MS / 1000)

    def voice_stopped(self, buffer: Any) -> int | None:
        """Where his voice ended, as a buffer index, once noise has outlasted him by VOICE_CHECK_HOLD_MS; else
        None. That much silence would already have closed the utterance, so only noise can still be holding it."""
        if not self._read_this_one(buffer) or self._voiced_windows < config.VOICE_CHECK_CONFIRM_WINDOWS:
            return None
        if buffer.buffered_samples - self._last_voice_end < int(buffer.sr * config.VOICE_CHECK_HOLD_MS / 1000):
            return None
        return self._last_voice_end

    def never_voiced(self, buffer: Any) -> bool:
        """This utterance has held no voice at all. Not the same as `verdict` being False: words the noise has
        outlasted are still words, and a reply must not start while they transcribe."""
        return self._read_this_one(buffer) and self._voiced_windows < config.VOICE_CHECK_CONFIRM_WINDOWS
