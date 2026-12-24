"""A comment states the rule and its reason, never who ruled, found or relayed it, or when; the owner's words may be quoted,
never with a date or a time (the owner's ruling: "You can quote me, but you cannot specify dates and times."). This
check refuses a NEW line that breaks it. It reads only the lines a commit adds, never the lines already there, and
rewrites nothing.

    python scripts/who_when_check.py --staged             the pre-commit hook: the lines the staged changes add
    python scripts/who_when_check.py --message <file>     the commit-msg hook: the message's own lines
    python scripts/who_when_check.py --file <path>...     every line of the files named (a look, not a hook)

What it reads, and for what: comments, docstrings, `describe`'s text (cli.py's strings), the documents, the pages' own
comments (a page, a style or a script held in a Python string included) and the data files' prose (.toml and .txt by
`#`, a .json file by its string values), for the whole rule: the owner with a date or time, an agent who acted, an agent
with a date or time, an agent's act, a relay, a date, a date with a time. Every other string literal (code, a test's
data), for the people in it only: the owner or an agent with a date or time, an agent's dated act, a relay; a date alone
is data there. The owner's quoted words and `code` spans are set aside first, a quote running on from the line before
included, so a time he said is never a stamp. A line whose timed mention is its format (a brief's shape a test pins)
says so with `who-when: format` in a comment on that line. Exit: 0 nothing refused, 1 lines refused (listed), 2 bad
arguments. Ported from Tokens Not Included's scripts/strip_quote_dates.py and tests/comment-who-when.test.ts."""
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NAME = "JJ"
ALLOW = "who-when: format"
# (every shipped text file: code, pages, documents, and the data files' comments and prose)
KINDS = {".ts": "c", ".mjs": "c", ".js": "c", ".cjs": "c", ".kt": "c", ".kts": "c", ".css": "c", ".py": "py",
         ".ps1": "sh", ".sh": "sh", ".yml": "sh", ".toml": "sh", ".txt": "sh", ".md": "md", ".html": "html",
         ".json": "json"}
# (recorded data; and this check and its test, and the date reader's test, whose made-up cases are the point)
SKIP = ("tests/fixtures/", "scripts/who_when_check.py", "tests/test_who_when_check.py", "tests/test_strip_quote_dates.py")
# (third-party libraries, kept byte for byte: skipped, but this repository's own README beside them is read)
VENDOR = "command_bridge/web/vendor/"
# (a Python file whose strings are prose for its reader: `describe`'s text)
PROSE = ("command_bridge/cli.py",)
# (set aside: a quote or a code span, replaced by a numbered mark no rule can match)
OPEN, SHUT = chr(0xE000), chr(0xE001)

# a time of day (10:00, 10:00:30, 10:00:00-10:02:00, 10:00/10:05)
TIME = r"\d{1,2}:\d\d(?::\d\d)?(?:\.\d+)?(?:-\d{1,2}(?::\d\d){0,2})?(?:/\d{1,2}:\d\d(?::\d\d)?)*"
DATE = r"(?:20\d\d-\d\d-\d\d|(?<![\d-])\d{1,2}-\d\d(?![\d-]))"
STAMP = rf"(?:~?(?:{DATE}(?:/{DATE})*(?:\s+{TIME})?|{TIME}))"
STAMPS = rf"{STAMP}(?:(?:\s*,\s*|\s+and\s+){STAMP})*"
BEFORE = r"(?:;\s*|:\s*|,?\s+(?:from\s+)?)"
LEAD = r"\s*(?://|#|\*(?!/)|<!--)?\s*"
# (across a line break, only a date that can be one, a month and a day, so a range carried over, "20-40 s", is no date)
REAL_DATE = r"(?:20\d\d-\d\d-\d\d|(?<![\d-])(?:0?[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))"

TEAM = ("astra", "atlas", "capella", "castor", "deneb", "dexter", "draco", "genie", "hubble", "kepler", "lyra", "magnus",
        "mira", "nova", "orion", "phoenix", "polaris", "rigel", "sirius", "spica", "vega", "vela", "regulus", "procyon",
        "mizar", "hadar", "alcor", "antares", "mintaka", "electra", "arcturus", "altair", "bellatrix")
