"""What the speech normaliser still leaves for Kokoro to misread, ranked, from what agents actually said to him.

    python scripts/speech_leftovers.py [--sessions <CB sessions dir>] [--out <file.md>] [--examples 3]

Reads every `say` an agent sent, from `<sessions>/*.commands.jsonl` (the text as the agent wrote it, before any
normalising), runs each one through `command_bridge.speech.normalize_for_speech` as this checkout has it, and scans
the result for the shapes the engine reads badly: symbols (`/`, `#`, `&`, `+`, `=`, arrows...), a unit abbreviation
after a number, a token mixing letters and digits (`AC17`, `x2`), a file name or path, an underscore identifier, and
a written abbreviation (`i.e.`). Prints one JSON summary and, with --out, writes a ranked note: per class, how many
occurrences and how many clips, and a few examples with their context.

Reads only; nothing leaves the machine. A string scan, not a judgement: each class is a candidate for a rule, and
whether the engine really misreads it is the round trip's job (`scripts/speechcheck.py terms`).
"""
from __future__ import annotations

import argparse
import ast
import collections
import glob
import json
import os
import re
import sys
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from command_bridge.speech import normalize_for_speech  # noqa: E402  (after sys.path)


def live_sessions() -> str:
    """The live checkout's sessions folder, from any worktree of it: git's common directory is the main checkout's
    `.git`, and the clips he heard are logged beside it, never in a worktree."""
    import subprocess
    out = subprocess.run(["git", "-C", ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                         capture_output=True, text=True, check=False)
    common = out.stdout.strip()
    if out.returncode != 0 or not common:
        raise SystemExit(f"cannot find the live checkout from {ROOT}: pass --sessions")
    return os.path.join(os.path.dirname(os.path.normpath(common)), "sessions")


def check_inside(sessions: str, out: str) -> None:
    """Refuse a note outside the sessions folder: it quotes snippets of the clips he heard."""
    root = os.path.normcase(os.path.abspath(sessions))
    if not os.path.normcase(os.path.abspath(out)).startswith(root + os.sep):
        raise SystemExit(f"{out} is outside {root}: a note quoting his clips stays in the sessions folder")

# Each class: a name, what the engine is expected to do with it, and the pattern over NORMALISED text.
CLASSES: list[tuple[str, str, re.Pattern]] = [
    ("arrow", "said as symbols or skipped", re.compile(r"->|=>|<-|→|←|⇒|↔")),
    ("slash", "read as 'slash'", re.compile(r"(?<=\S)/(?=\S)")),
    ("hash", "read as 'hash' or skipped", re.compile(r"#\w*")),
    ("ampersand", "read as 'and' or skipped", re.compile(r"\S*&\S*")),
    ("plus", "read as 'plus' or skipped", re.compile(r"\S*\+\S*")),
    ("equals", "read as 'equals' or skipped", re.compile(r"\S*=\S*")),
    ("asterisk", "read as 'asterisk' or skipped", re.compile(r"\S*\*\S*")),
    ("pipe", "read as 'vertical bar' or skipped", re.compile(r"\S*\|\S*")),
    ("at", "read as 'at'", re.compile(r"\S*@\S*")),
    ("backtick", "skipped or read aloud", re.compile(r"`[^`]*`?")),
    ("underscore", "an identifier: 'underscore' or run together", re.compile(r"\b\w*_\w+\b")),
    ("unit", "letters of a unit spelled or mangled",
     re.compile(r"\b\d[\d,.]*\s?(?:px|fps|Hz|kHz|MHz|GHz|dB|MiB|GiB|KiB|kb|mb|gb|ms/|s/|B|K|M|k|x|X|pt|em|rem|"
                r"mph|kph|km|cm|mm|kg|lbs?|oz|w|W|kW|V|mA)(?![\w-])")),
    ("letters+digits", "an identifier or code: letters and digits run together",
     re.compile(r"\b(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z\d]{2,}\b")),
    ("abbreviation", "read as letters ('ee gee', 'eye ee')", re.compile(r"\b(?:[A-Za-z]\.){2,}")),
    ("parenthesis", "often a skipped aside", re.compile(r"\([^)]*\)")),
]
# Not a class: a percent sign, which the engine was measured reading correctly.

POINT_MARK = re.compile(r"\[point:[^\]]*\]")
"""A say-and-point mark (`[point:A1]`), which `say` strips before synthesis (cli.py `_DEIXIS_MARK`): never spoken."""


def say_text(argv: Any) -> str | None:
    """The spoken text of a recorded `say`: its argv's positional, i.e. the longest element that is not a flag or
    a flag's value. The log stores argv as the repr of a list."""
    if isinstance(argv, str):
        try:
            argv = ast.literal_eval(argv)
        except (ValueError, SyntaxError):
            return None
    if not isinstance(argv, list):
        return None
    words = [a for i, a in enumerate(argv) if isinstance(a, str) and not a.startswith("--")
             and not (i > 0 and isinstance(argv[i - 1], str) and argv[i - 1] in VALUE_FLAGS) and a != "say"]
    text = max(words, key=len) if words else None
    return None if text == "-" else text      # `say -` reads stdin, which the log never saw


VALUE_FLAGS = {"--answers", "--lane", "--replaces", "--seen", "--session", "--show", "--voice", "--wait-max"}
"""The `say` flags that take a value (its parser), so the value is never taken for the spoken text."""


def clips(sessions: str) -> list[str]:
    """Every distinct text an agent asked to be spoken, across all sessions' command logs. No log at all is refused:
    "0 clips" would read as a clean result."""
    seen: set[str] = set()
    out = []
    logs = sorted(glob.glob(os.path.join(sessions, "*.commands.jsonl")))
    if not logs:
        raise SystemExit(f"no *.commands.jsonl in {sessions}: not a Command Bridge sessions folder")
    for p in logs:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("verb") != "say":
                    continue
                t = say_text(r.get("argv"))
                if t and t not in seen:
                    seen.add(t)
                    out.append(t)
    return out


def scan(texts: list[str], examples: int) -> list[dict[str, Any]]:
    """PURE. Per class: occurrences, clips holding one, the commonest tokens, and a few examples in context."""
    rows = []
    for name, why, pat in CLASSES:
        hits = 0
        clip_n = 0
        tokens: collections.Counter = collections.Counter()
        ex: list[str] = []
        for t in texts:
            said = normalize_for_speech(POINT_MARK.sub("", t))
            found = list(pat.finditer(said))
            if not found:
                continue
            clip_n += 1
            hits += len(found)
            for m in found:
                tokens[m.group(0)] += 1
            if len(ex) < examples:
                m = found[0]
                ex.append(said[max(0, m.start() - 45):m.end() + 45].replace("\n", " "))
        rows.append({"class": name, "engine": why, "occurrences": hits, "clips": clip_n,
                     "top_tokens": tokens.most_common(8), "examples": ex})
    return sorted(rows, key=lambda r: -r["clips"])


def note(rows: list[dict[str, Any]], n_clips: int) -> str:
    lines = ["# What Kokoro may still misread after the spoken-forms branch", "",
             f"Every distinct `say` text in the command logs ({n_clips} clips), through this branch's normaliser, "
             "then scanned. Ranked by clips holding the class. A candidate list, not a verdict: the round trip "
             "(`speechcheck.py terms`) decides what the engine really misreads.", ""]
    for r in rows:
        if not r["clips"]:
            continue
        lines.append(f"## {r['class']}: {r['clips']} clips, {r['occurrences']} occurrences")
        lines.append(f"Expected trouble: {r['engine']}. Commonest: "
                     + ", ".join(f"`{t}` x{c}" for t, c in r["top_tokens"]))
        lines += [f"- …{e}…" for e in r["examples"]]
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--sessions", default=None, help="default: the live checkout's sessions folder")
    ap.add_argument("--out", default=None, help="write the ranked note here (markdown), inside the sessions folder")
    ap.add_argument("--examples", type=int, default=3)
    a = ap.parse_args(argv)
    sessions = a.sessions or live_sessions()
    if a.out:
        check_inside(sessions, a.out)
    texts = clips(sessions)
    rows = scan(texts, a.examples)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(note(rows, len(texts)))
    print(json.dumps({"clips": len(texts),
                      "classes": [{k: r[k] for k in ("class", "clips", "occurrences")} for r in rows]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
