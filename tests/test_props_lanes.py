"""Property tests for lane routing (`lanes.py`, spec 012).

A mis-route is the one error here that cannot be taken back: it puts his instruction into an
agent's context, where it may be acted on. Spec 012's safety ordering says only EXACT evidence may
move the conversation, and everything weaker stays or refuses. These state that rule over every
utterance Hypothesis can build, rather than over the table rows in `test_lanes.py`:

1. **Only an exact name switches.** `switch` happens only on a leading greeting followed by a
   registered name, verbatim, that is not already live; and then it goes to exactly that name.
2. **Weak evidence never moves anything.** No leading greeting -> `stay` on the live lane. A
   `stay` is always the live lane. A `refuse` reaches nobody and names only lanes that exist.
3. **Only the first two words decide.** Whatever he says after the summons does not change where
   it goes (that is what makes "hey codex <any instruction>" safe to say).
4. **The registry's invariants survive any sequence of operations**: the default lane is always
   registered, names are unique, there is always exactly one live lane and it is addressable, and
   a refused operation changes nothing.

Expected values come from the spec's rule, written out independently below, never from calling
`resolve` a second time.
"""
from __future__ import annotations

import re
import string
from difflib import SequenceMatcher

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from command_bridge import config
from command_bridge.lanes import BROADCAST, LaneError, LaneRegistry, is_bare_summons, resolve
from command_bridge.wake import normalize

PROPS = settings(max_examples=300, deadline=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture])

lane_name = st.from_regex(r"\A[a-z][a-z0-9]{1,8}\Z").filter(lambda n: n != BROADCAST)
lane_sets = st.lists(lane_name, min_size=1, max_size=5, unique=True)

# Words that sit near real lane names (mangled forms, greetings, filler) plus arbitrary ASCII, so
# the fuzzy branch is actually reached rather than every token scoring zero.
near = st.sampled_from(["claude", "clod", "cloud", "codex", "codecs", "grok", "go", "got",
                        "god", "atlas", "at", "every", "everyone", "evry", "can", "i", "let"])
word = st.one_of(near, lane_name, st.text(string.ascii_letters + string.digits, min_size=1, max_size=8))
greeting = st.sampled_from(list(config.GREETINGS))
punct = st.sampled_from(["", ",", "!", ".", "?", " -"])


@st.composite
def mangled(draw, names):
    """A lane name with one letter dropped, swapped or added — what the recogniser does to a name,
    and the input that reaches the fuzzy branches (`stay` on a near-miss, `refuse` on a tie)."""
    name = draw(st.sampled_from(names + [BROADCAST]))
    i = draw(st.integers(0, len(name) - 1))
    c = draw(st.sampled_from(string.ascii_lowercase))
    op = draw(st.sampled_from(["drop", "swap", "add"]))
    if op == "drop":
        return name[:i] + name[i + 1:] or c
    if op == "swap":
        return name[:i] + c + name[i + 1:]
    return name[:i] + c + name[i:]


@st.composite
def utterance(draw, names):
    """Something he might say: sometimes a summons (greeting + word), sometimes not, with
    punctuation and case noise the recogniser produces."""
    words = draw(st.lists(word, max_size=6))
    if draw(st.booleans()):
        target = draw(st.one_of(st.sampled_from(names + [BROADCAST]), word, mangled(names)))
        words = [draw(greeting), target] + words
    noisy = [w.upper() if draw(st.booleans()) and w.isascii() else w for w in words]
    return " ".join(w + draw(punct) for w in noisy)


@st.composite
def room(draw):
    names = draw(lane_sets)
    current = draw(st.sampled_from(names + [BROADCAST]))
    text = draw(utterance(names))
    return names, current, text


@PROPS
@given(room())
def test_only_an_exact_name_after_a_leading_greeting_switches(r):
    names, current, text = r
    res = resolve(text, names, current)
    words = normalize(text).split()
    summons = len(words) >= 2 and words[0] in config.GREETINGS
    exact = summons and words[1] in set(names) | {BROADCAST}
    if exact and words[1] != current:
        assert (res.action, res.lane) == ("switch", words[1])
    else:
        assert res.action != "switch", f"{text!r} switched to {res.lane} without naming it"