# (the team's agents are lane names all over this repository's data and examples: a name alone is never refused, only
# the patterns that make it the one who acted)
AGENT = rf"(?i:\b(?:{'|'.join(TEAM)})\b)"
ACTS = ("go|ruling|rulings|call|card|read|run|plant|plants|gap|gaps|design|brief|finding|catch|review|acceptance|"
        "question|reading|pre-read|rule|ask|note|word|check|trace|measurement|cases|merge|verdict|audit|placement|"
        "recommendation|fix|proposal|count|probe|correction")
WHO_WHEN = {
    "an agent and a date or time": re.compile(rf"{AGENT},?\s+(?:20\d\d-\d\d-\d\d|\d{{1,2}}-\d{{2}}\b|\d{{1,2}}:\d\d)"),
    "an agent's act, dated": re.compile(
        rf"{AGENT}'s\s+(?:[a-z-]+\s+)?(?:20\d\d-\d\d-\d\d|\d{{1,2}}-\d{{2}}\b|\d{{1,2}}:\d\d)"),
    "an agent's act": re.compile(rf"{AGENT}'s\s+(?i:{ACTS})\b"),
    "an agent on a commit": re.compile(rf"{AGENT}\s+on\s+[0-9a-f]{{7}}\b"),
    "relayed by an agent": re.compile(rf"\bvia\s+{AGENT}"),
    "an agent who acted": re.compile(rf"{AGENT}\s+(?:found|measured|noticed|caught|ruled|asked|relayed|planted|verified|"
                                     rf"reviewed|traced|saw)\b"),
    "the team's rule": re.compile(r"(?i:\bthe team(?:'s)? (?:rule|ruling)\b)"),
    "a date and a time": re.compile(r"\b\d{1,2}-\d{2},?\s+\d{1,2}:\d{2}"),
    "a time stamped after a quote": re.compile(r"‹›\*?\s*\(\d{1,2}:\d\d"),
    "a date": re.compile(r"(?<![\d\-/.:])(?:20\d\d-)?(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d\-T]|:\d)"),
}
# (the rules about people: all that is read in a code string or a test's data)
PEOPLE = ("an agent and a date or time", "an agent's act, dated", "relayed by an agent", "an agent on a commit")


def dated(name: str = NAME) -> re.Pattern[str]:
    """The owner's name with a date or time within reach, or a stamp set just before it."""
    n = re.escape(name)
    return re.compile(rf"\b{n}\b[^\n]{{0,60}}?(?:{DATE}|\b{TIME})|(?:{DATE}|\b{TIME}){BEFORE}\(?{n}\b")


def across_dated(name: str = NAME) -> re.Pattern[str]:
    """The owner's name, then within reach a real date or a time: a mention whose stamp may stand past a line break."""
    return re.compile(rf"\b{re.escape(name)}\b[^\n]{{0,60}}?(?:{REAL_DATE}|\b{TIME})")


# ---- the reader: where each line's comment or prose text starts and ends ------------------------------------------

def _inner(literal: str) -> tuple[int, int]:
    """How many characters open a string literal (its prefix and quote marks) and how many close it."""
    m = re.match(r"[rRbBuUfF]*('''|\"\"\"|'|\")", literal)
    return (len(m.group(0)), len(m.group(1))) if m else (0, 0)


def _strings(lines: list[str]):
    """Each string token of a Python source, and whether it is a docstring."""
    toks = list(tokenize.generate_tokens(io.StringIO("\n".join(lines) + "\n").readline))
    opens = {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}
    prev = None
    for k, t in enumerate(toks):
        if t.type in (tokenize.STRING, tokenize.COMMENT):
            nxt = next((u for u in toks[k + 1:] if u.type != tokenize.COMMENT), None)
            doc = t.type == tokenize.STRING and (prev is None or prev.type in opens) and nxt is not None and \
                nxt.type in (tokenize.NEWLINE, tokenize.ENDMARKER)
            yield t, doc
        if t.type not in (tokenize.NL, tokenize.COMMENT):
            prev = t


