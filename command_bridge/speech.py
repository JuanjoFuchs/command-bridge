"""command_bridge.speech — the string an agent WROTE against the string a listener NEEDS.

Two different jobs live here, both of them string work sitting between the caller's text and
whichever engine answers, and neither of them a property of the voice model:

  * :func:`normalize_for_speech` — say technical terms as terms (spec 008, FR2).
  * :func:`segments` — break a reply where its MEANING breaks, not only where a full stop
    lands (spec 008, FR3).

**The defect this module exists for, measured rather than assumed (2026-08-19).** The dot in a
technical term is not turned into a pause. It is **DROPPED**, and the digits either side run
together into a different number:

    synthesized `0.2.6`   -> the recognizer hears `026`
    synthesized `1.0.0`   -> the recognizer hears `100`  ("one hundred")
    synthesized `config.py` -> `Config Py`

There is no silence to remove — a real sentence boundary measured 990 ms and a dotted term
measured **none at all**. That makes this worse than a pacing problem: a pause is a term arriving
awkwardly, an elision is a term arriving **wrong**, with nothing in the sound to say anything was
lost. So the fix is to make the separator AUDIBLE, which is the opposite of what the original
report's diagnosis implied.

**Why words and not digits.** `0 point 2 point 6` would probably read correctly too — but it still
hands three number tokens to the engine's own text frontend, and that frontend is precisely the
black box that is mangling them (TC5 forbids modifying it). The word form hands it no numbers at
all, and it is the form the spec MEASURED round-tripping back to `0.2.6`. Measured evidence beat
a plausible shortcut.

**The danger here is the opposite rule firing, and it is silent (TC2).** A rule that rewrites an
ellipsis, an abbreviation like `e.g.`, or a sentence-final period changes what he hears with
nothing to signal that it did. Every pattern below is therefore written to be NARROW, and every
one of them has a counter-case in `tests/test_speech_normalize.py` proving where it does not fire.
A rule with no counter-case is a rule you cannot tell is over-firing.
"""
from __future__ import annotations

import re

# --------------------------------------------------------------------------- the separators

POINT = " point "
"""How a dotted NUMBER is separated. `0.2.6` is "zero point two point six" and `3.5` is "three
point five" — the same construction, read the same way, which is why they must not diverge."""

DOT = " dot "
"""How a dotted IDENTIFIER, file extension or domain is separated — `config.py` is "config dot
py", because that is how an engineer says it out loud."""


# ------------------------------------------------------------------- numbers, spelled out

_ONES = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen",
)
_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")

_CARDINAL_MAX_DIGITS = 6
"""Above six digits a version segment is not a version segment, and a "one hundred twenty three
million…" reading is more likely to be wrong than the digits were. Longer runs fall back to
digit-by-digit, which is always sayable and never mis-groups."""


def _cardinal(n: int) -> str:
    """`26` -> "twenty six". Only ever called for values inside `_CARDINAL_MAX_DIGITS`."""
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, rest = divmod(n, 10)
        return _TENS[tens] + (f" {_ONES[rest]}" if rest else "")
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        return f"{_ONES[hundreds]} hundred" + (f" {_cardinal(rest)}" if rest else "")
    thousands, rest = divmod(n, 1000)
    return f"{_cardinal(thousands)} thousand" + (f" {_cardinal(rest)}" if rest else "")


def _digit_by_digit(part: str) -> str:
    """`14` -> "one four". The reading a DECIMAL fraction gets, and the safe fallback everywhere."""
    return " ".join(_ONES[int(c)] for c in part)


def _number_part(part: str, *, spell_digits: bool) -> str:
    """One dot-separated numeric component, as words.

    A leading zero is read digit-by-digit whatever the caller asked for: `1.02.3` read as
    "one point two point three" has silently lost a digit, which is the same class of failure as
    the elision this module exists to fix.
    """
    if spell_digits or len(part) > _CARDINAL_MAX_DIGITS or (len(part) > 1 and part[0] == "0"):
        return _digit_by_digit(part)
    return _cardinal(int(part))


