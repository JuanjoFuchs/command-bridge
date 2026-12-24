#!/usr/bin/env python
"""Compare speech recognizer builds on his own recorded turns: word error and latency side by side, all local.

    python scripts/asr_ab.py compare --engines parakeet-fp32,parakeet-fp16 [--provider cuda] [--set DIR]
                                     [--ref FILE] [--out-dir DIR] [--limit N]
    python scripts/asr_ab.py score --ref FILE HYP.jsonl [HYP.jsonl ...]
    python scripts/asr_ab.py ref --set DIR [--out FILE] [--device cuda]       reference transcripts, Whisper turbo
    python scripts/asr_ab.py versus --set <sessions>/<session>.turn-audio [--base parakeet-int8]
                                    [--new parakeet-v3-int8] [--provider cpu] [--since-turn ID] [--limit N]
    python scripts/asr_ab.py replay --set <sessions>/<session>.turn-audio --turns ID,ID [--lead-s 0.5] [--beam]
                                    [--prec fp32] [--provider cpu] [--out FILE]

REPLAY, WHY A WORD WAS MISHEARD: the named kept turns decoded as they were kept, with a longer run of silence in front
(`lead`, to --lead-s), and with --beam the server's biased beam search on the live hotword list; one row per turn in
`<session>.asr-ab/replay.jsonl`. Built for the short commands whose first sound is misread right after silence.

VERSUS, v2 AGAINST v3 ON HIS KEPT TURNS: both builds decode the same kept turn audio, one model loaded at a time, and
each turn gets one line in `<sessions>/parakeet-v3-shadow.jsonl`, beside the Cohere shadow log: both texts, what the
server heard live, Cohere's text when it had the turn, the word changes from base to new, which of them change meaning
(not a filler or a second spelling of one word), and a Spanish score for each side, since v2 is English only and v3
covers Spanish. A rerun adds only turns not yet in the file, and `--limit` picks the turns before any audio is read.
Both builds run at int8 on the CPU: v3 ships only as int8, the GPU holds the live voice, and equal precision keeps the
difference about the model. The live server runs v2 at fp32 on the GPU with hotwords, so THE LIVE TEXT IS THE
YARDSTICK: the summary gives each build's change against what he actually saw, then the model-to-model change, turns
whose meaning changed, turns that look Spanish (with the heuristic's limits), and decode latency for each build.

HIS EVERYDAY TURNS: `--set <sessions>/<session>.turn-audio` reads the kept turn WAVs in place (each a regular clip by
turn id). Its references and results default to `<sessions>/<session>.asr-ab/`, and the tool refuses any output path
outside the session folder: magnus, "read in place, local only, nothing copied or sent anywhere,
no transcripts written outside CB own session folder". The reference model is read from the local cache only.

A set is a folder with `manifest.jsonl` ({id, set: regular|hard, dur}) and `audio/<id>.wav` (16 kHz mono 16-bit):
by default the 86 rehearsal clips (`scratch/asr-ab`, built by its build_set.py from single-run session
WAVs), with Whisper large-v3-turbo transcripts as the reference (`ref_turbo.jsonl`). An engine `parakeet-<prec>`
loads `<models>/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-<prec>/` exactly as command_bridge.asr does (sherpa-onnx
OfflineRecognizer, nemo_transducer, greedy, 4 threads) and decodes each whole clip after a warm-up, so its latency is
its decode time.

Per engine: word error (corpus-level: edits over reference words, after Whisper's English normalizer when
`transformers` imports, else lowercase and no punctuation; the output names which), on all, regular and hard clips,
how many hard clips came back empty, decode latency p50 / p90 / max in ms, real-time factor, load time, and the
GPU's used MiB before and after (nvidia-smi reads the whole GPU under WDDM, so the delta is the engine's only with
Command Bridge's GPU lent). Prints one JSON object; nothing leaves the machine.

Why: the server held 6,011 MiB of GPU, ~3,200 MiB of it the fp32 recognizer; the fp16 build would
halve its weights, and it ships only after this check on his turns goes to magnus (vela, from the call).
Promoted from scratch/asr-ab/bench.py and score.py, so the next model question starts from a tool.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
import wave
from collections.abc import Callable, Iterable
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = os.path.join(os.path.dirname(ROOT), "command-bridge")          # the checkout whose sessions and models these are
DEFAULT_SET = os.path.join(LIVE, "scratch", "asr-ab")
SR = 16000
THREADS = 4

Decode = Callable[[Any], str]


# ---- scoring (pure) ------------------------------------------------------------------------------------------------

def normalizer() -> tuple[Callable[[str], str], str]:
    """Whisper's English normalizer when it imports (the scores used it), else a plain one; and its name."""
    try:
        import logging
        logging.getLogger("transformers").setLevel(logging.ERROR)
        from transformers.models.whisper.english_normalizer import EnglishTextNormalizer
        n = EnglishTextNormalizer({})
        return n, "whisper_english"
    except Exception:                                   # noqa: BLE001 — any import failure falls back
        return (lambda s: re.sub(r"[^a-z0-9' ]", " ", s.lower())), "lowercase_no_punctuation"


