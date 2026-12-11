"""An ID number in words about to be spoken: found before anything is synthesized, so `say` can refuse it.

JJ, on an EIN read out digit by digit: "Put it on the frame, don't don't speak it out loud." A spoken number reaches
anyone in the room and the recording, a frame only the screen. So a clip that would speak one is refused, and the
number goes on a frame.

Three shapes, each its own `kind`:
  * `id_number`: digits in groups joined by one dash or dot totalling at least ID_MIN_DIGITS: an EIN, SSN or
    routing number (9), an account or card number (13 to 19). A run joined by spaces or slashes is one number when a
    number word sits just before it (routing, account, EIN, SSN, card, tax, ID, number: "routing 021 000 021",
    "account 123456/789"), or, with no such word, when it is in an ID's own shape (`_id_shaped`): digit by digit, an
    SSN's 3-2-4, an EIN's 2-7, or a card's groups whose digits pass the Luhn check every card number carries. Any other
    spaced run is a list ("pids 49556 3256", "ports 8777 8779 8790 8810"), each of its numbers judged alone, and a
    slash otherwise never joins: "8777/8779/8790" is a list.
  * `phone_number`: a phone-shaped run (3-3-4, with brackets or a leading +1), its own rule so one setting
    (config.SAY_REFUSE_PHONE_NUMBERS) can switch it; not when it sits inside a longer list of numbers
    ("steps 20 60 250 600 1200").
  * `spelled_digits`: at least SPELLED_MIN_DIGITS digit words in a row ("eight four one ..."), "dash" between them
    allowed, "double" counting twice. And, only after a number word as above, digits read in pairs and tens ("EIN
    eighty-four, twelve, thirty-four ...": a teen or a tens word is two digits, "eighty four" two in all) or words
    mixed with numerals ("account twelve 34 fifty-six 78 nine"); unkeyed, that shape is a list (timings, run
    numbers) far more often than an ID.
  * An IBAN (`id_number` too): two letters, two check digits, then letters and digits, 15 to 34 in all, that pass
    the IBAN's own mod-97 check, or follow the word IBAN. No digit run sees one, since a letter ends a run.
What still speaks: IPv4 addresses and ISO dates are taken out before looking (a date followed by a number would join
into one run); clock times, counts with thousands commas (5,502), decimals, hashes and versions never reach nine digits
in one run, since a colon or comma is no separator and a letter ends a run.
"""
from __future__ import annotations

import re
from typing import Any

from . import config

ID_MIN_DIGITS = 9
SPELLED_MIN_DIGITS = 7

_SAFE = [
    re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\d|\.\d)"),   # an IPv4 address (a DNS setting is said aloud)
    re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)"),                 # an ISO date
]
_PHONE = re.compile(r"(?<![\w+])(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?![\w])")
# A run ends where a word ends, as it starts: digits glued to letters ("8767611088d01378", a hex hash) are a code, and
# without the end check the run stopped short of the letter and read as a ten-digit ID.
_RUN = re.compile(r"(?<![\w])\d+(?:[ \-.]\d+)*(?![\w])")
_GROUP = re.compile(r"\d+")
_SPACED_CHUNK = re.compile(r"\S+")
_LIST_BEFORE = re.compile(r"\d[ /]$")      # another number just before a phone shape: a list, not a phone
_LIST_AFTER = re.compile(r"^[ /]\d")       # ... or just after
_SSN_EIN = ([3, 2, 4], [2, 7])
_KEYED_RUN = re.compile(r"(?<![\w])\d+(?:[ \-./]\d+)*(?![\w])")  # what a number word makes one number, slash too
# A number word just before a run ("routing 021 000 021", "the account number is 123456/789", "Tax ID: 84 123 4567").
_NUMBER_WORD = re.compile(r"(?i)\b(?:routing|account|ein|ssn|card|tax|id|number)\b"
                          r"(?:[\s:#,]+(?:number|no\.?|is|was))*[\s:#,]*$")