def _say_number(match: re.Match) -> str:
    """`0.2.6` -> "zero point two point six"; `3.14` -> "three point one four".

    THE TWO SHAPES ARE READ DIFFERENTLY BY PEOPLE, so they are read differently here:

    * **three or more parts** is a version, and every part is a whole number —
      `1.10.2` is "one point ten point two", never "one point one zero point two".
    * **two parts** is a decimal, and English reads the fraction digit by digit —
      `3.14` is "three point one four", not "three point fourteen". `3.5` is a single digit, so
      both readings agree and it comes out "three point five" as the spec requires.
    """
    parts = match.group(1).split(".")
    decimal = len(parts) == 2
    said = [
        _number_part(part, spell_digits=decimal and i > 0 and len(part) > 1)
        for i, part in enumerate(parts)
    ]
    # A SPACE WHEN A LETTER FOLLOWS, because the trailing guard deliberately allows one. `1.5x`
    # is a real thing to say and is heard as "fifteen ex" today — but "five" + "x" glued together
    # is "fivex", a word no engine can pronounce, so the seam has to be reopened here.
    end = match.end()
    glued = end < len(match.string) and (match.string[end].isalpha() or match.string[end] == "_")
    return POINT.join(said) + (" " if glued else "")


# -------------------------------------------------------------------------------- the rules

_DOTTED_NUMBER = re.compile(r"(?<![\w.$£€¥])(\d+(?:\.\d+)+)(?!\d)")
"""A version or a decimal: digits, then at least one `.digits` group.

The lookbehind is doing three jobs at once and each one is a counter-case in the tests:

* `\\w` stops it reaching into an identifier — the `1.2` inside `python3.11.2` is not a version;
* `.` stops it re-entering a token this pass already stepped over;
* the currency symbols stop it firing on `$3.50`, which the engine ALREADY reads correctly as
  money. Rewriting that to "$three point five zero" would take a correct reading and break it,
  which is exactly the silent over-normalisation TC2 forbids.

The trailing guard is `(?!\\d)` and not `(?!\\w)` on purpose: `1.5x` should be voiced (it is
currently heard as "fifteen ex"), and a sentence-final period after `0.2.6.` must still be
allowed to follow.
"""

_DOTTED_WORD = re.compile(r"(?<![\w.])([A-Za-z_][\w-]*(?:\.[a-z][a-z0-9_-]+)+)(?!\w)")
"""An identifier, a file extension or a domain: `config.py`, `example.com`,
`command_bridge.config.speech_speed`.

**Every component after a dot must start LOWERCASE and be at least two characters**, and that
one clause is what keeps this rule off the things AC2 forbids:

* `e.g.` / `i.e.` — the tail is a single character, so it never matches. "e dot g" would be
  gibberish (`e.g.` itself is said as "for example" by the spoken forms, which run first);
* `Ph.D` / `U.S.A` — the tail is uppercase, so it never matches;
* `ready. It is ready now.` — a sentence-final period is followed by WHITESPACE, and this
  pattern allows none, so a real sentence boundary is invisible to it;
* `Wait... really?` — the character after the first dot of an ellipsis is another dot, not a
  letter, so an ellipsis cannot start a match either.

An uppercase tail is rejected rather than accepted because the far more likely reading of
`Done.Next` is a missing space between two sentences, not an identifier.
"""

_LEADING_DOT = re.compile(r"(?<![\w.])\.([a-z][a-z0-9_-]+)(?!\w)")
"""A dotfile or a bare extension with nothing on its left: `.env`, `.gitignore`.

Same shape as `_DOTTED_WORD`'s tail for the same reasons. The lookbehind excludes `.` so the
second and third dots of an ellipsis can never start a match, and excludes `\\w` so `1.` in a
numbered list and the `.` closing a sentence are both out of reach.
"""


def _say_dotted_word(match: re.Match) -> str:
    """`command_bridge.config.speech_speed` -> "command bridge dot config dot speech speed".

    The underscore goes too, and only inside a token this rule already matched. An underscore is
    not a sound — it is either read out as the word "underscore" or dropped, and neither is what
    an engineer says. Scoping it to the matched token is what keeps it from touching a bare
    `speech_speed` in prose, which is a counter-case in the tests.
    """
    return match.group(1).replace(".", DOT).replace("_", " ")


# ----------------------------------------------- spoken forms (spec 039): what a person would say
#
# Measured 2026-10-09 on kokoro/bm_daniel with Parakeet as the judge and the tokenizer's phonemes as
# the second witness: `AWS` is phonemized as the WORD "awz" (CLI "kly", ASR "asser", CI "sigh"),
# `$225` was heard as "dollar 225" (and at 2.0x the dollar vanished), `10/24` as "ten slash twenty
# four", `72°F` as "72 degrees F". The engine's own front end decides these, so the fix is to hand it
# no symbols at all: the words a person would say. Every rule is narrow and has a counter-case in
# `tests/test_spoken_forms.py`, because an over-firing rule is silent (spec 008 TC2).

_ORDINAL_WORDS = {
    1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh",
    8: "eighth", 9: "ninth", 10: "tenth", 11: "eleventh", 12: "twelfth", 13: "thirteenth",
    14: "fourteenth", 15: "fifteenth", 16: "sixteenth", 17: "seventeenth", 18: "eighteenth",
    19: "nineteenth", 20: "twentieth", 30: "thirtieth",
}
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December")


