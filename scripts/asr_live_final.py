"""Pair what the page showed him while he spoke with the turn's final text: how often they differ, and which was right.

    python scripts/asr_live_final.py [--session main | --log <timing log>] [--since 2026-12-09T11:30] [--until ...]
                                     [--cohere <sessions>/cohere-shadow.jsonl] [--out FILE] [--rows]

The preview the page shows is a decode of the utterance so far, every 0.7 s; the final is a second decode at the close,
of audio no preview heard (his last syllables and the silence up to the close). Each preview sent is stamped
`asr_partial` with its text, and `turn_logged` carries the final's. Per turn this pairs the LAST preview with the final,
adds the Cohere shadow's text for the same turn when there is one (`cohere-shadow.jsonl`), and the kept audio's path
(`<session>.turn-audio/<turn id>.wav`), so the differing turns can be scored by ear.

Each pair is one of:
  same          the same words (case and punctuation aside)
  final_longer  the preview's words begin the final's: the final only heard more of the same sentence
  differs       the final changed words the preview had: the case he reported

The rows hold his words, so `--out` is refused outside the session folder that holds his turns (default:
`<sessions>/<session>.asr-ab/live-final.jsonl`). Reads the timing log only; needs no server and loads no model.
Exit 0 when the log is readable (it reports, it does not judge); 2 when it can't be read."""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

STAGES = ("asr_partial", "utterance_end", "turn_logged")


_NORMALIZE: Any = None


def _normalizer() -> Any:
    """Whisper's English normalizer when `transformers` imports (as scripts/asr_ab.py scores), so "two PM" and "2 pm"
    are the same words; else None, and words are only lower-cased and stripped."""
    global _NORMALIZE
    if _NORMALIZE is None:
        try:
            import logging
            logging.getLogger("transformers").setLevel(logging.ERROR)
            from transformers.models.whisper.english_normalizer import EnglishTextNormalizer
            _NORMALIZE = EnglishTextNormalizer({})
        except Exception:  # noqa: BLE001 — no transformers: the plain form
            _NORMALIZE = False
    return _NORMALIZE or None


def normalizer_name() -> str:
    return "whisper_english" if _normalizer() else "plain"


SAME_WORD = {"ok": "okay"}
"""Spellings the normalizer leaves apart that are one word to him."""


def words(text: str | None) -> list[str]:
    """Lower case, punctuation off each word's ends, number forms made one (when the normalizer imports)."""
    norm = _normalizer()
    text = str(norm(text or "")) if norm else (text or "")
    out = []
    for w in text.split():
        n = w.strip(".,!?;:\"()[]{}…-—").lower()
        if n:
            out.append(SAME_WORD.get(n, n))
    return out


def kind(preview: str | None, final: str | None) -> str:
    p, f = words(preview), words(final)
    if p == f:
        return "same"
    if p and f[: len(p)] == p:
        return "final_longer"
    # THE PREVIEW STOPS WHERE THE AUDIO DID: its last word may be the start of the final's word in that slot ("buil"
    # of "build"). Only the last word may be cut; any other difference is a change.
    if p and len(f) >= len(p) and f[: len(p) - 1] == p[:-1] and f[len(p) - 1].startswith(p[-1]):
        return "final_longer"
    return "differs"


def pair(records: Iterable[dict[str, Any]], cohere: dict[int, str] | None = None,
         audio_dir: str | None = None, finals: dict[int, str] | None = None) -> list[dict[str, Any]]:
    """PURE but for the audio file check. Timing records in log order -> one row per logged turn that had a preview.

    A preview is stamped while he speaks, before its turn has a `utt` (given at the close), so it carries the
    segmenter's `buf_utt`; `utterance_end` carries both, and moves the previews of its `buf_utt` (keyed with the
    server's boot, since the segmenter's ids start again at a restart) onto the turn's `utt`."""
    last: dict[Any, dict[str, Any]] = {}
    count: dict[Any, int] = {}
    rows = []
    for r in records:
        stage = r.get("stage")
        buf = (r.get("server_boot"), r.get("buf_utt")) if r.get("buf_utt") is not None else None
        utt = r.get("utt")
        if stage == "asr_partial":
            key = utt or buf
            if key is None:
                continue
            last[key] = r
            count[key] = count.get(key, 0) + 1
            continue
        if stage == "utterance_end" and utt and buf in last:
            last[utt] = last.pop(buf)
            count[utt] = count.pop(buf, 0)
            continue
        if stage == "turn_logged" and utt not in last and buf in last:
            utt = utt or buf                       # no utterance_end in the window: the turn's own segmenter id
            last[utt], count[utt] = last.pop(buf), count.pop(buf, 0)
        if not utt:
            continue
        if stage == "turn_logged" and utt in last:
            turn = r.get("turn")
            prev = last.pop(utt)
            wav = os.path.join(audio_dir, f"{turn}.wav") if audio_dir and turn is not None else None
            # the stamp keeps 80 characters of the final; the turn log has all of it (the recognizer's own words
            # when the correction map changed them), so a long turn is not read as differing at its cut
            final = ((finals or {}).get(turn) if isinstance(turn, int) else None) or r.get("text") or ""
            rows.append({"turn": turn, "wall": r.get("wall"), "previews": count.pop(utt, 0),
                         "preview": prev.get("text") or "", "preview_audio_s": prev.get("audio_s"),
                         "final": final, "kind": kind(prev.get("text"), final),
                         **({"cohere": cohere[turn]} if cohere and turn in cohere else {}),
                         **({"audio": wav} if wav and os.path.exists(wav) else {})})
    return rows


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = {k: sum(1 for r in rows if r["kind"] == k) for k in ("same", "final_longer", "differs")}
    return {"turns": len(rows), **n,
            "differs_pct": round(100 * n["differs"] / len(rows), 1) if rows else None,
            "with_cohere": sum(1 for r in rows if "cohere" in r),
            "with_audio": sum(1 for r in rows if "audio" in r)}