@PROPS
@given(room())
def test_weak_evidence_never_moves_and_a_refusal_reaches_nobody(r):
    names, current, text = r
    res = resolve(text, names, current)
    words = normalize(text).split()
    if len(words) < 2 or words[0] not in config.GREETINGS:
        assert (res.action, res.lane) == ("stay", current)
    if res.action == "stay":
        assert res.lane == current
    if res.action == "refuse":
        assert res.lane is None
        assert res.candidates, "a refusal must name what it was torn between"
        assert set(res.candidates) <= set(names) | {BROADCAST}
        assert res.reason == "ambiguous:" + "|".join(res.candidates)
        assert len(words) == 2, "only a bare greeting + name may withhold a turn (2026-10-28)"
    else:
        assert res.reason is None
    assert set(res.near) <= set(names) | {BROADCAST}


@PROPS
@given(room(), st.lists(word, min_size=1, max_size=5))
def test_what_follows_the_summons_never_changes_where_it_goes(r, tail):
    """The words after the summons never change WHERE a turn goes, with one exception, made on
    2026-10-28: a bare near miss is refused, and the same near miss with a sentence after it stays on
    the live lane (carrying `near`), because refusing a sentence threw it away. A tail can never
    cause a switch, and never turns a switch or a stay into anything else."""
    names, current, text = r
    words = normalize(text).split()
    assume(len(words) >= 2)
    head = " ".join(words[:2])
    bare, long = resolve(head, names, current), resolve(head + " " + " ".join(tail), names, current)
    if bare.action == "refuse":
        assert (long.action, long.lane, long.near) == ("stay", current, bare.candidates)
    else:
        assert long == bare


@PROPS
@given(lane_sets, st.data())
def test_every_registered_name_is_sayable(names, data):
    """A name `add` accepts must be reachable by voice: greeting + that name switches to it from
    any other lane. A name that registers but can never be said is a lane nobody can reach."""
    reg = LaneRegistry(names[0])
    for n in names[1:]:
        reg.add(n)
    target = data.draw(st.sampled_from(names))
    current = data.draw(st.sampled_from([n for n in names + [BROADCAST] if n != target]))
    said = data.draw(greeting) + data.draw(punct) + " " + target.capitalize() + data.draw(punct)
    assert resolve(said, reg.names, current) == resolve(f"hey {target}", reg.names, current)
    assert resolve(said, reg.names, current).lane == target
    assert is_bare_summons(said, reg.names)


@PROPS
@given(room())
def test_a_bare_summons_is_exactly_greeting_plus_a_known_name(r):
    names, current, text = r
    words = normalize(text).split()
    want = (len(words) == 2 and words[0] in config.GREETINGS
            and words[1] in set(names) | {BROADCAST})
    assert is_bare_summons(text, names) is want
    if want:
        assert resolve(text, names, current).lane == words[1]


def test_a_token_exactly_at_the_threshold_is_close_enough_to_refuse():
    """Random search does not land on an exact float boundary, so the edge is pinned by hand.
    `_RATIO` is 0.55 and it is inclusive (`top < _RATIO` stays, a candidate needs `>= _RATIO`):
    20 + 20 characters sharing an 11-character prefix scores 2*11/40 = 0.55 exactly."""
    lane, token = "abcdefghijklmnopqrst", "abcdefghijkzzzzzzzzz"
    assert SequenceMatcher(None, token, lane).ratio() == 0.55
    res = resolve(f"hey {token}", [lane, "claude"], "claude")   # bare: a sentence stays (2026-10-28)
    assert (res.action, res.lane, res.candidates) == ("refuse", None, (lane,))