def _ordinal(n: int) -> str:
    if n in _ORDINAL_WORDS:
        return _ORDINAL_WORDS[n]
    tens, ones = divmod(n, 10)
    return f"{_TENS[tens]} {_ORDINAL_WORDS[ones]}"


def _year(y: int) -> str:
    """`2026` -> "twenty twenty six", `2005` -> "two thousand five", `26` -> 2026."""
    if y < 100:
        y += 2000
    if 2000 <= y < 2010:
        return "two thousand" + (f" {_ONES[y - 2000]}" if y > 2000 else "")
    hi, lo = divmod(y, 100)
    if lo == 0:
        return f"{_cardinal(hi)} hundred"
    if lo < 10:
        return f"{_cardinal(hi)} oh {_ONES[lo]}"
    return f"{_cardinal(hi)} {_cardinal(lo)}"


def _amount(digits: str) -> str:
    """A whole number as words, or the digits themselves when it is too long to read safely."""
    digits = digits.replace(",", "")
    if len(digits) > _CARDINAL_MAX_DIGITS:
        return digits
    return _cardinal(int(digits))


def _decimal(whole: str, frac: str | None) -> str:
    out = _amount(whole)
    return out + (POINT + _digit_by_digit(frac) if frac else "")


_TEMPERATURE = re.compile(r"(?<![\w.])(-|−|minus\s)?(\d+)(?:\.(\d+))?\s?°\s?([CFcf])\b")
"""`72°F`, `-5°C`, `21.5 °C`. Only with the degree sign AND a scale letter: a bare `72F` is too
often something else (a hex value, a model name)."""


def _say_temperature(m: re.Match) -> str:
    scale = "Fahrenheit" if m.group(4).lower() == "f" else "Celsius"
    sign = "minus " if m.group(1) else ""
    return f"{sign}{_decimal(m.group(2), m.group(3))} degrees {scale}"


_TIME = re.compile(
    r"(?<![\d:.])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])"
    r"(?:\s?(?:([AaPp])\.[Mm]\.|([AaPp])[Mm]\b))?")
"""`4:40 PM`, `9:05 am`, `6:00 p.m.`, `18:30`. Minutes are exactly two digits and a third colon
part is refused, so a timestamp `10:30:15` and a ratio `16:9` are left alone."""


def _say_time(m: re.Match) -> str:
    """`4:40 PM` -> "four forty P-M"; a 24-hour `16:00` -> "four P-M", on the clock he speaks.

    The engine reads `16:00` as the military "sixteen hundred", which nobody here says. A time is
    taken as 24-hour only when it says so: an hour past 12, hour 0, or a leading zero (`09:30`).
    `12:30` or `4:40` with no suffix marks no clock, so no A-M or P-M is invented for it."""
    hour, minute = int(m.group(1)), int(m.group(2))
    letter = m.group(3) or m.group(4)
    if not letter and (hour > 12 or hour == 0 or m.group(1).startswith("0")):
        letter = "p" if hour >= 12 else "a"
        hour = hour % 12 or 12
    words = _cardinal(hour)
    if minute == 0:
        words += "" if letter else " o'clock"
    elif minute < 10:
        words += f" oh {_ONES[minute]}"
    else:
        words += f" {_cardinal(minute)}"
    if letter:
        # Spelled the acronym way, so the letters are said as letters ("pee em").
        words += f" {letter.upper()}-M" + _stop_after(m, bool(m.group(3)))
    return words


_SENTENCE_OPENER = re.compile(
    r"\s+(?:The|This|That|These|Those|There|Then|It|It's|He|She|We|They|You|I|I'll|I'm|And|But|So|If|When|What|Where"
    r"|Why|How|Who|Which|A|An|No|Yes|Not|My|Your|Our|His|Her|Their)\b")
"""Words that, capitalised after `a.m.` or `p.m.`, can only be opening a sentence. Any other capital may be a name."""


def _stop_after(m: re.Match, dotted: bool) -> str:
    """The full stop of a dotted `a.m.` / `p.m.`, kept only where it also ended the sentence.

    The engine pauses a whole sentence at every ". ", so "eleven A-M. sharp" would stop mid-thought.
    The stop is kept at the end of the text or before a word that only opens a sentence ("11 a.m. The boats"). Before any
    other capital it is dropped: "11 a.m. Thursday", "10 p.m. ET" and "8 p.m. Quentin" are one thought, and a missing pause
    costs less than a wrong one."""
    if not dotted:
        return ""
    rest = m.string[m.end():]
    return "." if not rest.strip() or _SENTENCE_OPENER.match(rest) else ""