def read_records(path: Path, since: str | None, until: str | None) -> list[dict[str, Any]]:
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not any(f'"{s}"' in line for s in STAGES):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            wall = str(d.get("wall") or "")
            if d.get("stage") not in STAGES or (since and wall < since) or (until and wall > until):
                continue
            out.append(d)
    return out


def read_cohere(path: str | None) -> dict[int, str]:
    if not path or not os.path.exists(path):
        return {}
    out = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d.get("turn"), int) and isinstance(d.get("cohere"), str):
                out[d["turn"]] = d["cohere"]
    return out


def read_finals(path: str | None) -> dict[int, str]:
    """{turn id: the recognizer's text} from the session's turn log: `raw_text` when the correction map changed the
    turn, else `text`. The timing stamp keeps only 80 characters."""
    if not path or not os.path.exists(path):
        return {}
    out = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d.get("id"), int):
                out[d["id"]] = str(d.get("raw_text") or d.get("text") or "")
    return out


def inside(folder: str, path: str) -> bool:
    root = os.path.normcase(os.path.abspath(folder))
    return os.path.normcase(os.path.abspath(path)).startswith(root + os.sep)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--since", default=None, help="ISO local time, e.g. 2026-12-09T11:30")
    ap.add_argument("--until", default=None)
    ap.add_argument("--log", default=None, help="a timing log file, instead of the session's in this checkout")
    ap.add_argument("--cohere", default=None, help="default: <sessions>/cohere-shadow.jsonl when it exists")
    ap.add_argument("--out", default=None, help="the rows as JSON lines; default <sessions>/<session>.asr-ab/"
                                                "live-final.jsonl; never outside the session folder")
    ap.add_argument("--rows", action="store_true", help="also print the differing rows")
    ap.add_argument("--plain", action="store_true", help="run without Whisper's normalizer (no transformers): number "
                                                         "forms and fillers then count as differing")
    a = ap.parse_args(argv)
    # NEVER A SILENT FALLBACK: without the normalizer "two PM" against "2 pm" reads as his words changing, so the count
    # would be wrong with nothing to say so. It runs plain only when asked, and the summary names what ran.
    if not a.plain and normalizer_name() != "whisper_english":
        print(json.dumps({"error": "Whisper's English normalizer is not importable here (install transformers), so "
                                   "number forms would count as differing; pass --plain to run without it"}))
        return 2
    if a.log:
        path = Path(a.log)
        sessions = str(path.parent)
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # this checkout's package, from any cwd
        from command_bridge import timing
        path = Path(timing.path(a.session))
        sessions = str(path.parent)
    out_path = a.out or os.path.join(sessions, f"{a.session}.asr-ab", "live-final.jsonl")
    if not inside(sessions, out_path):
        print(json.dumps({"error": f"{out_path} is outside {sessions}: rows of his words stay in the session folder"}))
        return 2
    try:
        records = read_records(path, a.since, a.until)
    except OSError as exc:
        print(json.dumps({"error": f"cannot read {path}: {exc}"}))
        return 2
    rows = pair(records, read_cohere(a.cohere or os.path.join(sessions, "cohere-shadow.jsonl")),
                os.path.join(sessions, f"{a.session}.turn-audio"),
                read_finals(os.path.join(sessions, f"{a.session}.jsonl")))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    out: dict[str, Any] = {**summarize(rows), "normalizer": normalizer_name(), "out": out_path}
    if a.rows:
        out["differing"] = [r for r in rows if r["kind"] == "differs"]
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