def edits(a: list[str], b: list[str]) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, y in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y))
        prev = cur
    return prev[-1]


def wer(ref: dict, hyp: dict, ids: Iterable[str], norm: Callable[[str], str]) -> tuple[float | None, int]:
    """Corpus word error in percent over `ids`, and the reference word count. None when nothing to score."""
    e = n = 0
    for i in ids:
        r = norm(ref[i]["text"]).split()
        h = norm((hyp.get(i) or {}).get("text") or "").split()
        e += edits(r, h)
        n += len(r)
    return (round(100 * e / n, 2) if n else None), n


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def score(manifest: dict, ref: dict, hyp: dict, norm: Callable[[str], str]) -> dict[str, Any]:
    ids = [i for i in manifest if i in ref]
    reg = [i for i in ids if manifest[i].get("set") == "regular"]
    hard = [i for i in ids if manifest[i].get("set") == "hard"]
    out: dict[str, Any] = {}
    for name, part in (("all", ids), ("regular", reg), ("hard", hard)):
        w, n = wer(ref, hyp, part, norm)
        out[f"wer_{name}"] = w
        out[f"ref_words_{name}"] = n
    out["hard_empty"] = sum(1 for i in hard if not norm((hyp.get(i) or {}).get("text") or "").strip())
    out["hard_clips"] = len(hard)
    lat = [hyp[i]["latency_s"] for i in ids if i in hyp and "latency_s" in hyp[i]]
    if lat:
        audio = sum(manifest[i].get("dur") or 0 for i in ids if i in hyp)
        p50, p90 = pct(lat, .5) or 0.0, pct(lat, .9) or 0.0
        out.update({"latency_ms_p50": round(p50 * 1000), "latency_ms_p90": round(p90 * 1000),
                    "latency_ms_max": round(max(lat) * 1000), "rtf": round(sum(lat) / audio, 4) if audio else None})
    return out


# ---- decoding -------------------------------------------------------------------------------------------------------

def read_wav(path: str):
    import numpy as np
    with wave.open(path) as w:
        if w.getframerate() != SR or w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError(f"{path}: want {SR} Hz 16-bit mono")
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768.0


def is_turn_audio(set_dir: str) -> bool:
    """A session's kept turn audio (`<sessions>/<session>.turn-audio/<turn id>.wav`), read in place."""
    return os.path.basename(os.path.normpath(set_dir)).endswith(".turn-audio")


def work_dir(set_dir: str) -> str:
    """Where a turn-audio set's references and results go: `<sessions>/<session>.asr-ab/`, beside it in the session
    folder (magnus: "no transcripts written outside CB own session folder")."""
    d = os.path.normpath(set_dir)
    return d[: -len(".turn-audio")] + ".asr-ab"


def check_inside(set_dir: str, *paths: str | None) -> None:
    """Refuse to write anything derived from his turns outside the session folder that holds them."""
    if not is_turn_audio(set_dir):
        return
    root = os.path.normcase(os.path.abspath(os.path.dirname(os.path.normpath(set_dir))))
    for p in paths:
        if p and not os.path.normcase(os.path.abspath(p)).startswith(root + os.sep):
            raise SystemExit(f"{p} is outside {root}: results from his turns stay in the session folder")