_HOUR = re.compile(r"(?<![\d:.$])(1[0-2]|0?[1-9])\s?(?:([AaPp])\.[Mm]\.|([AaPp])[Mm]\b)")
"""`9 AM`, `5pm`: an hour with no minutes. Without this `AM` reaches the acronym rule, which leaves it
as the word "am" (it is in SAID_AS_WORDS)."""


def _say_hour(m: re.Match) -> str:
    letter = m.group(2) or m.group(3)
    return f"{_cardinal(int(m.group(1)))} {letter.upper()}-M" + _stop_after(m, bool(m.group(2)))


_HOUR_WORDS = "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
_ONE_TO_NINE = "one|two|three|four|five|six|seven|eight|nine"
_MINUTE_WORDS = (rf"oh[\s-](?:{_ONE_TO_NINE})|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen"
                 rf"|eighteen|nineteen|(?:twenty|thirty|forty|fifty)(?:[\s-](?:{_ONE_TO_NINE}))?")
_SPELLED_HOUR = re.compile(
    rf"(?<![\w-])((?i:{_HOUR_WORDS})(?:[\s-](?:{_MINUTE_WORDS}|o'clock))?)"
    r"\s?(?:([AaPp])\.[Mm]\.|([AaPp])[Mm]\b)")
"""`five a.m.`, `four twenty p.m.`, `ten-forty am`, `nine PM`: an hour the agent already wrote as
words, with the suffix the engine would otherwise read as letters or as the word "am"."""


def _say_spelled_hour(m: re.Match) -> str:
    words, dotted, bare = m.group(1), m.group(2), m.group(3)
    letter = dotted or bare
    if bare == "a" and m.group(0).endswith("am") and re.match(r"\s+I\b", m.string[m.end():]):     # "which one am I"
        return m.group(0)
    return f"{words} {letter.upper()}-M" + _stop_after(m, bool(dotted))


_DATE = re.compile(r"(?<![\w/.])(1[0-2]|0?[1-9])/(3[01]|[12]\d|0?[1-9])(?:/(\d{4}|\d{2}))?(?![\w/])")
"""`10/24`, `3/15`, `10/9/2026`. A US month/day, read as a date ONLY when it cannot be a fraction:
a year is present, or the day is past 12, or the month is 10-12. So `3/4` and `1/2` stay as they
are (a fraction is the likelier reading, and a wrong date is worse than a slash)."""


def _say_date(m: re.Match) -> str:
    month, day, year = int(m.group(1)), int(m.group(2)), m.group(3)
    if not (year or day > 12 or month >= 10):
        return m.group(0)
    out = f"{_MONTHS[month - 1]} {_ordinal(day)}"
    return out + (f", {_year(int(year))}" if year else "")


_ISO_DATE = re.compile(r"(?<![\w-])(\d{4})-(1[0-2]|0[1-9])-(3[01]|[12]\d|0[1-9])(?![\w-])")
"""`2026-04-19`. The engine reads its dashes aloud, and its year as a number."""


def _say_iso_date(m: re.Match) -> str:
    return f"{_MONTHS[int(m.group(2)) - 1]} {_ordinal(int(m.group(3)))}, {_year(int(m.group(1)))}"


_YEAR_MONTH = re.compile(r"(?<![\w-])(\d{4})-(1[0-2]|0[1-9])(?!\w|[.\-–/]\d)")
"""`2026-11`: a year and a month, "November twenty twenty six". Without this the range rule reads it
"2026 to 11"."""


def _say_year_month(m: re.Match) -> str:
    return f"{_MONTHS[int(m.group(2)) - 1]} {_year(int(m.group(1)))}"


_UNIT_AFTER = (r"(?!\s?(?:ms|s|secs?|seconds?|mins?|minutes?|h|hrs?|hours?|days?|weeks?|KB|MB|GB|TB"
               r"|%|percent)\b)")
_SHORT_DATE = re.compile(
    r"(?<![\w.\-/])(?:((?:[Oo]n|[Ss]ince|[Uu]ntil|[Tt]ill|[Dd]ated) )|(?<![\w.\-/]))"
    r"(1[0-2]|0?[1-9])-(3[01]|[12]\d|0?[1-9])(?!\w|[.\-–/]\w)" + _UNIT_AFTER)