_NUMBER_WORD_REACH = 40   # characters before a run that are looked at for the word
_DIGIT_WORDS = {"zero": 1, "oh": 1, "one": 1, "two": 1, "three": 1, "four": 1, "five": 1, "six": 1, "seven": 1,
                "eight": 1, "nine": 1}
_UNITS = {"one", "two", "three", "four", "five", "six", "seven", "eight", "nine"}   # what "eighty ___" takes in
_TWO_DIGIT_WORDS = {"ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
                    "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"}
_TENS = {"twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"}
_JOINERS = {"dash", "hyphen"}
# An IBAN as written: country letters, check digits, then groups of up to four, spaced or not.
_IBAN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2}\d{2}(?: ?[A-Za-z0-9]{1,4}){3,8}(?![A-Za-z0-9])")
# Each IBAN country and its one length (the IBAN registry). Only a token with a listed country, at exactly that length,
# gets the mod-97 try: trying every length let about one random letter-digit token in fifty pass (a hex hash too).
_IBAN_LENGTHS = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BH": 22, "BI": 27, "BR": 29,
    "BY": 28, "CH": 21, "CR": 22, "CY": 28, "CZ": 24, "DE": 22, "DJ": 27, "DK": 18, "DO": 28, "EE": 20, "EG": 29,
    "ES": 24, "FI": 18, "FK": 18, "FO": 18, "FR": 27, "GB": 22, "GE": 22, "GI": 23, "GL": 18, "GR": 27, "GT": 28,
    "HR": 21, "HU": 28, "IE": 22, "IL": 23, "IQ": 23, "IS": 26, "IT": 27, "JO": 30, "KW": 30, "KZ": 20, "LB": 28,
    "LC": 32, "LI": 21, "LT": 20, "LU": 20, "LV": 21, "LY": 25, "MC": 27, "MD": 24, "ME": 22, "MK": 19, "MN": 20,
    "MR": 27, "MT": 31, "MU": 30, "NI": 28, "NL": 18, "NO": 15, "OM": 23, "PK": 24, "PL": 28, "PS": 29, "PT": 25,
    "QA": 29, "RO": 24, "RS": 22, "RU": 33, "SA": 24, "SC": 31, "SD": 18, "SE": 24, "SI": 19, "SK": 24, "SM": 27,
    "SO": 23, "ST": 25, "SV": 28, "TL": 23, "TN": 24, "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20, "YE": 30,
}
_IBAN_WORD = re.compile(r"(?i)\biban\b[\s:#,]*(?:is\s+)?$")


def _mask(span: str) -> str:
    """Every digit hidden but the last two, so the refusal can name which number without saying it."""
    digits = [i for i, ch in enumerate(span) if ch.isdigit()]
    keep = set(digits[-2:])
    return "".join("•" if ch.isdigit() and i not in keep else ch for i, ch in enumerate(span))


def _blank(text: str, pattern: re.Pattern) -> str:
    return pattern.sub(lambda m: " " * len(m.group(0)), text)


def _luhn(digits: str) -> bool:
    """The check digit every card number carries; a list of ports or pids passes it about one time in ten."""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def _id_shaped(groups: list[str]) -> bool:
    """Whether numbers joined by spaces are one ID read in its own grouping rather than a list of numbers."""
    lens = [len(g) for g in groups]
    digits = "".join(groups)
    if len(digits) < ID_MIN_DIGITS:
        return False
    if all(n == 1 for n in lens) or lens in _SSN_EIN:
        return True
    return 13 <= len(digits) <= 19 and lens[0] == 4 and _luhn(digits)


def _phone_spans(rest: str) -> list[tuple[int, int]]:
    """Each phone-shaped run that is not one number in a longer list of numbers."""
    return [m.span() for m in _PHONE.finditer(rest)
            if not _LIST_BEFORE.search(rest[:m.start()]) and not _LIST_AFTER.search(rest[m.end():])]


