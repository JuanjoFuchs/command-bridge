"""The public release copy, built from main by one repeatable step, and checked before anyone reads it.

    python scripts/release_copy.py build --main <rev> --was <rev> --copy <rev> --public <rev>
    python scripts/release_copy.py check --copy <rev or tree> --public <rev> --was <rev> [--main <rev>]

WHY A MERGE BUILDS IT. Edited by hand each time, a change made for one release is lost with the next. So the last copy's edits are carried: a three-way
merge of main as it was when the last copy was made (`--was`), main now (`--main`) and that copy (`--copy`). An edit whose
line main has since changed is a conflict, named, for someone to look at. Nothing is checked out and no ref moves: the
answer is a tree.

WHAT IT REFUSES, in the lines the copy adds to the public tree (a line already public is not news):
- `word`: one on the private list, its parts split over a line break included
- `number`: one found in the private documents, in digits or in words
- `time`: a date or a time of day beside the owner's name, or beside a quote that follows it
- `who`: an agent of the team, or a role in it, credited with something: who found or ruled it is never the reason
- `relative`: a person named by being the owner's relative
- `amount`: money, 100 or more, that the private documents hold too
- `undone`: a line main had (`--was`, main as it was when what is public was made) that the public side took out or
  reworded: where both sides changed a passage, main's old words can win and come back
- `moment`: an epoch to the millisecond, which no one makes up: recorded data
- `session`: a link to an agent's session, or the trailer that carries one
Every check reads the messages of the commits the copy adds too: a message ships with its commit.
- `machine`, `spoken`, `hash`: scripts/private_scan.py's checks against the real values this machine holds
With `--main`, `code_changed` and `tests_changed` list the Python files whose code, comments and docstrings apart, is not
main's: a list to read, since a test reworded on one side only goes red or, worse, stays green for nothing. Files that are
no Python are counted in `not_compared`.

WHAT IT DOES NOT READ, and says so in `not_read` on every answer: binary files, the vendored folder's lines, the
messages when the copy is a tree with no commit yet, and a time with no name near it. Those are for someone to read. Any other line it did not read is exit 2: what
it read is counted, file by file, against git's own count, and a copy that adds nothing is no copy.

THE PRIVATE LIST never sits in this repository: `--private` or COMMAND_BRIDGE_RELEASE_DIR names its folder. Without it
this refuses to run. It never prints what matched: the check, the file and the line.

One JSON object on stdout. Exit: 0 clean, 1 refused or in conflict, 2 it could not run. Each check is first shown a line it
must refuse, every run: one that lets it pass is a check that proves nothing, and that is exit 2.
"""
from __future__ import annotations

import argparse
import ast
import glob
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_scan  # noqa: E402
import who_when_check  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
NAME = "JJ"
VENDOR = "command_bridge/web/vendor/"
# (the files whose made-up cases a check must refuse, named here in the open: they are not read by those checks)
OWN_CASES = {"scripts/who_when_check.py": ("time", "who"), "tests/test_who_when_check.py": ("time", "who"),
             "scripts/release_copy.py": ("relative", "session", "who"),
             "tests/test_release_copy.py": ("relative", "session", "who"),
             "tests/test_public_scan.py": ("session", "time", "who")}
NEVER_READ = [f"a time with no {NAME} near it", "what a picture shows"]
LEAD = re.compile(r"^\s*(?:#+|//+|\*(?!\*)|<!--|>|;)+\s?")

Added = dict[str, list[tuple[int, str]]]
"""What the copy adds: for each file, its new lines, (line number, text)."""


class CannotRun(Exception):
    pass


def git(*args: str, ok: tuple[int, ...] = (0,)) -> str:
    r = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=REPO, capture_output=True)
    if r.returncode not in ok:
        raise CannotRun(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "replace").replace("\r\n", "\n")


# ---- what is new ----------------------------------------------------------------------------------------------------

