"""Muting and unmuting by voice (spec 064): the two phrases, matched as a whole utterance.

JJ, 2026-10-28 16:53: "I would like to be able to mute you and unmute you by talking. I would like to
say 'hey Magnus, mute' or 'hey Magnus, unmute'." 16:55: "the only thing you have to listen for while
muted is hey Magnus unmute."

The match is the WHOLE utterance, after punctuation and case are dropped: "hey magnus unmute". A sentence
that merely contains it ("so I said hey magnus unmute and it didn't") is not a command. That is
especially true while muted, where an over-eager matcher would turn a side conversation into an
unmute. The name is a lane (or the wake name), with a near-miss allowed for dictation ("magnes"), and
the verb takes the ways dictation writes it ("un mute", "un-mute", "on mute").

Pure: no server state, so tests/test_voice_mute.py holds it.
"""
from __future__ import annotations

import difflib
import re

# "a" is how the recogniser wrote "hey" in turn 16986, "A Magnus unmute." It is also an ordinary word, so
# it takes only an exact name: with a near-miss, "a vegan listen" hit vega (mizar, 2026-11-09).
_GREETING = r"(?:hey|hi|okay|ok|a)"
_EXACT_NAME_ONLY = "a"
# "listen" is his second unmute phrase (JJ, 16:55: "hey Magnus, listen")
# ...and the ways the recogniser writes "unmute" in a quick phrase (JJ, 2026-11-18 12:37:24-52: "I said Hey Magnus unmute
# four times ... it reached you as end mute"; turn 23689 "Hey Magnus and Mute."): and, end, an. Only in the whole phrase,
# so "mute" alone stays mute, and "hey magnus and" is nothing
_UNMUTE = r"(?:un\s*-?\s*mute|(?:on|and|end|an)\s+mute|unmute|listen)"
_MUTE = r"mute"


def _norm(text: str) -> str:
    t = re.sub(r"[^\w\s-]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", t).strip()


def _name(word: str, names: list[str], greeting: str) -> str | None:
    word = word.lower()
    low = {n.lower(): n for n in names if n}
    if word in low:
        return low[word]
    if greeting == _EXACT_NAME_ONLY:
        return None
    near = difflib.get_close_matches(word, list(low), n=1, cutoff=0.8)
    return low[near[0]] if near else None


def _match(text: str, verb: str, names: list[str]) -> str | None:
    m = re.fullmatch(rf"({_GREETING}) (\w+) {verb}", _norm(text))
    return _name(m.group(2), names, m.group(1)) if m else None


def unmute_target(text: str, names: list[str]) -> str | None:
    """'hey <name> unmute' or 'hey <name> listen' as the whole utterance -> the name it was said to, else
    None. <name> is any lane (or the wake name): mute is session-wide, so 'hey vela, unmute' unmutes him
    too, and the name only records who he said it to."""
    return _match(text, _UNMUTE, names)


def unmute_miss(text: str, names: list[str]) -> dict:
    """Why a muted utterance wasn't the unmute phrase, without any of its words: how many there were, and
    whether each part of the phrase was there. His words stay out of the log (JJ, 2026-10-28)."""
    norm = _norm(text)
    words = norm.split()
    return {"words": len(words),
            "greeting": bool(words) and re.fullmatch(_GREETING, words[0]) is not None,
            "name": any(_name(w, names, words[0]) for w in words),
            "verb": re.search(rf"\b{_UNMUTE}\b", norm) is not None}


def mute_target(text: str, names: list[str]) -> str | None:
    """'hey <name> mute' as the whole utterance -> the name, else None. 'unmute' is not 'mute'."""
    if unmute_target(text, names):
        return None
    return _match(text, _MUTE, names)