def py_spans(lines: list[str], prose: bool = False) -> list[tuple[int, int] | None]:
    """A Python file's comments and docstrings, read by Python's own tokenizer (a string ending on a line of its own is
    no docstring opening; a `#` in a string is no comment); a string spanning lines read as a page for its own comments;
    with `prose`, every string read inside its quote marks, a key and its value on one line read together."""
    out: list[tuple[int, int] | None] = [None] * len(lines)

    def put(r: int, a: int, b: int) -> None:
        if 0 <= r < len(out) and out[r] is None and a < b:
            out[r] = (a, b)

    for t, doc in _strings(lines):
        (sr, sc), (er, ec) = t.start, t.end
        if t.type == tokenize.COMMENT:
            put(sr - 1, sc + 1, len(lines[sr - 1]))
        elif doc:
            for r in range(sr, er + 1):
                put(r - 1, sc if r == sr else 0, ec if r == er else len(lines[r - 1]))
        elif prose:
            a0, b0 = _inner(t.string)
            for r in range(sr, er + 1):
                a, b = (sc + a0 if r == sr else 0), (ec - b0 if r == er else len(lines[r - 1]))
                old = out[r - 1]
                if old and a < b:
                    out[r - 1] = (min(old[0], a), max(old[1], b))
                else:
                    put(r - 1, a, b)
        elif er > sr:
            for i, span in enumerate(comment_spans(lines[sr - 1:er], "html")):
                if span:
                    r = sr - 1 + i
                    put(r, max(span[0], sc) if i == 0 else span[0], min(span[1], ec) if r == er - 1 else span[1])
    return out


def code_strings(lines: list[str]) -> list[tuple[int, int, int]]:
    """Every string literal of a Python file that is no docstring, read inside its quote marks: (line, start, end)."""
    out: list[tuple[int, int, int]] = []
    for t, doc in _strings(lines):
        if t.type != tokenize.STRING or doc:
            continue
        (sr, sc), (er, ec) = t.start, t.end
        a0, b0 = _inner(t.string)
        for r in range(sr, er + 1):
            a, b = (sc + a0 if r == sr else 0), (ec - b0 if r == er else len(lines[r - 1]))
            if a < b:
                out.append((r - 1, a, b))
    return out


def json_spans(lines: list[str]) -> list[tuple[int, int] | None]:
    """A .json file's prose: each line's string value, read inside its quote marks (a key is a name, not prose)."""
    out: list[tuple[int, int] | None] = []
    for line in lines:
        m = re.search(r":\s*\"((?:\\.|[^\"\\])*)\"", line) or re.search(r"\"((?:\\.|[^\"\\])*)\"", line)
        out.append((m.start(1), m.end(1)) if m and m.end(1) > m.start(1) else None)
    return out


def comment_spans(lines: list[str], kind: str) -> list[tuple[int, int] | None]:
    """For each line, where its comment or prose text starts and ends (None: none on it)."""
    if kind == "json":
        return json_spans(lines)
    if kind in ("py", "pyprose"):
        try:
            return py_spans(lines, kind == "pyprose")
        except (tokenize.TokenError, SyntaxError, IndentationError):
            kind = "py"  # (a file the tokenizer refuses: read line by line, as below)
    out: list[tuple[int, int] | None] = []
    block = False
    closing = ""
    for line in lines:
        if kind == "md":
            out.append((0, len(line)))
            continue
        if kind == "py":
            t = line.strip()
            if block:
                out.append((0, len(line)))
                block = not ('"""' in t or "'''" in t)
                continue
            if re.match(r'^[rbu]?("""|\'\'\')', t):
                out.append((0, len(line)))
                block = len(re.findall(r'"""|\'\'\'', t)) < 2
                continue
        if kind in ("py", "sh"):
            m = re.search(r"(?:^|\s)#", line)
            out.append((m.end(), len(line)) if m else None)
            continue
        pairs = [("<!--", "-->"), ("/*", "*/")] if kind == "html" else [("/*", "*/")]
        if closing:
            end = line.find(closing)
            out.append((0, len(line) if end < 0 else end))
            closing = closing if end < 0 else ""
            continue
        found = [(line.find(o), o, c) for o, c in pairs if line.find(o) >= 0]
        start, opener, closer = min(found) if found else (-1, "", "")
        line_c = re.search(r"(?:^|[\s;,)])//", line)
        if start >= 0 and (not line_c or start < line_c.start()):
            end = line.find(closer, start + len(opener))
            out.append((start, len(line) if end < 0 else end))
            closing = closer if end < 0 else ""
            continue
        out.append((line_c.end(), len(line)) if line_c else None)
    return out


