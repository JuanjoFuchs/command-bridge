"""What a commit adds, against the owner's real values, which stay outside this repository.

    python scripts/private_scan.py --staged           pre-commit: the lines this commit adds
    python scripts/private_scan.py --against <rev>    the lines HEAD adds to <rev>

`public_scan.py` refuses by shape and holds no private word, so it can't tell a real address or sentence from a made-up one
of the same shape, and clearing a made-up one clears both. This one compares with the real thing, wherever this machine
holds it. It refuses, in added lines only (what is already there is the release copy's to take out):

  word      one on the private list
  machine   an address of this machine (IPv4, IPv6 and its network, MAC), its host name or an adapter's own name; or an
            address on the private list
  spoken    five words in a row the owner said to an agent, in a test's data, or seven in any other file's, also when
            split over joined strings or the lines of one. A comment or a document may quote him, undated, and so may a string outside tests/
            that names him just before
  turn      the time of day of a turn of his, to the second and whatever date it is given: its log's, or one on a line of
            his notes that quotes him. And two numbers on one line that his timing log has together for one turn (its
            length, its wait, its scores), rounded or not, when at least one is exact (33.66, not 0.5 or 0.75)
  hash      a digest beside words about an address, a phone or a network: a short value is quick to find from its hash

`turn` can't see: a time on the minute (10:00:00 is what a made-up one should be), a time moved by a second or more, an exact
number alone on its line, two numbers from different rows of the log, and a turn older than the log that no note times. A
made-up time that is his by chance is refused too: write one on the minute.

The private list is release_copy.py's, outside this repository. The turn logs are the sessions folder's.
A check whose source is missing is named on stderr, never passed in silence: on a machine without them only `hash` and
`machine` run.

A hit is named by file, line and check, never by its text. Exit: 0 clean, 1 hits, 2 bad arguments."""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import ipaddress
import itertools
import json
import os
import re
import socket
import subprocess
import sys
import tokenize
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_scan  # noqa: E402
import release_copy  # noqa: E402
import strip_quote_dates  # noqa: E402

RUN = 5
"""Words in a row that make a sentence of his: four are common speech."""
RUN_ELSEWHERE = 7
"""The same outside tests/, where a string is mostly text about the tool, which shares five words with him by chance."""
NEAR = 6
"""Lines around a digest read for what it is a digest of."""
HEX = re.compile(r"(?i)(?<![0-9a-z])(?:[0-9a-f]{64}|[0-9a-f]{40}|[0-9a-f]{32})(?![0-9a-z])")
ABOUT = re.compile(r"(?i)\baddress(?:es)?\b|\bwi-?fi\b|\bphones?\b|\be-?mails?\b|\badapters?\b|\bvpn\b|\bhome[- ]network\b")
QUAD = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\d|\.\d)")
MAC = re.compile(r"(?i)(?<![0-9a-z:.-])(?:[0-9a-f]{2}([:-])(?:[0-9a-f]{2}\1){4}[0-9a-f]{2}|[0-9a-f]{12}|"
                 r"[0-9a-f]{4}(?:\.[0-9a-f]{4}){2})(?![0-9a-z:-])")
SIX = re.compile(r"(?i)(?<![0-9a-z:.])[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?![0-9a-z:])")
CLOCK = re.compile(r"(?<!\d)(?<!\d[:.])(?:[01]\d|2[0-3]):[0-5]\d:(?!00)[0-5]\d(?!:?\d)")
"""A time of day to the second, but one on the minute."""
DECIMAL = re.compile(r"(?<![\w.:])\d+\.\d{1,4}(?![\w.])")
MEASURED = ("audio_s", "speech_s", "start_s", "waited_s", "similarity", "score")
"""What the timing log measures of a turn of his. (Not the score it needed: that is a setting, and stands in every text.)"""
NOT_HIS = ("synthesized", "synthesized_all", "asr_partial")
"""Its rows about an agent's clip, or about a turn not yet whole."""
VERBATIM = re.compile(r"\*[\"“]([^\"“”\n]+)[\"”]\*")
# (names every Linux machine has: nothing of this one)
COMMON_ADAPTER = re.compile(r"(?:lo|eth\d+|eno\d+|wlan\d+|tailscale\d+|docker\d*|br-.*|veth.*|virbr\d+|tun\d+)$")
NO_ONES = re.compile(r"127\.|0\.0\.0\.0$|172\.17\.0\.1$|::1?$|(?:00:){5}00$|(?:ff:){5}ff$")
KINDS = {**public_scan.TEST_KINDS, ".html": "html", ".kt": "c", ".kts": "c", **dict.fromkeys((".sh", ".yml", ".yaml", ".toml", ".cfg", ".ini"), "sh")}
"""The kinds of file whose comments can be told from their data (strip_quote_dates.comment_spans)."""
ALL_DATA = (".json", ".jsonl", ".txt", ".csv", ".tsv")
CLOSES = re.compile(r"[\"'`]\s*[+\\]?\s*$")
OPENS = re.compile(r"\s*(?:\+\s*)?[rbfuRBFU]{0,2}[\"'`]")
CREDIT = 3
"""Lines above a string outside tests/ that may name him as the one it quotes."""