def added(diff: str) -> Added:
    """PURE. A `git diff -U0` -> the lines it adds. A hunk's own counts say which lines are its text: an added line that
    begins with `++ ` looks like the next file's header."""
    out: Added = {}
    name, n, take, skip = None, 0, 0, 0
    for line in diff.split("\n"):
        if skip and line.startswith("-"):
            skip -= 1
        elif take and line.startswith("+"):
            if name:
                out.setdefault(name, []).append((n, line[1:]))
            n, take = n + 1, take - 1
        elif line.startswith("+++ "):
            name = line[6:].rstrip("\t") if line.startswith("+++ b/") else None      # (git ends a name with a space in a tab)
        elif m := re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line):
            skip, n, take = int(m[1] or 1), int(m[2]), int(m[3] or 1)
    return out


def counted(numstat: str) -> dict[str, int | None]:
    """PURE. `git diff --numstat -z` -> how many lines each file adds, None for a binary."""
    rows = [row.split("\t", 2) for row in numstat.split("\0") if row]
    return {name: None if plus == "-" else int(plus) for plus, _minus, name in rows}


def unread(new: Added, counts: dict[str, int | None]) -> list[str]:
    """PURE. The files whose new lines are not all in `new`, by git's count."""
    return sorted(f for f in {*new, *counts} if len(new.get(f, [])) != (counts.get(f) or 0))


def passages(lines: list[tuple[int, str]]) -> list[tuple[str, list[tuple[int, int]]]]:
    """PURE. Runs of lines that follow on, each joined into one text with the comment marks off, so what is split over a
    line break reads whole; and where each line starts in it: (offset, line number)."""
    out: list[tuple[str, list[tuple[int, int]]]] = []
    last = None
    for n, text in lines:
        if last is None or n != last + 1:
            out.append(("", []))
        joined, marks = out[-1]
        marks.append((len(joined), n))
        out[-1] = (joined + LEAD.sub("", text).strip() + " ", marks)
        last = n
    return out


def line_at(marks: list[tuple[int, int]], offset: int) -> int:
    return max((o, n) for o, n in marks if o <= offset)[1]


# ---- the private list -----------------------------------------------------------------------------------------------

def pattern(word: str) -> re.Pattern[str]:
    """PURE. A word of the list as it may stand in a line: any case, its parts apart by a break, a dash or a space."""
    if word.startswith("re:"):
        return re.compile(word[3:])
    parts = [re.escape(p) for p in re.findall(r"\w+", word)]
    return re.compile(r"(?<![A-Za-z0-9])" + r"[\W_]{0,6}".join(parts) + r"(?![A-Za-z0-9])", re.I)


_ONE = {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
        "seven": "7", "eight": "8", "nine": "9"}