"""`04-19`, a month and day with no year, as dates get written in these notes.

A zero-padded month-day pair is a date. An unpadded one may be a range (`2-5`, `9-11`) or a name, so
it is not a date by default. The words around it decide: "on" before it, or one of note, URL, point,
update, row right after ("the 2-19 row"). "the" before a pair is not a cue: "the 2-5 range" and "the
9-11 shelves" are amounts. So an unpadded
pair is a date after on, since, until, till or dated, or before one of those nouns, and never when a
unit follows ("2-5 GB"). Anything else is left for the range rule, because a wrong date is worse than
"ten to twenty"."""

_DATED_THING_AFTER = re.compile(r"\s(?:note|row|update|point|URL)\b")
"""The nouns that follow an unpadded month-day, and never a range.
Singular only: a plural after the pair makes it a count ("add 3-5 rows", "forks with 2-5 points")."""

_COUNT_BEFORE = re.compile(r"\b(?:[Aa]n?)\s$")
""""a" or "an" right before the pair: "a 2-5 point star" is a count even with a singular noun."""


def _say_short_date(m: re.Match) -> str:
    cue, month, day = m.group(1), m.group(2), m.group(3)
    names_a_dated_thing = (bool(_DATED_THING_AFTER.match(m.string, m.end()))
                           and not _COUNT_BEFORE.search(m.string, 0, m.start()))
    if not (cue or names_a_dated_thing or month.startswith("0") or day.startswith("0")):
        return m.group(0)
    return f"{cue or ''}{_MONTHS[int(month) - 1]} {_ordinal(int(day))}"


_MONTH_ABBREVIATIONS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "Jun": 6, "Jul": 7, "Aug": 8, "Sep": 9, "Sept": 9,
    "Oct": 10, "Nov": 11, "Dec": 12,
}
_NAMED_DATE = re.compile(
    r"(?<![\w-])(" + "|".join(list(_MONTHS) + list(_MONTH_ABBREVIATIONS)) + r")\.?"
    r" (3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?(?:, (\d{4}))?(?![\w.:/-]?\d)(?![\w])")
"""`Dec 10`, `December 10`, `Sept 3, 2026`. The engine says "deck ten" for the first and a
cardinal day for the second; a person says the ordinal. A month with no day after it is left."""


def _say_named_date(m: re.Match) -> str:
    name = m.group(1)
    month = _MONTH_ABBREVIATIONS.get(name) or _MONTHS.index(name) + 1
    out = f"{_MONTHS[month - 1]} {_ordinal(int(m.group(2)))}"
    return out + (f", {_year(int(m.group(3)))}" if m.group(3) else "")


_PREFIXED_RANGE = re.compile(r"(?<![\w-])([A-Za-z]{1,3})(\d+)[-–]\1(\d+)(?![\w-])")
"""`R1-R5`, `Q1-Q4`: a run of named rows, read "R1 through R5". The two prefixes must be the same
letters, so `gpt4-o1` is never read as a range. "Through", not "to": after the digit, "to" is heard
as "two" (the round trip gave "R12 R5" for "R1 to R5"), while "through" is no number."""

_RANGE = re.compile(r"(?<![\w.\-–/])(\d+)[-–](\d+)(?!\d|[.\-–/]\d)")
"""`6-8`, `3–7`: two whole numbers joined by a hyphen or an en dash, read with "to". The guards keep
it off identifiers (`x86-64`, `spec-039`), dotted numbers, and three-part numbers (`555-123-4567`).
A letter may follow, so `6-8GB` and `1-2pm` are still ranges."""


_TILDE = re.compile(r"~(?=\$?\d)")
"""`~40`: "about forty". Only before a number, so a home path `~/.claude` is untouched."""


_FRACTION_WORDS = {
    2: ("half", "halves"), 3: ("third", "thirds"), 4: ("quarter", "quarters"),
    5: ("fifth", "fifths"), 6: ("sixth", "sixths"), 8: ("eighth", "eighths"), 10: ("tenth", "tenths"),
}
_FRACTION = re.compile(r"(?<![\w./])([1-9])/(10|[2-68])(?![\w/])")
"""`1/3`, `3/4`: a proper fraction with a small denominator, read "one third", "three quarters".
It runs after the date rule, which has already taken every slash that reads as a date. A numerator
at or past the denominator (`24/7`, `5/4`) is not a fraction anyone says aloud, so it is left."""


def _say_fraction(m: re.Match) -> str:
    top, bottom = int(m.group(1)), int(m.group(2))
    if top >= bottom:
        return m.group(0)
    one, many = _FRACTION_WORDS[bottom]
    return f"{_ONES[top]} {one if top == 1 else many}"