def load_set(set_dir: str, limit: int = 0) -> tuple[dict, dict]:
    """{id: manifest row}, {id: samples}. A turn-audio folder is read in place, each WAV a regular clip by turn id."""
    if is_turn_audio(set_dir):
        names = sorted((f for f in os.listdir(set_dir) if f.endswith(".wav")),
                       key=lambda f: (int(f[:-4]) if f[:-4].isdigit() else 0, f))
        names = names[:limit] if limit else names
        audio = {f[:-4]: read_wav(os.path.join(set_dir, f)) for f in names}
        return {i: {"id": i, "set": "regular", "dur": round(x.size / SR, 2)} for i, x in audio.items()}, audio
    with open(os.path.join(set_dir, "manifest.jsonl"), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    rows = rows[:limit] if limit else rows
    return ({r["id"]: r for r in rows},
            {r["id"]: read_wav(os.path.join(set_dir, "audio", r["id"] + ".wav")) for r in rows})


REF_MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
"""The reference recognizer, as (scratch/asr-ab/ref.py): faster-whisper, beam 5, no VAD so soft
speech is not dropped, from the local Hugging Face cache only."""


def whisper(model: str, device: str) -> Decode:
    os.environ["HF_HUB_OFFLINE"] = "1"                 # local only: never fetch a model for his audio
    if device == "cuda":
        for b in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
            os.add_dll_directory(b)
            os.environ["PATH"] = b + os.pathsep + os.environ["PATH"]
    from faster_whisper import WhisperModel
    m = WhisperModel(model, device=device, compute_type="float16" if device == "cuda" else "int8", cpu_threads=THREADS)

    def decode(x) -> str:
        segs, _ = m.transcribe(x, language="en", beam_size=5, temperature=0.0, vad_filter=False,
                               condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segs)
    return decode


def build_ref(audio: dict, out: str, decode: Decode) -> dict[str, int]:
    """Reference text per clip, one flushed line each; ids already in `out` are skipped, so a stop resumes."""
    done: set[str] = set()
    if os.path.exists(out):
        with open(out, encoding="utf-8") as f:
            done = {json.loads(line)["id"] for line in f if line.strip()}
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    wrote = 0
    with open(out, "a", encoding="utf-8") as f:
        for i, x in audio.items():
            if i in done:
                continue
            f.write(json.dumps({"id": i, "text": " ".join((decode(x) or "").split())}) + "\n")
            f.flush()
            wrote += 1
    return {"written": wrote, "skipped": len(done & set(audio))}


def run(manifest: dict, audio: dict, decode: Decode, keep: Callable[[str, dict], Any] | None = None) -> dict[str, dict]:
    """Decode every clip after one unscored warm-up; {id: {text, latency_s, dur}}. `keep` is handed each as it lands."""
    if not audio:
        return {}
    decode(next(iter(audio.values())))
    out = {}
    for i, x in audio.items():
        t0 = time.perf_counter()
        text = decode(x)
        out[i] = {"text": " ".join((text or "").split()), "latency_s": round(time.perf_counter() - t0, 4),
                  "dur": manifest[i].get("dur")}
        if keep:
            keep(i, out[i])
    return out


def models_dir() -> str:
    return os.environ.get("COMMAND_BRIDGE_MODELS_DIR") or os.path.join(LIVE, "models")


SHERPA_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
"""Where sherpa-onnx publishes its converted models, each as `<model dir name>.tar.bz2`."""


def parakeet_dir_name(prec: str, version: str = "v2") -> str:
    return f"sherpa-onnx-nemo-parakeet-tdt-0.6b-{version}-{prec}"


def parakeet(prec: str, provider: str, version: str = "v2", hotwords: str | None = None) -> Decode:
    """parakeet-tdt-0.6b at a version and a precision, loaded as command_bridge.asr loads it.

    v2 is the English-only model the server runs; v3 is the same architecture trained on 25 European languages,
    Spanish among them, and takes the same sherpa-onnx loader, greedy, with no language hint. With `hotwords` (the
    newline-joined phrases, as config.hotword_phrases gives them) it is the server's BIASED build instead:
    modified_beam_search with the model's bpe.vocab, the phrases on each stream at config.hotwords_score(), which is
    what the server runs when greedy is not forced."""
    import sherpa_onnx
    if provider == "cuda":
        for b in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
            os.add_dll_directory(b)
            os.environ["PATH"] = b + os.pathsep + os.environ["PATH"]
    name = parakeet_dir_name(prec, version)
    d = os.path.join(models_dir(), name)
    enc, dec, join = (os.path.join(d, f"{k}.{prec}.onnx") for k in ("encoder", "decoder", "joiner"))
    tokens = os.path.join(d, "tokens.txt")
    missing = [p for p in (enc, dec, join, tokens) if not os.path.exists(p)]
    if missing:
        raise SystemExit(f"parakeet-{version}-{prec}: missing {missing[0]} (not downloaded; "
                         f"{SHERPA_RELEASES}/{name}.tar.bz2 unpacked into {models_dir()})")
    if hotwords is not None:
        from command_bridge import config as cb_config
        bpe = os.path.join(d, "bpe.vocab")
        if not os.path.exists(bpe):
            raise SystemExit(f"parakeet-{version}-{prec}: no bpe.vocab in {d}, so no hotword biasing")
        rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=enc, decoder=dec, joiner=join, tokens=tokens, num_threads=THREADS, model_type="nemo_transducer",
            decoding_method="modified_beam_search", hotwords_score=cb_config.hotwords_score(),
            modeling_unit="bpe", bpe_vocab=bpe, provider=provider)
    else:
        rec = sherpa_onnx.OfflineRecognizer.from_transducer(encoder=enc, decoder=dec, joiner=join, tokens=tokens,
                                                            num_threads=THREADS, model_type="nemo_transducer",
                                                            provider=provider)

    def decode(x) -> str:
        s = rec.create_stream(hotwords) if hotwords else rec.create_stream()
        s.accept_waveform(SR, x)
        rec.decode_stream(s)
        return s.result.text
    return decode