_TEEN = {w: str(10 + i) for i, w in enumerate(
    "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: str(20 + 10 * i) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_PIECE = re.compile(r"[A-Za-z]+|\d+|\s+|[^\w\s]|_")
_JOINS = set("-.,·/()#*\"'+") | {"dash", "dot", "and", "slash", "point", "hyphen"}


def numbers(text: str) -> list[tuple[str, int, bool]]:
    """PURE. Every run of seven digits or more, written in digits, in words or both, across spaces and dashes: (its
    digits, where it starts, whether a word said any of them)."""
    out: list[tuple[str, int, bool]] = []
    run, start, spelled, tens = "", 0, False, False
    for m in [*_PIECE.finditer(text), None]:
        x = m.group().lower() if m else ""
        digits = x if x.isdigit() else _ONE.get(x) or _TEEN.get(x) or _TENS.get(x)
        if digits is not None:
            if tens and x in _ONE and digits != "0":        # (twenty-one is 21)
                run = run[:-1] + digits
            else:
                start = start if run else m.start()         # type: ignore[union-attr]
                run += digits
            spelled = spelled or not x.isdigit()
            tens = x in _TENS
        elif m is not None and run and (x.isspace() or x in _JOINS):
            continue
        else:
            if len(run) >= 7:
                out.append((run, start, spelled))
            run, spelled, tens = "", False, False
    return out


_KNOWN = (r"(?<!\d)\d{2}-\d{7}(?!\d)", r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)",
          r"\(?(?<!\d)\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)", r"(?<!\d)\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}(?!\d)",
          r"\+\d{1,3}[ -]?\d{2,4}[ -]?\d{3}[ -]?\d{3,4}(?!\d)")
_LABELLED = re.compile(r"(?i)(?:account|routing|acct|member|policy|order|listing|ein|tax id|tracking|confirmation|case|card)"
                       r"\D{0,24}(\d[\d -]{5,18}\d)")
_COUNTING = ("01234567890123456789", "98765432109876543210")


def known_numbers(text: str) -> set[str]:
    """PURE. The numbers of a private document that must never ship: an ID, a phone, a card, one named as an account."""
    found = [m for p in _KNOWN for m in re.findall(p, text)] + _LABELLED.findall(text)
    digits = {re.sub(r"\D", "", m) for m in found}
    # (a number anyone would make up is no one's, 1234567 or 5555555; nor is a date, which any recorded moment holds)
    return {d for d in digits if 7 <= len(d) <= 16 and len(set(d)) > 3 and not any(d in c for c in _COUNTING)
            and not re.match(r"20\d\d(?:0[1-9]|1[0-2])", d)}


_AMOUNT = re.compile(r"(?i)(?:(?<![\w/])(?:US\$|S/\.?|[$€£])\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?(?![\d.,]*\d)"
                     r"|(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?\s?(?:dollars?|euros?|soles|dólares|USD|EUR|PEN)\b)")


def amounts(text: str) -> list[tuple[str, int]]:
    """PURE. Every amount of money of 100 or more, written in digits: (it, where it starts). A smaller one is anyone's."""
    out = []
    for m in _AMOUNT.finditer(text):
        whole, cents = (m[1] or m[3]).replace(",", ""), (m[2] or m[4] or "").rstrip("0").rstrip(".")
        if int(whole) >= 100:
            out.append((whole + cents, m.start()))
    return out


# ---- the checks -----------------------------------------------------------------------------------------------------

_STAMP = re.compile(r"(?<![\d:.\w/-])(?:20\d\d-\d\d-\d\d(?!T)(?:,? \d\d:\d\d(?::\d\d)?)?"
                    r"|(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-])(?: \d\d:\d\d(?::\d\d)?)?"
                    r"|(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:-\d\d:\d\d(?::\d\d)?)?)(?!\d|:\d)")
_MOMENT = re.compile(r"(?<![\d.])1[6-9]\d{8}\.\d{3}(?!\d)")
Check = Any


def word_check(words: list[str]) -> Check:
    rx = [pattern(w) for w in words]
    return lambda text: [m.start() for r in rx for m in r.finditer(text)]


def number_check(known: set[str]) -> Check:
    def find(text: str) -> list[int]:
        return [at for digits, at, spelled in numbers(text)
                if any(digits == k or (len(k) >= 9 and k in digits) or (spelled and len(digits) >= 9 and digits in k)
                       for k in known)]
    return find


def amount_check(held: Iterable[str]) -> Check:
    held = frozenset(held)
    return lambda text: [at for amount, at in amounts(text) if amount in held]


_RELATIVE = re.compile(rf"(?i)\b(?:his|my|{NAME}'s|the owner's)\s+(?:\w+\s+)?(?:wife|husband|spouse|sons?|daughters?|kids?|child|"
                       r"children|father|mother|dad|mom|mum|parents?|brothers?|sisters?|siblings?|nephews?|nieces?|cousins?|"
                       r"uncles?|aunts?|family|partner|girlfriend|boyfriend|fianc[ée]e?|in-laws?|grand(?:father|mother|parents?|sons?|daughters?|children))\b")


def relative_check(text: str) -> list[int]:
    return [m.start() for m in _RELATIVE.finditer(text)]


def undone(new: list[tuple[int, str]], was: str, public: str) -> list[int]:
    """PURE. The new lines of one file that main had and the public side took out. A line of a word or two is anyone's."""
    def lines(text: str) -> Counter[str]:
        return Counter(x.strip() for x in text.split("\n"))
    had, kept = lines(was), lines(public)
    return [n for n, text in new if len(text.split()) >= 4 and had[text.strip()] > kept[text.strip()]]


def time_check(text: str) -> list[int]:
    """Where a stamp stands within reach of the owner's name, or touches a quote in what follows it."""
    out = set()
    for m in re.finditer(rf"\b{NAME}\b", text):
        for s in _STAMP.finditer(text, max(0, m.start() - 45), m.end() + 1200):
            beside = text[max(0, s.start() - 6):s.start()] + text[s.end():s.end() + 30]
            if s.start() < m.end() + 45 or re.search(r"[\"“”]", beside):
                out.add(s.start())
    return sorted(out)


_DID = (r"(?:found|measured|noticed|caught|ruled|asked|suggested|reported|reviewed|verified|traced|saw|wrote|built|showed|"
        r"proved|flagged|checked|planted|proposed)")
_ROLES = r"(?:lead|worker|reviewer|verifier|checker|queue runner)"
_ROLE = (rf"\b[Tt]he (?:verifier|queue runner)\b(?! lane)|\b(?:[Tt]he|[Aa]) {_ROLES} {_DID}\b"
         rf"|\b(?:[Tt]he|[Aa]) {_ROLES}'s (?:suggestion|ruling|catch|idea|finding|review|probe|edges|question)\b")
_CREDIT = (r"(?:probes?|attacks?|conditions?|recount|loader|numbers?|measured|suggestion|idea|edges|prior art|[A-Z]{1,2}\d+|"
           r"branch(?! is\b)|\d+ (?:turns|cases|runs|probes|plants|edges|findings))")
_WHO = re.compile("|".join((
    rf"\({who_when_check.AGENT}(?=\)|:\s|,\s+(?:JJ|after|on|when)\b|,\s+[a-z]+ing\b)", rf";\s*{who_when_check.AGENT}(?=\))",
    rf"\({who_when_check.AGENT}(?:,| and| &|/)\s*{who_when_check.AGENT}\)",
    rf"{who_when_check.AGENT}'s\s+(?:[^\s'\"]+\s+){{0,3}}{_CREDIT}\b", _ROLE,
    rf"(?i:\b(?:by|per|thanks to|credit to))\s+{who_when_check.AGENT}(?!['\w-])", rf"{who_when_check.AGENT}\s+{_DID}\b",
    rf"{who_when_check.AGENT},\s+(?:ruling|measuring|reviewing|reading|checking|asking|reporting|suggesting)\b",
    rf"(?:^|[.;]\s+|#\s*|//\s*|\"\"\")(?<!\w){who_when_check.AGENT}:\s",     # (a line's leading mark is off by now)
    *(who_when_check.WHO_WHEN[k].pattern for k in ("an agent's act", "relayed by an agent", "an agent on a commit",
                                                   "an agent and a date or time")))))


def who_check(text: str) -> list[int]:
    """Where an agent or a role is named as the one who did it. A lane's name alone is data, and passes."""
    return [m.start() for m in _WHO.finditer(text)]


def moment_check(text: str) -> list[int]:
    return [m.start() for m in _MOMENT.finditer(text)]


def session_check(text: str) -> list[int]:
    return [m.start() for m in public_scan.SESSION.finditer(text)]


def checks(words: list[str], known: set[str], held: Iterable[str] = ()) -> dict[str, Check]:
    return {"word": word_check(words), "number": number_check(known), "time": time_check, "who": who_check,
            "relative": relative_check, "amount": amount_check(held), "moment": moment_check,
            "session": session_check}


def prove(tests: dict[str, Check], words: list[str], known: set[str], held: Iterable[str] = ()) -> None:
    """Every check against lines it must refuse, and one it must not."""
    plain = [w for w in words if not w.startswith("re:")]
    must = {"word": [f"a {w} b" for w in plain],
            "number": [f"it is {k[:3]}-{k[3:]} here" for k in known],
            "time": [f"{NAME}, 01:02:03: \"a\"", f"{NAME}: \"a\" · on the plan, 01:02: \"b\""],
            "who": [f"it is dropped ({who_when_check.TEAM[0]}).", f"{who_when_check.TEAM[0]}'s probe", "weighed by the verifier"],
            "relative": ["it was his aunt's kettle", f"{NAME}'s older uncle"],
            "amount": [f"it cost ${k} then" for k in held],
            "moment": [f"at {1_700_000_000}.123"],
            "session": ["see https://claude.ai/code/session_01", "Claude-Session: x"]}
    for name, lines in must.items():
        missed = sum(not tests[name](line) for line in lines)
        if missed:
            raise CannotRun(f"the {name} check lets {missed} of its {len(lines)} own cases pass")
        if tests[name]("a clean line, port 8765 and 15 of 19"):
            raise CannotRun(f"the {name} check refuses a clean line")


def refusals(new: Added, tests: dict[str, Check], allow: set[tuple[str, str]],
             names: Iterable[str] = ()) -> list[dict[str, Any]]:
    """PURE. Every place a check refuses: {check, file, line}, never the text. `names`: files with no line to read, whose
    names ship all the same."""
    out = set()
    for name, lines in new.items():
        if name.startswith(VENDOR):
            continue
        for joined, marks in passages(lines):
            for check, find in tests.items():
                if (check, name) in allow or check in OWN_CASES.get(name, ()):
                    continue
                out.update((check, name, line_at(marks, at)) for at in find(joined))
    for check in ("word", "number"):
        out.update((check, name, 0) for name in {*new, *names} if tests[check](name) and (check, name) not in allow)
    return [{"check": c, "file": f, "line": n} for c, f, n in sorted(out)]


def private(folder: Path) -> tuple[list[str], set[str], set[tuple[str, str]], set[str]]:
    """The private list: its words, the numbers of its documents, what it lets pass, and the amounts of money."""
    def rows(name: str) -> list[str]:
        path = folder / name
        if not path.is_file():
            return []
        return [x.strip() for x in path.read_text(encoding="utf-8").split("\n") if x.strip() and not x.startswith("#")]
    words, globs = rows("words.txt"), rows("documents.txt")
    if not words or not globs:
        raise CannotRun(f"your private list is not in {folder}, or it is not whole")
    words += rows("release-words.txt")
    known: set[str] = set()
    held: set[str] = set()
    for g in [*globs, *(more := rows("money.txt"))]:
        for path in glob.glob(os.path.expanduser(g), recursive=True):
            text = Path(path).read_text(encoding="utf-8", errors="replace")
            held |= {a for a, _ in amounts(text)}
            known |= known_numbers(text) if g in globs else set()
    if more and not held:
        raise CannotRun("money.txt names no document with an amount in it, so the amount check would check nothing")
    if not known:
        raise CannotRun("your private list names no document with a number in it, so the number check would check nothing")
    allow = {(c, f) for c, _, f in (x.partition(" ") for x in rows("allow.txt"))}
    return words, known, allow, held


def messages(public: str, copy: str) -> Added:
    """What the copy's own commits say, each as a file of its own: `commit <hash>`. A tree has none."""
    return {f"commit {sha[:12]}": list(enumerate(git("log", "-1", "--format=%B", sha).rstrip("\n").split("\n"), 1))
            for sha in git("rev-list", f"{public}..{copy}").split()}


def real_values(new: Added, copy: str) -> list[dict[str, Any]]:
    """private_scan.py's checks on the same lines, all but `word`, which is made here."""
    import private_scan
    return [{"check": c, "file": f, "line": n} for f, n, c in private_scan.scan(new, copy, private_scan.real(), skip=("word",))]


# ---- against main ---------------------------------------------------------------------------------------------------

def code_of(text: str) -> str:
    """PURE. A Python file's code, its comments and docstrings left out, as one comparable string."""
    tree = ast.parse(text)
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        for s in body if isinstance(body, list) else []:
            if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
                s.value.value = ""
    return ast.dump(tree)


def against_main(main: str, copy: str) -> dict[str, Any]:
    out: dict[str, Any] = {"code_changed": [], "tests_changed": [], "not_compared": 0}
    rows = git("diff", "--name-status", "-z", "--no-renames", main, copy).split("\0")
    for status, name in zip(rows[::2], rows[1::2], strict=False):     # (one empty field after the last)
        if status != "M":
            continue
        if not name.endswith(".py"):
            out["not_compared"] += 1
        elif code_of(git("show", f"{main}:{name}")) != code_of(git("show", f"{copy}:{name}")):
            out["tests_changed" if name.startswith("tests/") else "code_changed"].append(name)
    return out


# ---- the commands ---------------------------------------------------------------------------------------------------

def build(main: str, was: str, copy: str) -> tuple[str, list[str]]:
    """The last copy's edits on main as it is now: the tree, and the files in conflict."""
    lines = git("merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={was}", main, copy,
                ok=(0, 1)).strip().split("\n")
    return lines[0], sorted(set(lines[1:]) - {""})


def check(copy: str, public: str, was: str, main: str | None, folder: Path) -> dict[str, Any]:
    words, known, allow, held = private(folder)
    tests = checks(words, known, held)
    prove(tests, words, known, held)
    git("rev-parse", "--verify", f"{was}^{{commit}}")       # (a name git doesn't know would find no line, and pass)
    # (what a machine's git settings could change is said here; a file the copy takes away adds nothing)
    diff = ("diff", "--no-renames", "--diff-filter=d", "--no-ext-diff", "--no-textconv")
    new = added(git(*diff, "-U0", "--no-color", "--inter-hunk-context=0", "--src-prefix=a/", "--dst-prefix=b/", public, copy))
    # (with no context, like the lines above, or git may pair a long file's blank lines another way and count more; a
    # setting, since -U0 here would print the lines too)
    counts = counted(git("-c", "diff.context=0", *diff, "--numstat", "-z", public, copy))
    if not new:
        raise CannotRun("the copy adds no line to what is public, so nothing was checked")
    if missed := unread(new, counts):
        raise CannotRun(f"{len(missed)} of {len(counts)} files were not read whole, so nothing is known of them: "
                        + ", ".join(missed[:5]))
    def text_at(rev: str, name: str) -> str:
        return git("show", f"{rev}:{name}", ok=(0, 128))        # (a file that side has not is empty)
    back = [{"check": "undone", "file": f, "line": n} for f, lines in new.items()
            if not f.startswith(VENDOR) and ("undone", f) not in allow
            for n in undone(lines, text_at(was, f), text_at(public, f))]
    said = messages(public, copy)
    every = {**new, **said}
    out: dict[str, Any] = {"tree": git("rev-parse", f"{copy}^{{tree}}").strip(), "files": len(new),
                           "files_changed": len(counts),
                           "new_lines": sum(map(len, new.values())), "refused": refusals(every, tests, allow, counts) + back
                           + real_values(every, copy),
                           "messages": len(said),
                           "amounts_known": len(held),
                           "not_read": {"binaries": sorted(f for f, n in counts.items() if n is None),
                                        "vendored": sum(f.startswith(VENDOR) for f in new),
                                        "never": NEVER_READ + ([] if said else ["a commit message: the copy names no commit of its own"])}}
    return {**out, **(against_main(main, copy) if main else {})}


def run(argv: list[str]) -> tuple[dict[str, Any], int]:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("build", "check"):
        p = sub.add_parser(name)
        p.add_argument("--copy", required=True, help="build: the last copy made; check: the copy to check")
        p.add_argument("--public", required=True, help="what is public now")
        p.add_argument("--main", required=name == "build", help="main, to build from or to compare with")
        p.add_argument("--private", default=os.environ.get("COMMAND_BRIDGE_RELEASE_DIR")
                       or os.path.expanduser("~/.command-bridge-release"))
        p.add_argument("--was", required=True, help="main as it was when the last copy (check: what is public) was made")
    a = ap.parse_args(argv)
    try:
        copy = a.copy
        if any(re.match(r"(?i:head)(?![\w-])|@(?:\{|$)", x) for x in (a.copy, a.public, a.main, a.was) if x):
            raise CannotRun("HEAD here is this script's own checkout, not the copy's: name the commit or its branch")
        if a.cmd == "build":
            copy, conflicts = build(a.main, a.was, a.copy)
            if conflicts:
                return {"tree": None, "conflicts": conflicts,
                        "remedy": "main changed lines the last copy had reworded: settle them by hand, then `check`"}, 1
        out = check(copy, a.public, a.was, a.main, Path(a.private))
        return out, 1 if out["refused"] else 0
    except CannotRun as exc:
        return {"error": str(exc)}, 2


if __name__ == "__main__":
    answer, code = run(sys.argv[1:])
    print(json.dumps(answer, indent=1))
    sys.exit(code)
