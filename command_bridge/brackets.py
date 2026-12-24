"""His turn with the second pass kept as an edit: the words he saw, and the final decode's other reading in brackets.

The page shows him a preview while he speaks (a decode of the utterance so far); at the close a second decode, the
final, hears the whole utterance and can differ from it, better or worse (on his turns it broke a right preview more
often than it fixed a wrong one). Neither is always right, so the turn keeps both: the words he SAW are the text, and
where the final heard other words its reading follows right after them as "[or: ...]". The agent reading the turn
picks from context. His ruling, after seeing three of his own turns in this shape: "Nice, I like it, perfect."

The rules:
- the base is the last preview, as he saw it, punctuation and case included;
- a change is bracketed right after the preview words it changes; a word the final dropped or added is bracketed with
  its neighbour, so the bracket always has words on both sides ("tie the rope up [or: rope] round");
- words the final heard past where the preview stopped are plain (he never saw another reading of them), and so is
  the final's word where the preview stopped mid-word ("buil" -> "build");
- inside a bracket the case is the preview's there: a word both heard reads as he saw it ("we [or: we will] ship"),
  and a capital that only marks where a sentence starts follows the preview ("we [or: wii] ship", no capital
  mid-sentence);
- never a bracket for punctuation or case, fillers (um, uh, mm, huh), a doubled word (the single is kept), or number
  forms ("five" and "5", "twenty five" and "25"); a number that cannot be shown to be the same ("three thirty" and
  "330") is a bracket.

Pure: no I/O. bracket(preview, final) -> (text, how many brackets).
"""
from __future__ import annotations

import difflib
import re

FILLERS = frozenset({"um", "uh", "huh", "mm", "hmm", "mhm", "mm-hmm", "uh-huh", "ah", "er"})
"""Sounds with no word in them: a change between two of these changes nothing he meant."""

SAME_WORD = {"ok": "okay"}
NUMBERS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen twenty".split())}
NUMBERS.update({w: str(10 * i) for i, w in enumerate("thirty forty fifty sixty seventy eighty ninety".split(), 3)})
"""The number words number_value reads. A number is one word to him however it is said: before the two readings are
lined up, each run of words that says one number ("twenty five", "one hundred", "1,000", "five") is folded into one
token compared by its value (`fold`), so it lines up with its digits and never drags a changed word next to it into a
bracket."""
NUMBER_RUN_MAX = 8
"""The longest run of words read as one number ("two thousand three hundred and forty five" is seven)."""

_SCALES = {"thousand": 1000, "million": 10 ** 6, "billion": 10 ** 9}
_STRIP = ".,!?;:\"'()…-—"
_SENTENCE_END = (".", "!", "?")


def key(token: str) -> str:
    """What two words are compared by: case and the punctuation at their ends aside (numbers are `fold`'s)."""
    k = token.strip(_STRIP).lower()
    return SAME_WORD.get(k, k)


def fold(tokens: list[str]) -> tuple[list[str], list[str]]:
    """The words as he would read them, each run that says one number joined into one: (what is shown, what is
    compared). A number's compared form is its value, so "twenty five", "twenty-five" and "25" are one word."""
    shown: list[str] = []
    keys: list[str] = []
    i = 0
    while i < len(tokens):
        for j in range(min(len(tokens), i + NUMBER_RUN_MAX), i, -1):     # the longest run that is one number
            value = number_value(tokens[i:j])
            if value is not None:
                shown.append(" ".join(tokens[i:j]))
                keys.append(str(value))
                i = j
                break
        else:
            shown.append(tokens[i])
            keys.append(key(tokens[i]))
            i += 1
    return shown, keys


def number_value(tokens: list[str]) -> int | None:
    """The number these words say, or None when they are not one number by the usual grammar.

    "twenty five", "twenty-five", "one hundred", "a hundred", "five hundred and twelve", "twenty five hundred",
    "two thousand twenty six" and "1,000" each have one value. "three thirty" (a time? 330?) and "twenty twenty six"
    (a year said in pairs) do not, so they stay a bracket: a false bracket costs him a glance, a missed one hides a
    real difference.
    """
    words = [w.strip(_STRIP) for t in tokens for w in re.split(r"[-\s]+", t.strip(_STRIP).lower()) if w.strip(_STRIP)]
    if len(words) == 1 and words[0].replace(",", "").isdigit():
        return int(words[0].replace(",", ""))
    total = current = 0
    prev = None                                        # the kind of the word before: unit, tens, hundred, scale, and
    last_scale = None
    for i, w in enumerate(words):
        if w == "a" and i == 0 and len(words) > 1 and (words[1] == "hundred" or words[1] in _SCALES):
            current, prev = 1, "unit"
        elif w in NUMBERS and int(NUMBERS[w]) < 20:
            v = int(NUMBERS[w])
            if prev == "unit" or (prev == "tens" and not 0 < v < 10):
                return None                            # "three five", "twenty twelve"
            current, prev = current + v, "unit"
        elif w in NUMBERS:
            if prev in ("unit", "tens"):
                return None                            # "three thirty", "twenty twenty"
            current, prev = current + int(NUMBERS[w]), "tens"
        elif w == "hundred":
            if not 0 < current < 100 or prev not in ("unit", "tens"):
                return None                            # "twenty five hundred" is 2500; "one hundred hundred" is not one
            current, prev = current * 100, "hundred"
        elif w in _SCALES:
            if current == 0 or prev == "and" or (last_scale is not None and _SCALES[w] >= last_scale):
                return None
            total, current, prev, last_scale = total + current * _SCALES[w], 0, "scale", _SCALES[w]
        elif w == "and" and prev in ("hundred", "scale"):
            prev = "and"
        else:
            return None
    if prev in (None, "and"):
        return None
    return total + current