_UNITS = {
    "ms": ("millisecond", "milliseconds"), "s": ("second", "seconds"),
    "sec": ("second", "seconds"), "secs": ("second", "seconds"),
    "min": ("minute", "minutes"), "mins": ("minute", "minutes"),
    "h": ("hour", "hours"), "hr": ("hour", "hours"), "hrs": ("hour", "hours"),
    "KB": ("kilobyte", "kilobytes"), "MB": ("megabyte", "megabytes"),
    "GB": ("gigabyte", "gigabytes"), "TB": ("terabyte", "terabytes"),
}
_UNIT = re.compile(
    r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)"
    r"(?:\s?(ms|secs?|mins?|hrs?|h|KB|MB|GB|TB)|\s(s))\b(?!['’]\w)")
"""`250 ms`, `250ms`, `3,000 s`, `6GB`, `24 h`. The engine reads the letters ("em ess", "gee bee").
A bare `s` needs a space before it, because `90s` glued to the number is a decade."""


def _say_unit(m: re.Match) -> str:
    number, unit = m.group(1), m.group(2) or m.group(3)
    one, many = _UNITS[unit]
    return f"{number} {one if number == '1' else many}"


_VERSUS = re.compile(r"(?<![\w.])vs\.?(?=\s)")
"""`vs` and `vs.`, lowercase only: the engine says "vee ess". `VS Code` is a name and is left."""

_FOR_EXAMPLE = re.compile(r"(?<![\w.])([Ee])\.g\.(?!\w)")
"""`e.g.`: the engine says "ee gee"."""


def _say_for_example(m: re.Match) -> str:
    return ("F" if m.group(1) == "E" else "f") + "or example"


_MONEY = re.compile(
    r"(?<![\w$])\$(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?"
    r"(?:\s?([kKmMbB])\b|\s(thousand|million|billion)\b)?")
"""`$225`, `$3.50`, `$1,200`, `$3k`, `$2.5M`, `$4 million`."""

_SCALE = {"k": "thousand", "m": "million", "b": "billion"}


def _say_money(m: re.Match) -> str:
    whole, frac = m.group(1), m.group(2)
    scale = _SCALE.get((m.group(3) or "").lower()) or m.group(4)
    if scale:
        return f"{_decimal(whole, frac)} {scale} dollars"
    dollars = int(whole.replace(",", ""))
    cents = int((frac or "0").ljust(2, "0"))
    parts = []
    if dollars or not cents:
        parts.append(f"{_amount(whole)} dollar" + ("" if dollars == 1 else "s"))
    if cents:
        parts.append(f"{_cardinal(cents)} cent" + ("" if cents == 1 else "s"))
    return " and ".join(parts)


_ACRONYM = re.compile(r"(?<![\w-])([A-Z]{2,6})(s?)(?![\w-])")
"""A run of 2-6 capitals standing alone, with an optional plural `s`. The neighbours exclude `_`,
digits and `-`, so an identifier (`COMMAND_BRIDGE_TTS`), a mixed word (`iOS`) and this rule's own
output (`A-W-S`) are never re-read."""

SAID_AS_WORDS = frozenset({
    # Short English words that get written in capitals for emphasis.
    "OK", "NO", "SO", "DO", "GO", "TO", "UP", "IT", "IS", "IN", "ON", "OR", "AT", "AS", "BE", "BY",
    "HE", "WE", "ME", "MY", "OF", "IF", "AN", "AM", "THE", "AND", "BUT", "NOT", "YES", "ALL", "ANY",
    "CAN", "OUT", "NOW", "NEW", "OLD", "GET", "SET", "PUT", "RUN", "ADD", "USE", "WHY", "HOW", "WHO",
    "YOU", "OUR", "FOR", "ARE", "WAS", "HAS", "HAD", "DID", "TOO", "TWO", "ONE", "TEN", "SIX", "BIG",
    "BAD", "TOP", "END", "OFF", "GOT", "LET", "MAY", "WAY", "DAY", "SEE", "SAY", "ASK", "TRY", "YET",
    "FEW", "FAR", "OWN", "ITS", "HIS", "HER", "HIM", "SHE", "LOT", "KEY", "FIX", "LOG", "BUG", "JOB",
    "BOX", "WIN", "RED", "HEY", "WOW", "YEP",
    # Acronyms people SAY as words.
    "LAN", "WAN", "RAM", "GIF", "PIN", "SIM", "APP", "DEV", "OPS",
})
"""Capitals read as a word rather than spelled. Anything of four or more letters that contains a
vowel is also left as a word (DONE, JSON, NASA, YAML), so this list only has to hold the short ones."""