COHERE_MODELS = {"nano": "CohereLabs/cohere-transcribe-2.0-nano", "2b": "CohereLabs/cohere-transcribe-2.0"}
COHERE_LANGUAGES = ("en", "es", "zh", "auto")


def cohere(size: str, provider: str, language: str) -> Decode:
    """Cohere Transcribe 2 (Nano, 450M; or the 2B) loaded as the second pass's worker loads it (transformers, from the
    local cache only), float32 on the CPU or bfloat16 on CUDA, greedy. `language` is one of its codes, or `auto`: the
    model detects it per clip, which its card says matches a set language from 4 s up and helps on mixed speech.
    Needs a Python with torch and transformers (config.second_pass_python())."""
    os.environ["HF_HUB_OFFLINE"] = "1"                 # local only: never fetch a model for his audio
    import torch  # type: ignore[import-not-found]
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor  # type: ignore[import-not-found]
    torch.set_num_threads(THREADS)
    device = "cuda" if provider == "cuda" else "cpu"
    proc = AutoProcessor.from_pretrained(COHERE_MODELS[size])
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        COHERE_MODELS[size], dtype=torch.bfloat16 if device == "cuda" else torch.float32).to(device).eval()
    lang = None if language == "auto" else language

    def decode(x) -> str:
        inputs = proc.apply_transcription_request(x, language=lang).to(device, dtype=model.dtype)
        with torch.inference_mode():
            out = model.generate(**inputs)
        return proc.decode(out, skip_special_tokens=True, audio_chunk_index=inputs.get("audio_chunk_index"))[0]
    return decode


ENGINES: dict[str, Callable[[str], Decode]] = {
    f"parakeet-{p}": (lambda prov, p=p: parakeet(p, prov)) for p in ("fp32", "fp16", "int8")}
ENGINES["parakeet-v3-int8"] = lambda prov: parakeet("int8", prov, "v3")
for _size in COHERE_MODELS:
    for _lang in COHERE_LANGUAGES:
        ENGINES[f"cohere-{_size}-{_lang}"] = lambda prov, s=_size, la=_lang: cohere(s, prov, la)


# ---- versus: one build against another on his kept turns, with no reference --------------------------------------
#
# The question this answers is not "which is closer to the truth" (that is `compare`, against Whisper turbo) but
# "what would change if the server ran the new build": every word the new build hears differently from the one he
# talks to today, whether the change touches meaning or only fillers and spelling, and whether a turn looks Spanish,
# which v2 cannot transcribe at all. A second pass over the same kept audio, beside the Cohere shadow log.

FILLERS = frozenset({"um", "uh", "er", "erm", "ah", "eh", "hmm", "mm", "mhm", "uhm", "huh"})
SAME_WORD = {"okay": "ok", "alright": "allright", "yep": "yeah", "gonna": "goingto", "wanna": "wantto"}
"""Spellings of one word a recognizer is free to pick between. A change only between these is not a meaning change.
Applied after the words on each side of a change are joined, so "all right" and "alright" also compare equal."""


def word_changes(base: str, new: str, norm: Callable[[str], str]) -> list[dict[str, str]]:
    """Every run of words the two builds heard differently, as {op, base, new}; runs both heard alike are left out."""
    import difflib
    a, b = norm(base or "").split(), norm(new or "").split()
    return [{"op": op, "base": " ".join(a[i1:i2]), "new": " ".join(b[j1:j2])}
            for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes()
            if op != "equal"]


def _canon(words: str) -> str:
    kept = [w for w in words.replace("-", " ").replace("'", "").split() if w not in FILLERS]
    joined = "".join(kept)
    return SAME_WORD.get(joined, joined)


def meaning_changes(changes: list[dict[str, str]]) -> list[dict[str, str]]:
    """The changes that are more than a filler added or dropped, or a second spelling of the same word."""
    return [c for c in changes if _canon(c["base"]) != _canon(c["new"])]


SPANISH_WORDS = frozenset({
    "de", "la", "que", "el", "en", "y", "los", "se", "del", "las", "un", "por", "con", "una", "su", "para", "es",
    "al", "lo", "como", "pero", "sus", "le", "ya", "porque", "muy", "sobre", "hay", "donde", "quiero", "puedo",
    "hablar", "estoy", "eso", "esto", "bueno", "gracias", "si", "sí", "más", "también", "qué", "cómo", "está",
    "español", "ahora", "vamos", "tengo", "puedes", "hacer", "necesito", "entonces", "pues", "oye", "mira",
})
"""Common Spanish words that are not also common English ones ("no", "me", "a" and "o" are left out on purpose)."""
SPANISH_LETTERS = re.compile(r"[áéíóúñ¿¡]")