def _id_spans(rest: str) -> list[tuple[int, int]]:
    """Each ID-shaped number: a dash- or dot-joined run of ID_MIN_DIGITS, or a spaced run in an ID's own shape; a
    spaced run in no such shape is a list, and each of its numbers is judged alone."""
    spans: list[tuple[int, int]] = []
    for m in _KEYED_RUN.finditer(rest):      # a number word before it: one number, however it is grouped
        if (sum(ch.isdigit() for ch in m.group(0)) >= ID_MIN_DIGITS
                and _NUMBER_WORD.search(rest[max(0, m.start() - _NUMBER_WORD_REACH):m.start()])):
            spans.append(m.span())
            rest = rest[:m.start()] + " " * (m.end() - m.start()) + rest[m.end():]
    for m in _RUN.finditer(rest):
        run = m.group(0)
        if " " in run and not _id_shaped(_GROUP.findall(run)):
            for c in _SPACED_CHUNK.finditer(run):
                if sum(ch.isdigit() for ch in c.group(0)) >= ID_MIN_DIGITS:
                    spans.append((m.start() + c.start(), m.start() + c.end()))
        elif sum(ch.isdigit() for ch in run) >= ID_MIN_DIGITS:
            spans.append(m.span())
    return spans


def _iban_ok(compact: str) -> bool:
    """The check every IBAN carries: its first four characters moved to the end, letters as 10..35, mod 97 is 1."""
    s = compact.upper()
    return int("".join(str(int(ch, 36)) for ch in s[4:] + s[:4])) % 97 == 1


def _iban_spans(rest: str) -> list[tuple[int, int]]:
    """Each IBAN: the leading groups of an IBAN-shaped run that make exactly its country's length and pass the check
    (a word or numbers after it may look like more groups), or the whole run when the word IBAN is just before it."""
    spans: list[tuple[int, int]] = []
    for m in _IBAN.finditer(rest):
        keyed = _IBAN_WORD.search(rest[max(0, m.start() - _NUMBER_WORD_REACH):m.start()])
        want = _IBAN_LENGTHS.get(m.group(0)[:2].upper())   # an unlisted country: no length, so no try
        groups = list(re.finditer(r"\S+", m.group(0)))
        ends = [g.end() for g in groups if want and len(m.group(0)[:g.end()].replace(" ", "")) == want]
        if ends and _iban_ok(m.group(0)[:ends[0]].replace(" ", "")):
            spans.append((m.start(), m.start() + ends[0]))
        elif keyed:
            spans.append(m.span())
    return spans


def _spelled_runs(text: str) -> list[tuple[int, list[tuple[int, int]]]]:
    """Each run of digit words as (digits, the spans of its digit words): "dash" between them allowed, "double"
    counting the next word twice."""
    runs: list[tuple[int, list[tuple[int, int]]]] = []
    run, spans = 0, []
    double = False
    for m in re.finditer(r"[a-z]+", text.lower()):
        word = m.group(0)
        if word in _DIGIT_WORDS:
            run += 2 if double else 1
            spans.append(m.span())
            double = False
        elif word == "double":
            double = True
        elif word in _JOINERS and run:
            continue
        else:
            if run:
                runs.append((run, spans))
            run, spans = 0, []
            double = False
    if run:
        runs.append((run, spans))
    return runs