def _say_acronym(m: re.Match) -> str:
    run, plural = m.group(1), m.group(2)
    if run in SAID_AS_WORDS:
        return m.group(0)
    if len(run) > 3 and re.search(r"[AEIOU]", run):
        return m.group(0)
    # Hyphen-joined letters, measured as the one form the tokenizer always spells: `A-W-S` ->
    # eɪ dʌbəljuː ɛs, where `AWS` alone is the word "awz" and `A P I` turns the A into a schwa.
    # The plural takes an apostrophe: `P-Rs` reads the s as the LETTER "ess"; `P-R's` is "pee arz".
    return "-".join(run) + ("'s" if plural else "")


def spoken_forms(text: str) -> str:
    """Temperatures, times, dates, money, then acronyms, as the words a person would say.

    Order matters: each rule removes the symbol the next one could misread (`°`, `:`, `/`, `$`),
    and acronyms go last so the `P-M` and `A-M` this pass writes are already in their final form."""
    out = _TEMPERATURE.sub(_say_temperature, text)
    out = _ISO_DATE.sub(_say_iso_date, out)
    out = _YEAR_MONTH.sub(_say_year_month, out)
    out = _SHORT_DATE.sub(_say_short_date, out)
    out = _NAMED_DATE.sub(_say_named_date, out)
    out = _TIME.sub(_say_time, out)
    # Ranges before the bare hour, so `1-2pm` is still two numbers when the range rule reads it.
    out = _PREFIXED_RANGE.sub(r"\1\2 through \1\3", out)
    out = _RANGE.sub(r"\1 to \2", out)
    out = _HOUR.sub(_say_hour, out)
    out = _SPELLED_HOUR.sub(_say_spelled_hour, out)
    out = _DATE.sub(_say_date, out)
    out = _FRACTION.sub(_say_fraction, out)
    out = _TILDE.sub("about ", out)
    out = _MONEY.sub(_say_money, out)
    out = _UNIT.sub(_say_unit, out)
    out = _VERSUS.sub("versus", out)
    out = _FOR_EXAMPLE.sub(_say_for_example, out)
    return out


_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
          "noviembre", "diciembre")