class Registry(RuleBasedStateMachine):
    """The registry under any sequence of add / remove / reorder / switch / spoken summons, checked
    against a plain list model. A refused operation (LaneError) must leave the state untouched."""

    def __init__(self):
        super().__init__()
        self.reg = LaneRegistry("claude")
        self.model = ["claude"]
        self.live = "claude"

    def _snapshot(self):
        return (self.reg.names, self.reg.current)

    def _refused(self, fn, *args):
        """Run one operation; on a refusal, check it changed nothing and that the error is one an
        agent can act on (AGENTS.md convention 8): a message, a stable `code`, and a `remedy`
        that is a real `command-bridge lane` command. Returns the code, or None if it succeeded."""
        before = self._snapshot()
        try:
            fn(*args)
        except LaneError as exc:
            assert self._snapshot() == before, "a refused operation changed the registry"
            assert isinstance(exc.args[0], str) and exc.args[0], "a refusal must say why"
            assert isinstance(exc.remedy, str) and exc.remedy.startswith("command-bridge lane "), \
                f"remedy {exc.remedy!r} is not a command"
            return exc.code
        return None

    @rule(name=st.one_of(lane_name, st.sampled_from(["claude", BROADCAST, "Code-X", "a", ""]),
                         st.sampled_from([None, 7])))
    def add(self, name):
        # The rule as spec 012 states it: one lowercase word, 2-32 letters/digits, starting with a
        # letter; not the broadcast; not already registered. Every refusal of `add` carries the
        # code `lane_exists` today, a malformed name included (see the pilot notes).
        should_refuse = (not isinstance(name, str) or name in self.model or name == BROADCAST
                         or re.fullmatch(r"[a-z][a-z0-9]{1,31}", name) is None)
        code = self._refused(self.reg.add, name)
        assert code == ("lane_exists" if should_refuse else None)
        if not should_refuse:
            self.model.append(name)

    @rule(data=st.data())
    def remove(self, data):
        name = data.draw(st.sampled_from(self.model + ["nobody"]))
        code = self._refused(self.reg.remove, name)
        want = {"claude": "lane_exists", "nobody": "unknown_lane"}.get(name)
        assert code == want
        if code is None:
            self.model.remove(name)
            if self.live == name:
                self.live = "claude"

    @rule(data=st.data())
    def reorder(self, data):
        picked = data.draw(st.lists(st.sampled_from(self.model + ["nobody"]), max_size=4))
        code = self._refused(self.reg.reorder, picked)
        # Checked in order: the first name that is unknown, or the first one seen twice, decides.
        want, seen = None, set()
        for n in picked:
            if n not in self.model:
                want = "unknown_lane"
                break
            if n in seen:
                want = "bad_order"
                break
            seen.add(n)
        assert code == want
        if code is None:
            self.model = picked + [n for n in self.model if n not in picked]

    @rule(data=st.data())
    def switch(self, data):
        name = data.draw(st.sampled_from(self.model + [BROADCAST, "nobody"]))
        before = self._snapshot()
        try:
            self.reg.switch(name)
        except LaneError as exc:
            assert name == "nobody" and exc.code == "unknown_lane"
            assert "nobody" in str(exc), "the refusal names the lane it could not find"
            assert self._snapshot() == before
            # The remedy must offer every lane he could switch to instead.
            offered = exc.remedy.split("one of: ", 1)[1].split(", ")
            assert offered == list(self.model) + [BROADCAST]
            return
        self.live = name

    @precondition(lambda self: len(self.model) > 0)
    @rule(data=st.data())
    def speak(self, data):
        text = data.draw(utterance(list(self.model)))
        res = self.reg.resolve(text)
        moved = self.reg.apply(res)
        if res.action == "switch":
            assert moved and res.lane != self.live
            self.live = res.lane
        else:
            assert not moved

    @invariant()
    def matches_the_model(self):
        assert list(self.reg.names) == self.model
        assert self.reg.current == self.live

    @invariant()
    def default_is_always_registered_and_names_are_unique(self):
        assert "claude" in self.reg.names
        assert len(set(self.reg.names)) == len(self.reg.names)
        assert BROADCAST not in self.reg.names

    @invariant()
    def exactly_one_live_lane_and_it_is_addressable(self):
        assert self.reg.knows(self.reg.current)


TestRegistry = Registry.TestCase
TestRegistry.settings = settings(max_examples=150, stateful_step_count=30, deadline=None)