def spanish_score(text: str) -> float:
    """The share of a transcript's words that are common Spanish words, 0.0 to 1.0. Raw text, not normalized:
    Whisper's English normalizer strips the accents this also looks for."""
    words = re.findall(r"[\wáéíóúñü]+", (text or "").lower())
    return round(sum(w in SPANISH_WORDS for w in words) / len(words), 3) if words else 0.0


def looks_spanish(text: str) -> bool:
    """A turn reads as Spanish when a third of its words (and at least three) are, or it carries a Spanish letter."""
    words = re.findall(r"[\wáéíóúñü]+", (text or "").lower())
    return bool(SPANISH_LETTERS.search(text or "")) or (len(words) >= 3 and spanish_score(text) >= 1 / 3)


def read_jsonl_by(path: str | None, key: str) -> dict:
    """{row[key]: row} for every line of a JSONL file that has `key`; {} when the file is absent."""
    out: dict = {}
    if not path or not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if key in r:
                out[r[key]] = r
    return out


def versus_row(turn: int, base: dict, new: dict, live: dict | None, cohere: dict | None,
               norm: Callable[[str], str]) -> dict[str, Any]:
    """PURE. One turn's line: both builds' text, what the server heard live, Cohere's text when it had the turn,
    the word changes from base to new, which of them change meaning, and how Spanish each side reads."""
    changes = word_changes(base["text"], new["text"], norm)
    ref_words = len(norm(base["text"] or "").split())
    live_text = (live or {}).get("text")
    live_words = norm(live_text).split() if live_text is not None else None
    return {
        "turn": turn, "wall": (live or {}).get("wall"), "dur": base.get("dur"),
        "live": live_text, "base": base["text"], "new": new["text"],
        "cohere": (cohere or {}).get("cohere"),
        "changes": changes, "meaning_changes": meaning_changes(changes),
        "edits_vs_base": edits(norm(base["text"] or "").split(), norm(new["text"] or "").split()),
        "base_words": ref_words,
        # Against what the server actually heard: the live build is fp32 on the GPU with hotwords, so the int8
        # replay of v2 is not the same text, and only the live text is what he saw.
        "live_words": len(live_words) if live_words is not None else None,
        "base_edits_vs_live": edits(live_words, norm(base["text"] or "").split()) if live_words is not None else None,
        "new_edits_vs_live": edits(live_words, norm(new["text"] or "").split()) if live_words is not None else None,
        "spanish": {"base": spanish_score(base["text"]), "new": spanish_score(new["text"]),
                    "likely": looks_spanish(new["text"])},
        "base_latency_s": base.get("latency_s"), "new_latency_s": new.get("latency_s"),
    }


YARDSTICK = ("Both builds run at int8 on the CPU, because v3 ships only as int8 and the GPU holds the live voice; "
             "that keeps the comparison about the model, not the precision. The live server runs v2 at fp32 on the "
             "GPU with hotwords, so its text differs from the int8 replay: judge v3 by new_change_vs_live_pct "
             "against base_change_vs_live_pct, and change_vs_base_pct only as the model-to-model difference.")
SPANISH_LIMIT = ("Spanish is guessed from common Spanish words and Spanish letters in v3's text, a first pass: it "
                 "misses a short Spanish turn (under three words, no accent) and a turn mixing languages, and it says "
                 "nothing about whether v3 transcribed the Spanish correctly. Listen to the listed turns to know.")


def versus_summary(rows: list[dict[str, Any]], base_name: str, new_name: str) -> dict[str, Any]:
    """PURE. Corpus-level: how far the new build moves from the base (edits over base words), how many turns change
    meaning, which turns look Spanish, and both builds' decode latency."""
    edits_n = sum(r["edits_vs_base"] for r in rows)
    words_n = sum(r["base_words"] for r in rows)
    lat = {k: [r[f"{k}_latency_s"] for r in rows if r.get(f"{k}_latency_s") is not None] for k in ("base", "new")}
    meaning = [r for r in rows if r["meaning_changes"]]
    with_live = [r for r in rows if r.get("live_words")]
    live_n = sum(r["live_words"] for r in with_live)
    return {
        "base": base_name, "new": new_name, "turns": len(rows),
        "yardstick": YARDSTICK,
        "base_change_vs_live_pct": round(100 * sum(r["base_edits_vs_live"] for r in with_live) / live_n, 2)
        if live_n else None,
        "new_change_vs_live_pct": round(100 * sum(r["new_edits_vs_live"] for r in with_live) / live_n, 2)
        if live_n else None,
        "live_words": live_n, "turns_with_live_text": len(with_live),
        "change_vs_base_pct": round(100 * edits_n / words_n, 2) if words_n else None, "base_words": words_n,
        "turns_changed": sum(1 for r in rows if r["changes"]),
        "turns_meaning_changed": len(meaning),
        "meaning_changed_turns": [r["turn"] for r in meaning][:50],
        "spanish_turns": [r["turn"] for r in rows if r["spanish"]["likely"]],
        "spanish_limit": SPANISH_LIMIT,
        **{f"{k}_latency_ms_p50": round((pct(v, .5) or 0) * 1000) if v else None for k, v in lat.items()},
        **{f"{k}_latency_ms_p90": round((pct(v, .9) or 0) * 1000) if v else None for k, v in lat.items()},
    }