class Real(NamedTuple):
    """The owner's real values, as this machine holds them. `missing`: the sources that aren't here."""
    words: list[str] = []
    allow: frozenset[tuple[str, str]] = frozenset()
    addresses: frozenset[str] = frozenset()
    hashes: frozenset[str] = frozenset()
    names: frozenset[str] = frozenset()
    said: frozenset[str] = frozenset()
    times: frozenset[str] = frozenset()
    pairs: frozenset[tuple[str, str]] = frozenset()
    missing: tuple[str, ...] = ()


def run_spots(text: str) -> list[tuple[int, str]]:
    """PURE. (where it starts, the words) of every RUN words in a row, but a run mostly of digits: an address or a time is
    no sentence."""
    text = re.sub(r"\\[nrt]", "  ", text.lower())             # (a break written in a string is no letter of the next word)
    w = [(m.start(), m[0]) for m in re.finditer(r"[a-z0-9]+(?:'[a-z0-9]+)*", text)]
    return [(x[0][0], " ".join(y for _, y in x)) for x in (w[i:i + RUN] for i in range(len(w) - RUN + 1))
            if sum(y.isalpha() for _, y in x) > RUN - 2]


def runs(text: str) -> set[str]:
    return {r for _, r in run_spots(text)}


def addresses_in(text: str) -> set[str]:
    """PURE. The addresses a line holds, each in one written form. A public IPv6 also gives its network: the machine part
    changes by the day, and the rest is the owner's home."""
    out = set(QUAD.findall(text)) | {":".join(re.findall("..", re.sub(r"[:.-]", "", m[0].lower()))) for m in MAC.finditer(text)}
    for m in SIX.finditer(text) if text.count(":") > 1 else ():
        try:
            ip = ipaddress.IPv6Address(m[0])
        except ValueError:
            continue
        out.add(str(ip))
        if ip.is_global:
            out.add(f"network {ipaddress.IPv6Network((ip, 64), strict=False).network_address}")
    return out


# ---- the real values ------------------------------------------------------------------------------------------------

def this_machine() -> tuple[set[str], set[str]]:
    """(its addresses, its own names): the host, and adapters not named alike everywhere."""
    names, found = {socket.gethostname().lower()}, set()
    try:
        links = json.loads(subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=10).stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        links = []
        try:
            found |= {str(a[4][0]).split("%")[0] for a in socket.getaddrinfo(socket.gethostname(), None)}
        except OSError:
            pass
        node = uuid.getnode()
        if not node >> 40 & 1:                     # (that bit: no adapter was read and the number is random)
            found.add(":".join(f"{node >> s & 255:02x}" for s in range(40, -1, -8)))
    for link in links:
        found |= {str(a.get("local")) for a in link.get("addr_info") or []} | {str(link.get("address"))}
        names.add(str(link.get("ifname")).lower())
    return ({x for a in found if not NO_ONES.match(a) for x in addresses_in(a)},
            {n for n in names if len(n) > 3 and n != "localhost" and not COMMON_ADAPTER.match(n)})


def said_in(folder: Path) -> set[str]:
    """Every five words in a row of his turns, in a sessions folder's logs."""
    out: set[str] = set()
    for path in folder.glob("*.jsonl"):
        if "." in path.stem:                       # `main.timing.jsonl` and its like: no turn log
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    turn = json.loads(line)
                except ValueError:
                    continue
                if isinstance(turn, dict) and "t_start" in turn and isinstance(turn.get("text"), str):
                    out |= runs(turn["text"])
    return out


def quoted_in(globs: list[str]) -> set[str]:
    """Every five words in a row the owner's notes quote him saying, in their own form for it, `*"..."*` (a plain quote there
    may be a path or a command): what he said before this machine's log began."""
    out: set[str] = set()
    for g in globs:
        for path in glob.glob(os.path.expanduser(g)):
            for m in VERBATIM.finditer(Path(path).read_text(encoding="utf-8", errors="replace")):
                out |= runs(m[1])
    return out