_ES_TIME = re.compile(r"(?:\b([Ll]as?)\s+)?(?<![\d:.])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
"""A clock time, with the article already in front of it when there is one ("a las 10:20"), so it is not said twice."""
_ES_MONEY = re.compile(r"(?<![\w.])([$€])\s?(\d[\d,]*)(?:\.(\d{2}))?(?!\d|\.\d)")
"""An amount; a full stop after it ends the sentence, only a digit after a dot would make it another number."""
_ES_TILDE = re.compile(r"~\s?(?=[$€]?\d)")
_ES_VERSUS = re.compile(r"(?<![\w.])vs\.?(?=\s)")
_ES_FOR_EXAMPLE = re.compile(r"(?<![\w.])[Ee]\.g\.(?!\w)")


def _es_iso_date(m: re.Match) -> str:
    return f"{int(m.group(3))} de {_MESES[int(m.group(2)) - 1]} de {m.group(1)}"


def _es_time(m: re.Match) -> str:
    h, mins = int(m.group(2)), int(m.group(3))
    article = ("la" if h == 1 else "las")
    if m.group(1) and m.group(1)[0].isupper():
        article = article.capitalize()
    head = f"{article} una" if h == 1 else f"{article} {h}"
    return f"{head} en punto" if mins == 0 else f"{head} y {mins}"


def _es_money(m: re.Match) -> str:
    whole, cents = m.group(2).replace(",", ""), m.group(3)
    unit = "dólares" if m.group(1) == "$" else "euros"
    unit = unit[:-2] if whole == "1" and unit == "dólares" else ("euro" if whole == "1" else unit)
    return f"{whole} {unit}" + (f" con {int(cents)}" if cents and int(cents) else "")


def _es_number(m: re.Match) -> str:
    return " punto ".join(m.group(1).split("."))


def spanish_forms(text: str) -> str:
    """A clip in Spanish, as a person would say it, leaving the numbers to espeak's Spanish reading (it says `2026`
    as "dos mil veintiséis" on its own). None of the English rules run here: they would write English words ("the
    fourteenth", "P-M", "about") into a Spanish clip. Each rule is one espeak reads wrong or not at all as written."""
    out = _ISO_DATE.sub(_es_iso_date, text)
    out = _ES_TIME.sub(_es_time, out)
    out = _ES_TILDE.sub("unos ", out)
    out = _ES_MONEY.sub(_es_money, out)
    out = _DOTTED_NUMBER.sub(_es_number, out)
    out = _ES_VERSUS.sub("contra", out)
    out = _ES_FOR_EXAMPLE.sub("por ejemplo", out)
    return out


def normalize_for_speech(text: str, lang: str = "en") -> str:
    """The string the ENGINE should be handed, given the string the agent WROTE, in the clip's language.

    `lang` is the clip's language (config.speech_lang): English runs every rule below; Spanish runs spanish_forms
    instead, and any other language is handed over as written, since an English rule would only write English words
    into it.

    Pure, deterministic and engine-independent (FR1, FR5) — both installed engines were measured
    dropping the dot, so this is not a workaround for one of them. It is called from exactly two
    places: `tts.synthesize`, above the backend dispatch, and `command-bridge pronounce`, which is
    how you ask what the engine is about to be handed WITHOUT starting a server. They call the
    same function so the inspector cannot drift away from the thing it inspects (FR4a).

    Order matters and is narrow-to-broad: the numeric rule runs first so `0.2.6` is claimed as a
    version before the identifier rule could see `2.6` as anything, and the replacements it emits
    contain no dots, so no later rule can fire on this pass's own output.
    """
    if not text:
        return text
    if lang == "es":
        return spanish_forms(text)
    if lang != "en":
        return text
    # Spec 039's spoken forms first: they consume `$3.50` and `21.5°C` before the dotted-number rule
    # could read the decimal as a version.
    out = spoken_forms(text)
    out = _DOTTED_NUMBER.sub(_say_number, out)
    out = _DOTTED_WORD.sub(_say_dotted_word, out)
    out = _LEADING_DOT.sub(lambda m: DOT.lstrip() + m.group(1), out)
    # Acronyms LAST, over everything above, so no rule here can re-read their hyphens.
    out = _ACRONYM.sub(_say_acronym, out)
    return out


# ------------------------------------------------------------------------ phrase-level pacing

CLAUSE_PAUSE_RATIO = 0.35
"""How long a clause break is, as a FRACTION of the sentence pause the owner has tuned.

Measured 2026-08-19: a sentence boundary yields 990 ms of silence and a comma yields **0 ms** —
the reply only breathes where a full stop happens to fall. FR3 asks for a break that is
measurably present AND measurably shorter, which is the pair of arms that separates "pacing"
from simply "slower".

A ratio rather than a number of seconds, deliberately, and this is the reason `rate --pause`
keeps working the way its own note promises ("raise --pause when reading a list aloud"): one
knob still moves the whole prosody, and a clause break can never overtake the sentence break it
is supposed to sit inside. 0.35 puts it at ~300 ms against his 0.85 s sentence pause, which is
where an unhurried speaker's comma actually lands and is far above the 60 ms floor the silence
measurement can resolve.

**Not a setting.** It introduces no `COMMAND_BRIDGE_*` variable to register, because spec 008
closes a gap rather than widening the surface — and the thing worth tuning by ear, the sentence
pause, is already tunable.
"""

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
"""Where a full stop ends a thought. Unchanged from what the kokoro backend already did, so
comma-free text segments EXACTLY as it did before — which is what makes AC10 (a clip with no
comma and no sentence break gains no new silence) true by construction rather than by luck."""

_CLAUSE_SPLIT = re.compile(r"(?<=[,;:])\s+")
"""Where a thought turns a corner without ending. The punctuation is KEPT on the piece before the
break, because the engine's own intonation depends on it: a fragment ending in a comma is read
with continuation, a fragment ending in nothing is read as a finished sentence, and stripping it
would buy a gap at the price of a falling tone in the middle of every clause."""


def segments(text: str) -> list[tuple[str, float]]:
    """Speakable pieces, each with the pause that FOLLOWS it as a multiple of the sentence pause.

    ``[("Alpha,", 0.35), ("beta.", 1.0), ("Gamma.", 0.0)]`` — the last piece always scores 0.0,
    so a reply can never end on dead air, which reads from the phone as the tunnel having hung.

    Splitting here rather than inside a backend is what makes the pacing engine-independent: both
    resident backends already joined their own pieces with silence, and they now join the same
    pieces the same way. Returns ``[]`` for text with nothing speakable in it, so the caller keeps
    whatever it already does about empty input.
    """
    sentences = [s for s in _SENTENCE_SPLIT.split(text) if s.strip()]
    if not sentences:
        return []
    out: list[tuple[str, float]] = []
    for i, sentence in enumerate(sentences):
        clauses = [c for c in _CLAUSE_SPLIT.split(sentence) if c.strip()]
        for j, clause in enumerate(clauses):
            if j < len(clauses) - 1:
                gap = CLAUSE_PAUSE_RATIO      # a corner inside the sentence
            elif i < len(sentences) - 1:
                gap = 1.0                     # the full stop
            else:
                gap = 0.0                     # the end of the reply
            out.append((clause.strip(), gap))
    return out