def _starts_sentence(tokens: list[str], i: int) -> bool:
    """Whether the word at i starts a sentence: the first word, or the one after a full stop, ! or ?."""
    return i == 0 or tokens[i - 1].endswith(_SENTENCE_END)


def _as_preview_would(word: str, preview_word: str, preview_starts: bool, final_starts: bool) -> str:
    """The final's first bracketed word in the case the preview has there.

    Only a capital that is about where a sentence starts moves: the final's capital for starting a sentence the preview
    did not start ("we [or: wii]"), or the preview's capital for one it did ("Oars [or: The doors]"). "I", "NASA",
    "GitHub" keep their own capitals.
    """
    if not word or not preview_word or not word[0].isalpha():
        return word
    title = word[0].isupper() and word[1:] == word[1:].lower()
    is_i = word.lower() == "i" or word.lower().startswith("i'")
    if title and not is_i and final_starts and preview_word[0].islower():
        return word[0].lower() + word[1:]
    if word[0].islower() and preview_word[0].isupper() and preview_starts:
        return word[0].upper() + word[1:]
    return word


def bracket(preview: str | None, final: str | None) -> tuple[str, int]:
    """The turn's text: the preview with the final's other readings in "[or: ...]", and how many brackets."""
    final = final or ""
    if not (preview or "").split():
        return final, 0
    p, pk = fold((preview or "").split())
    f, fk = fold(final.split())
    out: list[str] = []
    n = 0
    last_equal: tuple[int, str, str] | None = None    # (its place in out, preview token, final token)
    borrow_next = False                                # the next equal run gave its first token to a bracket
    ops = difflib.SequenceMatcher(a=pk, b=fk, autojunk=False).get_opcodes()
    for idx, (op, i1, i2, j1, j2) in enumerate(ops):
        if op == "equal":
            start = 1 if borrow_next else 0
            borrow_next = False
            out.extend(p[i1 + start:i2])
            if i2 - i1 > start:
                last_equal = (len(out) - 1, p[i2 - 1], f[j2 - 1])
            continue
        if i1 == len(p):                               # past where the preview stopped: plain
            out.extend(f[j1:j2])
            continue
        span_p, span_f = pk[i1:i2], fk[j1:j2]
        cut = (i2 == len(p) and op == "replace" and len(span_f) >= len(span_p)
               and span_f[:len(span_p) - 1] == span_p[:-1] and span_f[len(span_p) - 1].startswith(span_p[-1]))
        if cut:                                        # the preview stopped mid-word: the final's words, plain
            out.extend(f[j1:j2])
            continue
        if set(span_p) | set(span_f) <= FILLERS:       # a filler for a filler: what he saw stays
            out.extend(p[i1:i2])
            continue
        if not span_p and all(w in {fk[j1 - 1] if j1 else None, fk[j2] if j2 < len(fk) else None} for w in span_f):
            continue                                   # the final doubled a word: keep the single
        if not span_f and all(w in {pk[i1 - 1] if i1 else None, pk[i2] if i2 < len(pk) else None} for w in span_p):
            continue                                   # the preview doubled a word: keep the single
        pw, fw = p[i1:i2], f[j1:j2]
        borrowed_first = False
        if not pw or not fw:                           # a word dropped or added: bracket it with its neighbour
            if last_equal is not None and last_equal[0] == len(out) - 1:
                out.pop()                              # the neighbour both heard reads in the bracket as he saw it
                pw, fw = [last_equal[1], *pw], [last_equal[1], *fw]
                borrowed_first = True
            elif idx + 1 < len(ops) and ops[idx + 1][0] == "equal":
                pw, fw = [*pw, p[i2]], [*fw, p[i2]]
                borrow_next = True
        if j2 > j1 and pw and not borrowed_first:      # the bracket opens on a word only the final heard
            fw = [_as_preview_would(fw[0], pw[0], _starts_sentence(p, i1), _starts_sentence(f, j1)), *fw[1:]]
        out.extend(pw)
        out.append(f"[or: {' '.join(fw) or 'nothing'}]")
        n += 1
        last_equal = None
    return " ".join(out), n