def number_pairs(numbers: Iterable[str]) -> set[tuple[str, str]]:
    """PURE. Every two of these written numbers that could give a turn away: neither whole, and one of them exact, which is
    two figures or more and no step of 0.05."""
    def exact(x: str) -> bool:
        return len(x.partition(".")[2]) > 1 and len(x.replace(".", "").strip("0")) > 1 and round(float(x) * 100, 6) % 5 != 0
    part = sorted({x for x in numbers if float(x) % 1})
    return {(a, b) for a, b in itertools.combinations(part, 2) if exact(a) or exact(b)}


def _rows(path: Path) -> Iterable[dict]:
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def measured_in(folder: Path) -> tuple[set[str], set[tuple[str, str]]]:
    """(the times of day of his turns, the pairs of numbers measured of one), from a sessions folder's logs. A turn's times
    are when it was logged, that less its length, and when its final reading came."""
    times: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for path in folder.glob("*.jsonl"):
        timing = path.name.endswith(".timing.jsonl")
        if "." in path.stem and not timing:
            continue
        for row in _rows(path):
            if not timing and "t_start" not in row or timing and row.get("stage") in NOT_HIS:
                continue
            try:
                at = dt.datetime.fromisoformat(str(row.get("wall")))
            except ValueError:
                at = None
            if at and (not timing or row.get("stage") == "final_read"):
                times.add(f"{at:%H:%M:%S}")
                if not timing and isinstance(row.get("t_end"), (int, float)):
                    times.add(f"{at - dt.timedelta(seconds=row['t_end'] - row['t_start']):%H:%M:%S}")
            got = [row[k] for k in MEASURED if timing and isinstance(row.get(k), float)]
            for a, b in itertools.combinations(got, 2):
                for x, y in itertools.product(range(1, 5), repeat=2):
                    pairs |= number_pairs((f"{a:.{x}f}", f"{b:.{y}f}"))
    return times, pairs


def times_quoted_in(globs: list[str]) -> set[str]:
    """The times of day on a line of the owner's notes that quotes him: when he said it, before this machine's log began."""
    return {t for g in globs for path in glob.glob(os.path.expanduser(g))
            for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines() if VERBATIM.search(line)
            for t in CLOCK.findall(line)}