# ---- the owner's words, set aside -----------------------------------------------------------------------------------

def _mask(seg: str, opened: bool = False) -> tuple[str, list[str]]:
    """The segment with its quotes and `code` spans set aside, and what was set aside. `opened`: the line before left a
    quote open, so this line's words up to its first closing mark are quoted too. A docstring's three quotes open none."""
    kept: list[str] = []
    head = ""
    if opened:
        end = re.search(r"[\"”]\*?", seg.replace('"""', "\0\0\0"))
        quoted, seg = (seg, "") if not end else (seg[:end.end()], seg[end.end():])
        kept.append(quoted)
        head = f"{OPEN}0{SHUT}"

    def put(m: re.Match[str]) -> str:
        kept.append(m.group(0))
        return f"{OPEN}{len(kept) - 1}{SHUT}"
    return head + re.sub(r"\"\"\"|'''|`[^`\n]*`|\*?\"[^\"\n]*\"\*?|“[^”\n]*”|\*?\"[^\"\n]*$|“[^”\n]*$", put, seg), kept


def masked(seg: str, opened: bool = False) -> str:
    """The segment as the rules read it: every quote and code span one mark, `‹›`."""
    return re.sub(rf"{OPEN}\d+{SHUT}", "‹›", _mask(seg, opened)[0])


def leaves_open(seg: str, opened: bool = False) -> bool:
    """Whether the segment ends inside a quote: his words running on to the next line."""
    _, kept = _mask(seg, opened)
    if opened and kept and not re.search(r"[\"”]\*?$", kept[0]):
        return True
    quotes = [k for k in kept if re.match(r"\*?[\"“]", k) and k not in ('"""', "'''")]
    return bool(quotes) and not re.search(r".[\"”]\*?$", quotes[-1]) and quotes[-1] is kept[-1]


def who_when(text: str, people_only: bool = False) -> str | None:
    """Why the (masked) text breaks the rule, or None."""
    if dated().search(text):
        return f"{NAME} with a date or time: {dated().search(text).group(0)}"  # type: ignore[union-attr]
    for why, r in WHO_WHEN.items():
        if people_only and why not in PEOPLE:
            continue
        m = r.search(text)
        if m:
            return f"{why}: {m.group(0)}"
    return None


# ---- the check ------------------------------------------------------------------------------------------------------

def breaches(text: str, kind: str) -> dict[int, str]:
    """Every line (1-based) of the text that breaks the rule, and why: comment and prose text for the whole rule, a
    mention carried over a line break, and in a Python file every other string literal for the people in it."""
    lines = text.split("\r\n" if "\r\n" in text else "\n")
    spans = comment_spans(lines, kind)
    out: dict[int, str] = {}
    segs: list[str] = []
    opened = False
    for i, sp in enumerate(spans):
        if not sp:
            opened = False
            segs.append("")
            continue
        seg = masked(lines[i][sp[0]:sp[1]], opened)
        segs.append(seg)
        why = who_when(seg)
        if why:
            out[i + 1] = why
        opened = leaves_open(lines[i][sp[0]:sp[1]], opened)
    # (the owner's name ending one line and its stamp opening the next, or reached across the break)
    end = re.compile(rf"\b{NAME}[,:]?\s*$")
    head = re.compile(rf"^(?:{LEAD}){STAMPS}")
    reach = across_dated()
    for i in range(len(segs) - 1):
        if not segs[i] or not segs[i + 1] or (i + 2) in out:
            continue
        if end.search(segs[i]) and head.match(segs[i + 1]):
            out[i + 2] = f"{NAME} with a date or time across a line break"
            continue
        joined, k = f"{segs[i]} {segs[i + 1]}", len(segs[i]) + 1
        if any(m.start() < len(segs[i]) and m.end() > k for m in reach.finditer(joined)):
            out[i + 2] = f"{NAME} with a date or time across a line break"
    if kind in ("py", "pyprose"):
        try:
            strings = code_strings(lines)
        except (tokenize.TokenError, SyntaxError, IndentationError):
            strings = []
        for r, a, b in strings:
            if (r + 1) in out or ALLOW in lines[r]:
                continue
            why = who_when(masked(lines[r][a:b]), people_only=True)
            if why:
                out[r + 1] = why
    return out


