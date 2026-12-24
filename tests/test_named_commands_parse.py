"""Every `command-bridge ...` command the package names to an agent must parse against its own CLI.

WHY THIS FILE EXISTS. A watch that ended on its speech ceiling said, in `next_why`, to run `command-bridge cue heard`;
the CLI answered `unrecognized arguments: heard`. There is no such verb: the heard cue plays by itself when a watch
hands over his turns. An agent that follows a hint that cannot run learns to stop reading hints, so a stale one is a
bug, and the suite is where it must fail.

What it checks: every backticked `command-bridge <words>` in the package's source (a `next`, a `next_why`, a remedy,
describe's prose), its verb and every flag. A placeholder (`<lane>`, `{cursor}`, `N`) stands for any value, so a
value's type or a missing required argument is not judged here: only a verb or a flag that does not exist.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import pathlib
import re
import shlex

from command_bridge import cli

ROOT = pathlib.Path(__file__).resolve().parents[1]
NAMED = re.compile(r"`command-bridge ([^`\n]+)`")
PLACEHOLDER = re.compile(r"<[^>]*>|\{[^}]*\}")


def _variants(text: str) -> list[list[str]]:
    """The argv a named command stands for: placeholders made a value, `[optional]` kept, `a|b` each tried."""
    text = PLACEHOLDER.sub("x", text).replace("…", " ").replace("...", " ")
    text = text.replace("[", " ").replace("]", " ")
    try:
        words = shlex.split(text)
    except ValueError:                                   # an apostrophe in prose: words are enough here
        words = text.split()
    words = [w.rstrip(".,;:") for w in words if w.rstrip(".,;:")]
    alts = next((i for i, w in enumerate(words) if "|" in w), None)
    if alts is None:
        return [words]
    return [words[:alts] + [a] + words[alts + 1:] for a in words[alts].split("|") if a]


def _refusal(argv: list[str]) -> str | None:
    """Why the CLI refuses this argv as a command (no such verb, no such flag), or None. A bad value or a missing
    argument is the placeholder's, not the hint's."""
    parser = cli.build_parser()
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            _, extra = parser.parse_known_args(cli.global_flags_first(argv))   # as main reads it
    except SystemExit:
        said = err.getvalue()
        if "invalid choice" in said or "unrecognized arguments" in said:
            return said.strip().splitlines()[-1]
        return None
    flags = [e for e in extra if e.startswith("-")]
    return f"no such flag: {' '.join(flags)}" if flags else (f"left over: {' '.join(extra)}" if extra else None)


def named() -> list[tuple[str, str]]:
    out = []
    for path in sorted((ROOT / "command_bridge").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for m in NAMED.finditer(text):
            out.append((f"{path.relative_to(ROOT).as_posix()}:{text.count(chr(10), 0, m.start()) + 1}", m.group(1)))
    return out


def test_the_package_names_commands_and_the_check_reads_them():
    found = named()
    assert len(found) > 50, f"only {len(found)} found: the pattern no longer matches how commands are written"


def test_every_command_the_package_names_parses_against_its_own_cli():
    bad = []
    for where, text in named():
        for argv in _variants(text):
            why = _refusal(argv)
            if why:
                bad.append(f"{where}: `command-bridge {text}` -> {why}")
    assert not bad, "commands named to an agent that the CLI refuses:\n  " + "\n  ".join(bad)


def test_the_check_refuses_a_verb_or_a_flag_that_does_not_exist():
    assert _refusal(["cue", "heard"]) is not None
    assert _refusal(["watch", "--no-such-flag"]) is not None
    assert _refusal(["watch", "--lane", "x"]) is None
    assert _refusal(["doctor", "--human"]) is None, "a global flag after the verb, as main reads it"
    assert isinstance(cli.build_parser(), argparse.ArgumentParser)