def turn_logs() -> list[Path]:
    """The sessions folders this machine may hold: COMMAND_BRIDGE_DIR, this checkout's, and the installed server's. A
    worktree has none of its own, so looking only beside this file found no log and checked nothing."""
    here = [Path(p) for p in [os.environ.get("COMMAND_BRIDGE_DIR")] if p]
    share = Path(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"))
    main = Path(release_copy.git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()).parent
    return [*here, release_copy.REPO / "sessions", main / "sessions", share / "command-bridge" / "sessions"]


def real(folder: Path | None = None) -> Real:
    folder = folder or Path(os.environ.get("COMMAND_BRIDGE_RELEASE_DIR") or os.path.expanduser("~/.command-bridge-release"))
    missing = []

    def rows(name: str) -> list[str]:
        try:
            text = (folder / name).read_text(encoding="utf-8")
        except OSError:
            return []
        return [x.strip() for x in text.splitlines() if x.strip() and not x.startswith("#")]
    words, quotes, home = rows("words.txt"), rows("quotes.txt"), rows("home-network.txt")
    if not folder.is_dir():
        missing.append("word, and part of spoken and machine: no private list on this machine")
    else:
        missing += [f"{check}: nothing of it in your private list" for check, got in (
            ("word", words), ("spoken, as notes quote it", quotes),
            ("machine, addresses it no longer has", home)) if not got]
    logged = set().union(*(said_in(d) for d in turn_logs()))
    measured = [measured_in(d) for d in turn_logs()]
    pairs = set().union(*(p for _, p in measured))
    if not logged:
        missing.append("spoken, and part of turn: no turn log on this machine")
    if not pairs:
        missing.append("turn, its lengths and waits: no timing log on this machine")
    said = logged | quoted_in(quotes)
    times = set().union(*(t for t, _ in measured)) | times_quoted_in(quotes)
    addresses, names = this_machine()
    return Real(words, frozenset((c, f) for c, _, f in (x.partition(" ") for x in rows("allow.txt"))), frozenset(addresses),
                frozenset(x.split()[1] for x in home if x.startswith("address ")), frozenset(names),
                frozenset(said), frozenset(times), frozenset(pairs), tuple(missing))


# ---- the checks -----------------------------------------------------------------------------------------------------

def _data(name: str, lines: list[tuple[int, str]], whole: str | None) -> list[tuple[int, str]]:
    """A file's added lines with their comments taken out: its code, strings and data. `whole`: the file they are in, which
    says what is a docstring. A document is prose, and may quote him: it gives none."""
    suffix = Path(name).suffix.lower()
    kind = "pypage" if name == "command_bridge/canvas/page.py" else KINDS.get(suffix)
    if not kind:
        return lines if name.startswith("tests/") or suffix in ALL_DATA else []
    full = [t for _, t in lines] if whole is None else whole.split("\n")
    spans = strip_quote_dates.comment_spans(full, kind)
    at = {n: i for i, (n, _) in enumerate(lines)} if whole is None else {n: n - 1 for n, _ in lines if n <= len(full)}
    return [(n, t[:s[0]] + t[s[1]:] if s else t) for n, i in at.items() for t, s in [(full[i], spans[i])]]


JS_PART = re.compile(r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\\.|[`{}]|\$\{|"""
                     r"""(?:(?<=[(,=:\[!&|?;>])|(?<=\breturn))(\s*)/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/""", re.S)
"""What a reader of JavaScript has to step over to find its template strings: comments, strings, patterns, braces."""
TRIPLE = re.compile(r'"""(?:\\.|.)*?"""|\'\'\'.*?\'\'\'|"(?:\\.|[^"\\\n])*"|\'[^\'\n]*\'|(?:#|//)[^\n]*', re.S)
"""TOML's strings, and Kotlin's: only a triple-quoted one crosses a line."""
SCRIPT = re.compile(r"(?is)<script\b[^>]*>(.*?)</script>")
TAG = re.compile(r"""(?is)<!--.*?-->|<(script|style)\b[^>]*>.*?</\1>|</?[a-z!](?:"[^"]*"|'[^']*'|[^'">])*>""")
"""What stands between two texts of a page. A tag's own quoted values are texts too."""
JSX_TEXT = re.compile(r"""(?<!=)[>}]([^<>{}=;]+)(?=[<{])|(?<=\w=)("[^"]*"|'[^']*')""")
"""The text of a page written in JavaScript: between tags or `{...}`, with nothing in it that only code has; and a tag's
quoted value."""
YAML_BLOCK = re.compile(r"^(\s*)(?:- +)*(?:[^#\s][^#]*?:\s+|- +)?(?:[!&]\S+\s+)*[|>][-+\d]*\s*(?:#.*)?$")
YAML_ENTRY = re.compile(r"""\s*(?:-(?:\s|$)|#|---|\.\.\.|(?:"[^"]*"|'[^']*'|[^\s"'#][^#]*?):(?:\s|$))""")


def _crossed(text: str, start: int, end: int) -> set[int]:
    """PURE. The lines that begin inside text[start:end], blanks at its two ends left out."""
    part = text[start:end]
    if "\n" not in part.strip():
        return set()
    first = text.count("\n", 0, start + len(part) - len(part.lstrip())) + 1
    return set(range(first + 1, first + part.strip().count("\n") + 1))


def _page_lines(text: str) -> set[int]:
    """PURE. The lines of a page that go on with the text, or the tag's quoted value, begun above them."""
    out: set[int] = set()
    at = 0
    for m in TAG.finditer(text):
        out |= _crossed(text, at, m.start())
        at = m.end()
        if not m[1] and not m[0].startswith("<!--"):
            for q in re.finditer(r'"[^"]*"|\'[^\']*\'', m[0]):
                out |= _crossed(text, m.start() + q.start(), m.start() + q.end())
    return out | _crossed(text, at, len(text))


def _ini_lines(rows: list[str]) -> set[int]:
    """PURE. The lines set in further than the key above them: they go on with its value."""
    out: set[int] = set()
    key: int | None = None                                   # how far the last key is set in
    for n, row in enumerate(rows, 1):
        if not row.strip() or row.lstrip()[0] in "#;":
            continue
        depth = len(row) - len(row.lstrip())
        if key is not None and depth > key:
            out.add(n)
        else:
            key = None if row.lstrip()[0] == "[" else depth
    return out


def _template_lines(text: str) -> set[int]:
    """PURE. The lines of JavaScript that begin inside a string: a template one, its `${...}` parts left out, or one
    carried on with a backslash."""
    out: set[int] = set()
    inside: list[str] = []                                   # "`" in a string's text, "{" in code within braces
    at = began = 0
    while at < len(text):
        if inside and inside[-1] == "`":
            m = re.compile(r"\\.|`|\$\{", re.S).search(text, at)
            end = m.end() if m else len(text)
            first = text.count("\n", 0, began) + 1
            if not m or m[0][0] != "\\":
                out |= set(range(first + 1, text.count("\n", 0, end) + 2))
                began = end
                if m and m[0] == "`":
                    inside.pop()
                elif m:
                    inside.append("{")
        else:
            m = JS_PART.search(text, at)
            end = m.end() if m else len(text)
            if m and m[0] == "`":
                inside.append("`")
            elif m and m[0] in ("{", "${"):
                inside.append("{")
            elif m and m[0] == "}" and inside:
                inside.pop()
            elif m and m[0][0] in "\"'":
                out |= _crossed(text, m.start(), end)
            began = end
        at = end
    return out


def _yaml_lines(rows: list[str]) -> set[int]:
    """PURE. The lines that go on with the value above them: of a `|` or `>` block, or a value simply written on."""
    out: set[int] = set()
    block: int | None = None                                 # how far the block's own key is set in
    for n, row in enumerate(rows, 1):
        depth = len(row) - len(row.lstrip())
        if block is not None and (not row.strip() or depth > block):
            out.add(n)
            continue
        block = None
        if m := YAML_BLOCK.match(row):
            block = len(m[1])
        elif n > 1 and row.strip() and rows[n - 2].strip() and depth and not YAML_ENTRY.match(row):
            out.add(n)
    return out


def _inside_a_string(name: str, lines: list[tuple[int, str]], whole: str | None) -> set[int]:
    """PURE. The lines of a file that go on with a string begun on an earlier one."""
    suffix = Path(name).suffix.lower()
    text = "\n".join(t for _, t in lines) if whole is None else whole
    if suffix != ".py":
        out = set()
        if suffix in public_scan.SCRIPTS:
            out = _template_lines(text)
            if suffix in (".jsx", ".tsx"):
                out = out.union(*(_crossed(text, *m.span(m.lastindex or 0)) for m in JSX_TEXT.finditer(text)))
        elif suffix in (".cfg", ".ini"):
            out = _ini_lines(text.split("\n"))
        elif suffix == ".html":
            out = _page_lines(text)
            for m in SCRIPT.finditer(text):
                out |= {n + text.count("\n", 0, m.start(1)) for n in _template_lines(m[1])}
        elif suffix in (".toml", ".kt", ".kts"):
            for m in TRIPLE.finditer(text):
                first = text.count("\n", 0, m.start()) + 1
                out |= set(range(first + 1, first + m[0].count("\n") + 1))
        elif suffix in (".yml", ".yaml"):
            out = _yaml_lines(text.split("\n"))
        return out if whole is not None else {lines[i - 1][0] for i in out if i <= len(lines)}
    out = set()
    opened: list[int] = []
    try:
        for t in tokenize.generate_tokens(iter(text.splitlines(True)).__next__):
            kind = tokenize.tok_name[t.type]
            if kind == "STRING":
                out |= set(range(t.start[0] + 1, t.end[0] + 1))
            elif kind.endswith("STRING_START"):              # (an f-string is one token only before Python 3.12)
                opened.append(t.start[0])
            elif kind.endswith("STRING_END") and opened:
                out |= set(range(opened.pop() + 1, t.end[0] + 1))
    except (tokenize.TokenError, SyntaxError):
        pass                                                 # (what was read before the fault still counts)
    return out if whole is not None else {lines[i - 1][0] for i in out if i <= len(lines)}


def _joined(data: list[tuple[int, str]], goes_on: set[int]) -> list[tuple[str, list[tuple[int, int]]]]:
    """PURE. The lines of data, one string's lines and strings that Python or JavaScript joins read as one text; and where
    each line starts in it. `goes_on`: `_inside_a_string`."""
    out: list[tuple[str, list[tuple[int, int]]]] = []
    for n, text in data:
        if out and out[-1][1][-1][1] == n - 1 and (n in goes_on or CLOSES.search(out[-1][0]) and OPENS.match(text)):
            before, marks = out[-1]
            out[-1] = (before + " " + (text if n in goes_on else OPENS.sub("", text, count=1)), [*marks, (len(before) + 1, n)])
        else:
            out.append((text, [(0, n)]))
    return out


def _spoken(name: str, lines: list[tuple[int, str]], have: Real, whole: str | None) -> set[int]:
    if not have.said:
        return set()
    data = [(n, t) for n, t in _data(name, lines, whole) if not t.lstrip().startswith("def ")]
    more = 0 if name.startswith("tests/") else RUN_ELSEWHERE - RUN
    out = set()
    for text, marks in _joined(data, _inside_a_string(name, lines, whole)):
        spots = [(at, r in have.said) for at, r in run_spots(text)]
        out |= {release_copy.line_at(marks, at) for i, (at, _) in enumerate(spots[:len(spots) - more])
                if all(his for _, his in spots[i:i + more + 1])}
    if not more:
        return out
    full = dict(lines) if whole is None else dict(enumerate(whole.split("\n"), 1))
    return {n for n in out if not any(public_scan.OWNER_LINE.search(full.get(m, "")) for m in range(n - CREDIT, n + 1))}


def hits(name: str, lines: list[tuple[int, str]], have: Real, skip: Iterable[str] = (),
         whole: str | None = None) -> list[tuple[int, str]]:
    """PURE. (line, check) for the lines a file gains. `skip`: checks the caller already makes; `whole`: the file's text."""
    if name.startswith(release_copy.VENDOR):
        # (somebody else's text, megabytes of it: the private words alone, and only those whose every part is in it)
        text = "\n".join(t for _, t in lines).lower()
        near = [w for w in have.words if w.startswith("re:") or all(p in text for p in re.findall(r"\w+", w.lower()))]
        find = release_copy.word_check(near)
        return [(n, "word") for n, t in lines if "word" not in skip and ("word", name) not in have.allow and find(t)]
    out: set[tuple[int, str]] = set()
    if have.words:
        find = release_copy.word_check(have.words)
        for joined, marks in release_copy.passages(lines):
            out |= {(release_copy.line_at(marks, at), "word") for at in find(joined)}
        out |= {(0, "word")} if find(name) else set()
    machine = [re.compile(rf"(?<![\w-]){re.escape(n)}(?![\w-])", re.I) for n in have.names]
    for i, (n, text) in enumerate(lines):
        if (any(a in have.addresses or hashlib.sha256(a.encode()).hexdigest() in have.hashes for a in addresses_in(text))
                or any(m.search(text) for m in machine)):
            out.add((n, "machine"))
        if have.times.intersection(CLOCK.findall(text)) or have.pairs & number_pairs(DECIMAL.findall(text)):
            out.add((n, "turn"))
        if HEX.search(text) and any(ABOUT.search(t) for m, t in lines[max(0, i - NEAR):i + NEAR + 1] if abs(m - n) <= NEAR):
            out.add((n, "hash"))
    out |= {(n, "spoken") for n in _spoken(name, lines, have, whole)}
    return sorted((n, c) for n, c in out if c not in skip and (c, name) not in have.allow)


def added(*what: str) -> release_copy.Added:
    return release_copy.added(release_copy.git("diff", "--no-renames", "--diff-filter=d", "--no-ext-diff", "--no-textconv",
                                               "-U0", "--no-color", "--inter-hunk-context=0", "--src-prefix=a/",
                                               "--dst-prefix=b/", *what))


def scan(new: release_copy.Added, rev: str, have: Real, skip: Iterable[str] = ()) -> list[tuple[str, int, str]]:
    """(file, line, check) for everything `new` adds, its files read at `rev` ("" for what is staged)."""
    return [(name, n, c) for name, lines in sorted(new.items())
            for n, c in hits(name, lines, have, skip,
                             release_copy.git("show", f"{rev}:{name}") if Path(name).suffix.lower() in KINDS else None)]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--staged", action="store_true")
    which.add_argument("--against", metavar="REV")
    a = ap.parse_args(argv)
    try:
        new = added("--cached") if a.staged else added(a.against, "HEAD")
    except release_copy.CannotRun as exc:
        print(f"private scan: {exc}", file=sys.stderr)
        return 2
    have = real()
    for m in have.missing:
        print(f"private scan, not checked: {m}", file=sys.stderr)
    found = [f"{name}:{n}: {c}" for name, n, c in scan(new, "" if a.staged else "HEAD", have)]
    for f in found:
        print(f, file=sys.stderr)
    if found:
        print(f"private scan: {len(found)} line(s) hold a real value of the owner's. Use a made-up one of the same shape; what "
              "each check compares with: scripts/private_scan.py's own docstring.", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