def _number_runs(text: str) -> list[tuple[int, list[tuple[int, int]]]]:
    """Each run of digits read in pairs, tens or mixed with numerals as (digits, the spans it covers): digit words,
    teens and tens (two digits, and "eighty four" two in all), and numerals among them (their own digits); "dash"
    between them allowed, "double" counting the next word twice. A run must hold at least one number word: numerals
    alone are `_id_spans`'s. Counted as an ID only after a number word (`_hits`): unkeyed, such a run in his history
    was a list every time (timings, run numbers, an address read out, an order number and its price)."""
    runs: list[tuple[int, list[tuple[int, int]]]] = []
    run, spans, worded = 0, [], False
    double = after_tens = False

    def close() -> None:
        if run and worded:
            runs.append((run, spans))

    for m in re.finditer(r"[a-z]+|\d+", text.lower()):
        token = m.group(0)
        if token.isdigit():
            run += len(token)
        elif token in _UNITS and after_tens:
            pass                                  # "eighty four": the four is the tens word's second digit
        elif token in _DIGIT_WORDS:
            run += 2 if double else 1
        elif token in _TWO_DIGIT_WORDS:
            run += 2
        elif token == "double":
            double = True
            continue
        elif token in _JOINERS and run:
            continue
        else:
            close()
            run, spans, worded, double, after_tens = 0, [], False, False, False
            continue
        worded = worded or not token.isdigit()
        after_tens = token in _TENS
        double = False
        spans.append(m.span())
    close()
    return runs


def _looked_at(text: str) -> str:
    """The text with what may always be spoken (IPv4 addresses, ISO dates) blanked, every position kept."""
    for pattern in _SAFE:
        text = _blank(text, pattern)
    return text


def _hits(text: str) -> list[tuple[str, list[tuple[int, int]], int]]:
    """Every number that may not be spoken, as (kind, its spans, digits), phones first, then IDs, then spelled
    runs: the one reading `find` and `mask` both use, so what is refused and what is masked cannot differ."""
    rest = _looked_at(text)
    hits: list[tuple[str, list[tuple[int, int]], int]] = []
    phones = _phone_spans(rest)
    if config.SAY_REFUSE_PHONE_NUMBERS:
        hits += [("phone_number", [s], 10) for s in phones]
    for start, end in phones:            # a phone's digits never join a run, refused or not
        rest = rest[:start] + " " * (end - start) + rest[end:]
    for start, end in _iban_spans(rest):  # an IBAN is one number; its digits never join another run
        hits.append(("id_number", [(start, end)], 0))
        rest = rest[:start] + " " * (end - start) + rest[end:]
    hits += [("id_number", [s], 0) for s in _id_spans(rest)]
    hits += [("spelled_digits", spans, n) for n, spans in _spelled_runs(rest) if n >= SPELLED_MIN_DIGITS]
    hits += [("spelled_digits", spans, n) for n, spans in _number_runs(rest)
             if n >= SPELLED_MIN_DIGITS
             and _NUMBER_WORD.search(rest[max(0, spans[0][0] - _NUMBER_WORD_REACH):spans[0][0]])]
    return hits


def mask(text: str) -> str:
    """`text` with every number `find` would refuse masked as the refusal masks it, the same length, so the words of a
    message the shell split into several arguments map back one for one. What may be spoken comes back unchanged."""
    out = list(text)
    for kind, spans, _ in _hits(text):
        for start, end in spans:
            out[start:end] = "•" * (end - start) if kind == "spelled_digits" else _mask(text[start:end])
    return "".join(out)


_SPOKEN_AS = {"id_number": "an ID number", "phone_number": "a phone number", "spelled_digits": "a number spelled out"}


def refusal(hit: dict[str, Any]) -> dict[str, Any]:
    """The refusal of a clip `find` caught, the number masked: one set of words for the CLI and the server alike."""
    return {"spoke": False, "code": "speaks_id_number", "kind": hit["kind"],
            "error": f"HE DID NOT HEAR THAT — the clip would speak {_SPOKEN_AS.get(hit['kind'], 'a number')} "
                     f"({hit['masked']}) out loud",
            "remedy": "write the number into a frame in your lane folder, then say that it is on the frame "
                      "without the digits, with --show <frame>"}


def find(text: str) -> dict[str, Any] | None:
    """The first ID-shaped number in `text` as {kind, masked}, or None when it may be spoken."""
    hits = _hits(text)
    if not hits:
        return None
    kind, spans, n = hits[0]
    if kind == "spelled_digits":
        return {"kind": kind, "masked": f"{n} digits spoken as words"}
    start, end = spans[0]
    return {"kind": kind, "masked": _mask(text[start:end])}