def heard_by(engine: str, provider: str, folder: str, manifest: dict, audio: dict,
             load: Callable[[str], Decode], said: dict[str, str]) -> dict[str, dict]:
    """What one build hears in each clip: what an earlier run saved in `folder`, then the rest, saved as it lands with
    when he said it (`said`), by which the server expires it. The model is loaded only when a clip is left to hear."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"versus.{engine}.{provider}.jsonl")
    had = {i: r for i, r in read_jsonl_by(path, "id").items() if i in audio}
    left = {i: x for i, x in audio.items() if i not in had}
    if left:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n")                  # ends a line a stopped run cut short, or the next would be lost in it

            def keep(i: str, row: dict) -> None:
                f.write(json.dumps({"id": i, "wall": said[i], **row}, ensure_ascii=False) + "\n")
                f.flush()
            had.update(run(manifest, left, load(provider), keep))
    return had


def versus(set_dir: str, base_name: str, new_name: str, out_path: str, provider: str, since_turn: int, limit: int,
           log_path: str | None, cohere_path: str | None,
           make: dict[str, Callable[[str], Decode]] | None = None) -> dict[str, Any]:
    """Both builds over the same kept turns, one loaded at a time, one line per turn appended to `out_path`.

    Turns already in `out_path` are skipped, so a later run adds only new turns; and each build's text is saved clip by
    clip (`heard_by`), so a run stopped anywhere loses the one clip it was on. Nothing is
    written outside the session folder that holds the audio (check_inside), and nothing is sent anywhere."""
    make = make or ENGINES
    for e in (base_name, new_name):
        if e not in make:
            raise SystemExit(f"unknown engine {e}: one of {', '.join(make)}")
    check_inside(set_dir, out_path)
    done = read_jsonl_by(out_path, "turn")
    # Pick the turns by file name first and read only those: a smoke run of 5 must not load all of his kept audio.
    ids = sorted((f[:-4] for f in os.listdir(set_dir) if f.endswith(".wav") and f[:-4].isdigit()), key=int)
    ids = [i for i in ids if int(i) > since_turn and int(i) not in done]
    ids = ids[:limit] if limit else ids
    audio = {i: read_wav(os.path.join(set_dir, f"{i}.wav")) for i in ids}
    manifest = {i: {"id": i, "set": "regular", "dur": round(x.size / SR, 2)} for i, x in audio.items()}
    said = {i: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(os.path.getmtime(os.path.join(set_dir, f"{i}.wav"))))
            for i in ids}
    norm, norm_name = normalizer()
    heard = {}
    for e in (base_name, new_name):        # one model in memory at a time
        heard[e] = heard_by(e, provider, work_dir(set_dir), manifest, audio, make[e], said)
    live, cohere = read_jsonl_by(log_path, "id"), read_jsonl_by(cohere_path, "turn")
    rows = [versus_row(int(i), heard[base_name][i], heard[new_name][i], live.get(int(i)), cohere.get(int(i)), norm)
            for i in ids]
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "a", encoding="utf-8") as f:
        for i, r in zip(ids, rows, strict=True):
            r["wall"] = r["wall"] or said[i]           # a turn the log no longer has: when its audio was kept
            f.write(json.dumps({"base_engine": base_name, "new_engine": new_name, "provider": provider, **r},
                               ensure_ascii=False) + "\n")
    every = rows + [r for r in done.values() if r.get("base_engine") == base_name and r.get("new_engine") == new_name]
    return {"out": out_path, "normalizer": norm_name, "new_this_run": len(rows), "skipped_done": len(done),
            **versus_summary(every, base_name, new_name)}


# ---- replay: chosen kept turns, decoded several ways, to find why a word was misheard ------------------------------
#
# A short command is often misheard at its first sound, right after silence, and
# has to be said again. The kept audio holds that sound (it starts in near-silence), so the question is the decode. Each chosen
# turn is decoded as it was kept, with a longer run of silence in front, and with the server's biased beam search, so
# the fix is picked from numbers on his own turns. Nothing is written outside the session folder.

PREROLL_S = 0.2
"""The silence the server already keeps before detected speech (asr.UtteranceBuffer.preroll_samples)."""


def lead_in(x, lead_s: float):
    """`x` with silence added in front so its lead-in comes to `lead_s` (the kept audio already carries PREROLL_S).
    A lead at or under PREROLL_S returns `x` unchanged."""
    import numpy as np
    extra = int(round(max(0.0, lead_s - PREROLL_S) * SR))
    return x if extra <= 0 else np.concatenate([np.zeros(extra, dtype=np.float32), x])


def replay_rows(turns: list[str], audio: dict, variants: dict[str, Callable[[Any], str]]) -> list[dict[str, Any]]:
    """One row per turn: its text under each variant ({variant: text}), in the order the turns were named.
    A turn with no kept audio is named in the row as missing, never skipped silently."""
    rows = []
    for t in turns:
        if t not in audio:
            rows.append({"turn": t, "missing": True})
            continue
        rows.append({"turn": t, **{name: " ".join((dec(audio[t]) or "").split()) for name, dec in variants.items()}})
    return rows


def replay(set_dir: str, turns: list[str], lead_s: float, prec: str, provider: str, out_path: str,
           with_beam: bool) -> dict[str, Any]:
    """Decode the named kept turns: `as_is`, `lead` (lead-in to `lead_s`), and with `with_beam` `beam` (the
    server's biased build on the live hotword list). One model loaded per build, the turns read in place."""
    check_inside(set_dir, out_path)
    audio = {}
    for t in turns:
        p = os.path.join(set_dir, f"{t}.wav")
        if os.path.exists(p):
            audio[t] = read_wav(p)
    greedy = parakeet(prec, provider)
    variants: dict[str, Callable[[Any], str]] = {"as_is": greedy, "lead": lambda x: greedy(lead_in(x, lead_s))}
    rows = replay_rows(turns, audio, variants)
    if with_beam:
        from command_bridge import config as cb_config
        beam = parakeet(prec, provider, hotwords=cb_config.hotword_phrases())
        by = {r["turn"]: r for r in replay_rows(turns, audio, {"beam": beam})}
        rows = [{**r, **({"beam": by[r["turn"]]["beam"]} if "beam" in by.get(r["turn"], {}) else {})} for r in rows]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return {"out": out_path, "turns": len(turns), "missing": sum(1 for r in rows if r.get("missing")),
            "lead_s": lead_s, "engine": f"parakeet-{prec}", "provider": provider, "rows": rows}


def gpu_used_mib() -> int | None:
    try:
        q = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10, check=False).stdout
        return int(q.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def compare(engines: list[str], set_dir: str, ref_path: str, out_dir: str | None, provider: str, limit: int,
            make: dict[str, Callable[[str], Decode]] | None = None, gpu: Callable[[], int | None] = gpu_used_mib,
            ) -> dict[str, Any]:
    make = make or ENGINES
    unknown = [e for e in engines if e not in make]
    if unknown:
        raise SystemExit(f"unknown engine {unknown[0]}: one of {', '.join(make)}")
    check_inside(set_dir, out_dir)
    manifest, audio = load_set(set_dir, limit)
    with open(ref_path, encoding="utf-8") as f:
        ref = {r["id"]: r for r in (json.loads(line) for line in f if line.strip())}
    norm, norm_name = normalizer()
    rows = []
    for e in engines:                      # one at a time, each loaded after the last is let go
        g0, t0 = gpu(), time.perf_counter()
        dec = make[e](provider)
        load_s = time.perf_counter() - t0
        hyp = run(manifest, audio, dec)
        g1 = gpu()
        del dec
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            with open(os.path.join(out_dir, f"{e}.{provider}.jsonl"), "w", encoding="utf-8") as f:
                for i, h in hyp.items():
                    f.write(json.dumps({"id": i, **h}) + "\n")
        rows.append({"engine": e, "provider": provider, "load_s": round(load_s, 2), "clips": len(hyp),
                     "gpu_used_mib_before": g0, "gpu_used_mib_after": g1,
                     "gpu_delta_mib": g1 - g0 if g0 is not None and g1 is not None else None,
                     **score(manifest, ref, hyp, norm)})
    return {"set": set_dir, "reference": os.path.basename(ref_path), "normalizer": norm_name, "engines": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("--engines", required=True, help="comma-separated: " + ", ".join(ENGINES))
    c.add_argument("--provider", default="cpu", choices=("cpu", "cuda"))
    c.add_argument("--set", default=DEFAULT_SET, help="a set folder, or <sessions>/<session>.turn-audio read in place")
    c.add_argument("--ref", default=None, help="default: <set>/ref_turbo.jsonl, or <session>.asr-ab/ref_turbo.jsonl")
    c.add_argument("--out-dir", default=None, help="write each engine's per-clip text and latency here "
                                                    "(a turn-audio set: default <session>.asr-ab/, never outside)")
    c.add_argument("--limit", type=int, default=0, help="the first N clips only (a smoke run)")
    r = sub.add_parser("ref", help="write reference transcripts (Whisper turbo) for a set")
    r.add_argument("--set", required=True)
    r.add_argument("--out", default=None, help="default: <set>/ref_turbo.jsonl, or <session>.asr-ab/ref_turbo.jsonl")
    r.add_argument("--device", default="cuda", choices=("cpu", "cuda"))
    r.add_argument("--model", default=REF_MODEL)
    s = sub.add_parser("score")
    s.add_argument("--ref", required=True)
    s.add_argument("--set", default=DEFAULT_SET)
    s.add_argument("hyps", nargs="+")
    v = sub.add_parser("versus", help="one build against another on his kept turns: what would change, turn by turn")
    v.add_argument("--set", required=True, help="<sessions>/<session>.turn-audio, read in place")
    v.add_argument("--base", default="parakeet-int8",
                   help="v2 at int8, so precision matches v3; the live server runs fp32, so the summary also scores "
                        "both builds against the live text, which is the real yardstick")
    v.add_argument("--new", default="parakeet-v3-int8")
    v.add_argument("--provider", default="cpu", choices=("cpu", "cuda"),
                   help="cpu by default: the GPU holds the live voice")
    v.add_argument("--since-turn", type=int, default=0, help="only turns with a higher id")
    v.add_argument("--limit", type=int, default=0, help="at most N new turns this run (a smoke run)")
    rp = sub.add_parser("replay", help="named kept turns decoded as kept, with a longer lead-in, and biased beam")
    rp.add_argument("--set", required=True, help="<sessions>/<session>.turn-audio, read in place")
    rp.add_argument("--turns", required=True, help="comma-separated turn ids")
    rp.add_argument("--lead-s", type=float, default=0.5, help="the lead-in the `lead` variant brings each turn to")
    rp.add_argument("--prec", default="fp32", choices=("fp32", "fp16", "int8"),
                    help="fp32: the weights the server runs (on the CPU here, so the live GPU is left alone)")
    rp.add_argument("--provider", default="cpu", choices=("cpu", "cuda"))
    rp.add_argument("--beam", action="store_true", help="also the server's biased beam search on the live hotwords")
    rp.add_argument("--out", default=None, help="default <session>.asr-ab/replay.jsonl, never outside the session")
    args = ap.parse_args(argv)
    turns = is_turn_audio(args.set)
    if args.cmd == "replay":
        if not turns:
            raise SystemExit("replay reads his kept turns: --set must be <sessions>/<session>.turn-audio")
        out = replay(args.set, [t.strip() for t in args.turns.split(",") if t.strip()], args.lead_s, args.prec,
                     args.provider, args.out or os.path.join(work_dir(args.set), "replay.jsonl"), args.beam)
        print(json.dumps(out, indent=1, ensure_ascii=False))
        return 0
    default_ref = os.path.join(work_dir(args.set) if turns else args.set, "ref_turbo.jsonl")
    if args.cmd == "ref":
        out_path = args.out or default_ref
        check_inside(args.set, out_path)
        _, audio = load_set(args.set)
        out = {"ref": out_path, **build_ref(audio, out_path, whisper(args.model, args.device))}
    elif args.cmd == "versus":
        if not turns:
            raise SystemExit("versus reads his kept turns: --set must be <sessions>/<session>.turn-audio")
        sessions = os.path.dirname(os.path.normpath(args.set))
        session = os.path.basename(os.path.normpath(args.set))[: -len(".turn-audio")]
        out = versus(args.set, args.base, args.new, os.path.join(sessions, "parakeet-v3-shadow.jsonl"),
                     args.provider, args.since_turn, args.limit, os.path.join(sessions, f"{session}.jsonl"),
                     os.path.join(sessions, "cohere-shadow.jsonl"))
    elif args.cmd == "compare":
        out_dir = args.out_dir or (work_dir(args.set) if turns else None)
        out = compare([e.strip() for e in args.engines.split(",") if e.strip()], args.set,
                      args.ref or default_ref, out_dir, args.provider, args.limit)
    else:
        manifest, _ = load_set(args.set)
        with open(args.ref, encoding="utf-8") as f:
            ref = {r["id"]: r for r in (json.loads(line) for line in f if line.strip())}
        norm, norm_name = normalizer()
        rows = []
        for p in args.hyps:
            with open(p, encoding="utf-8") as f:
                hyp = {r["id"]: r for r in (json.loads(line) for line in f if line.strip())}
            rows.append({"file": os.path.basename(p), **score(manifest, ref, hyp, norm)})
        out = {"normalizer": norm_name, "files": rows}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