def kind_of(rel: str) -> str | None:
    if rel.startswith(SKIP) or (rel.startswith(VENDOR) and not rel.endswith(".md")):
        return None
    return "pyprose" if rel in PROSE else KINDS.get(Path(rel).suffix)


def added_lines(diff: str) -> dict[str, set[int]]:
    """The lines (1-based, in the new file) each file's change adds, from a `git diff -U0`."""
    out: dict[str, set[int]] = {}
    file = None
    for line in diff.split("\n"):
        if line.startswith("+++ "):
            file = line[6:] if line.startswith("+++ b/") else None
            if file:
                out.setdefault(file, set())
        elif line.startswith("@@") and file:
            m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))?", line)
            if m:
                start, count = int(m.group(1)), int(m.group(2)) if m.group(2) is not None else 1
                out[file].update(range(start, start + count))
    return out


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], cwd=REPO, capture_output=True, check=True)
    return r.stdout.decode("utf-8", errors="replace")


def staged() -> list[str]:
    """What the staged changes add that breaks the rule: `file:line: why: the line`."""
    found = []
    # (-M whatever diff.renames says: a moved file's lines are not new, only what changed in it)
    for f, adds in added_lines(git("diff", "--cached", "-M", "-U0", "--no-color", "--diff-filter=ACMR")).items():
        kind = kind_of(f)
        if not kind or not adds:
            continue
        text = git("show", f":{f}")
        lines = text.split("\r\n" if "\r\n" in text else "\n")
        for n, why in sorted(breaches(text, kind).items()):
            if n in adds:
                found.append(f"{f}:{n}: {why}: {lines[n - 1].strip()[:140]}")
    return found


def message(path: str) -> list[str]:
    """A commit message's own lines (git's `#` lines left out), read as a document."""
    text = Path(path).read_text(encoding="utf-8")
    body = "\n".join(line for line in text.split("\n") if not line.startswith("#"))
    lines = body.split("\n")
    return [f"commit message: {why}: {lines[n - 1].strip()[:140]}" for n, why in sorted(breaches(body, "md").items())]


def main(argv: list[str]) -> int:
    if argv == ["--staged"]:
        found = staged()
    elif len(argv) == 2 and argv[0] == "--message":
        found = message(argv[1])
    elif len(argv) >= 2 and argv[0] == "--file":
        found = []
        for p in argv[1:]:
            path = Path(p).resolve()
            rel = path.relative_to(REPO).as_posix() if REPO in path.parents else path.name
            kind = kind_of(rel)
            if kind and path.is_file():
                text = path.read_bytes().decode("utf-8", errors="replace")
                lines = text.split("\r\n" if "\r\n" in text else "\n")
                found += [f"{rel}:{n}: {why}: {lines[n - 1].strip()[:140]}" for n, why in sorted(breaches(text, kind).items())]
    else:
        print((__doc__ or "").split("\n\n")[1], file=sys.stderr)
        return 2
    for line in found:
        print(line, file=sys.stderr)
    if found:
        print(f"refused: a new line names who acted or when, or dates {NAME}'s words; state the rule and its reason "
              f"(scripts/who_when_check.py)", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
