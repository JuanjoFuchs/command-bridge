"""The public pattern scan: what keeps the owner's internals out of the public repo, holding no private word
itself (spec 006 NFR2a). In this repository no hook and no CI step runs it: it is run by hand over the whole tree
(`--tree`) before a public push, and its hits are read. The other modes are for a repository that wires it into its hooks
(pre-commit, commit-msg, pre-push) and its CI. The private word scan is a second layer, never here.

    python scripts/public_scan.py --staged             pre-commit: every staged file, as staged
    python scripts/public_scan.py --message <file>     commit-msg: the message being written
    python scripts/public_scan.py --push               pre-push: the ref lines on stdin; every pushed commit's message
                                                       and the files it changed, as that commit has them
    python scripts/public_scan.py --range <a>..<b>     the same for every commit in a range (CI, on a push)
    python scripts/public_scan.py --text <file>        any prose bound for the repo's pages: a pull request's title and
                                                       body (CI), a comment, a merge message
    python scripts/public_scan.py --tree               every tracked file (CI: the tree as it stands)
    python scripts/public_scan.py --ci                 CI's step: reads GITHUB_EVENT_PATH; a pull request's commits,
                                                       its changed files, its title and body; a push's commits

What it refuses, everywhere (files, messages, prose):
  email     an address outside the example domains
  path      an absolute home or drive path (C:\\..., D:/..., /home/<x>/, /Users/<x>/)
  host      a machine's tailnet name (*.ts.net)
  ip        an IPv4 address other than loopback, 0.0.0.0 and the documentation ranges
  key       a key-shaped string: a private key block, a cloud or API token by its known prefix
  session   a link to a Claude Code session, or a session trailer
  vault     a notes-vault wikilink ([[note]]) or a vault note's emoji-prefixed name
  profile   a Claude Code profile folder by its own name (.claude-<name>): the plain .claude is everyone's
  dated     the owner's words or a mention of the owner with a date or a time (scripts/strip_quote_dates.py), on every
            line, strings and data files included
  who       an agent of the team named as the one who ruled, found, verified or relayed; in a file, the acting shapes
            only (a name alone is a lane, data); in a message or prose, any team agent that is no character of the cast
In files only:
  metadata  EXIF, XMP or text chunks in an image (PNG, WebP, JPEG, GIF); any video
  fixture   a recorded transcript or turn log (JSON lines carrying a session id, or a lane's turns), or a file named by a
            session id: test data is made up or generated, never a real session's record
  quote     the owner's real words as a test's data: a quoted phrase of three words or more that the tree quotes the owner
            saying elsewhere (a comment may quote the owner undated; a test's cases are made up)
In messages and prose only:
  prompt    a Prompt: field, a recorded prompt carried into the history
(A new comment line is held to the full who-and-when rule by the comment check as it is committed:
tests/comment-who-when.test.ts in Tokens Not Included, scripts/who_when_check.py in Command Bridge.)

A hit is named by place and check, never by the text it matched, so the output can't publish it. The allow list,
scripts/public-scan-allow.txt, clears one check for a file or a glob (`<glob><TAB><check><TAB><reason>`); a path is
cleared by its exact text (`path=<the made-up path>`) for the files a glob names, and so are addresses (`ip=<one> <another>`),
so a real one written beside a made-up one is still refused; `key` can't be cleared, `session` only for the files
that test the check itself (`SESSION_CASES`), and nothing clears a message.

Exit: 0 clean, 1 hits (listed on stderr), 2 bad arguments."""
import fnmatch
import json
import os
import pathlib
import re
import struct
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))


def utf8_stdio() -> None:
    """Its input and output in UTF-8 whatever the system's code page, set first in main: a note's emoji piped in on
    Windows without Python's UTF-8 mode never matched."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")   # type: ignore[union-attr]
        except (AttributeError, ValueError):     # (replaced or closed streams: as they are)
            pass


REPO = pathlib.Path(__file__).resolve().parents[1]
ALLOW = REPO / "scripts" / "public-scan-allow.txt"
SESSION_CASES = {"scripts/release_copy.py", "tests/test_release_copy.py", "tests/test_public_scan.py"}
IMAGES = {".webp", ".png", ".jpg", ".jpeg", ".gif"}
VIDEOS = {".mp4", ".webm", ".mov", ".mkv"}
BINARY = IMAGES | VIDEOS | {".ico", ".woff", ".woff2", ".gz", ".zip", ".tgz"}

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
EXAMPLE_DOMAINS = re.compile(r"(^|\.)(example\.(com|org|net)|example|test|invalid|localhost)$", re.I)
# (a GitHub no-reply address is the one a commit's author line publishes on purpose, never written into the text)
# (a drive path needs a name after the separator, so a regex like `[a-z]:\\` or a URL's `s://` isn't one)
# (a Windows home is read with its user's folder, as a POSIX one is, so clearing a made-up home by its text never clears
# every home on that drive: the drive's Users folder alone would match every user's folder under it)
PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:(?:\\\\|\\|/)(?i:users)(?:\\\\|\\|/)[A-Za-z0-9_.$ -]*[A-Za-z0-9_$]"
                  r"|(?<![A-Za-z0-9])[A-Za-z]:(?:\\\\|\\|/)[A-Za-z0-9_.$ -]*[A-Za-z0-9_$]|/(?:home|Users)/[A-Za-z0-9_.-]+")
HOST = re.compile(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.ts\.net\b", re.I)
# (a sentence's full stop may follow the address; a further digit group may not, or it's a version or a timestamp)
IPV4 = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\d|\.\d)")
# (a package version's tail, not an address: apt writes a Debian or Ubuntu revision as "-0ubuntu0.24.04.5", the four dotted
# numbers right after the distribution's name; an address glued to any other word, "server_" or "x", is still one)
VERSION_TAIL = re.compile(r"-\d*(?:ubuntu|deb|debian)$", re.I)
KEY = re.compile(
    r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"              # an AWS access key
    r"|(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{36,}"                          # a GitHub token
    r"|(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{40,}"
    r"|(?<![A-Za-z0-9_-])sk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}"               # an Anthropic or OpenAI key
    r"|(?<![A-Za-z0-9_-])xox[abposr]-[A-Za-z0-9-]{10,}"                      # a Slack token
    r"|(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}"                              # a Google API key
    r"|(?<![A-Za-z0-9_-])npm_[A-Za-z0-9]{36}")                               # an npm token
SESSION = re.compile(r"claude\.ai/code/session_|\bClaude-Session[:]", re.I)
# (a note's name starts with a letter and holds no comma, bracket, brace or quote: code's nested lists, `[[a, b]]`, and a
# shell test, `[[ -f x ]]`, are no links)
WIKILINK = re.compile(r"\[\[[^\W\d_][^\[\]\n,{}()\"'=<>]{0,120}\]\]")
# (a vault's note types are told by an emoji before the name: a project, an area, a person, a reflection)
NOTE_NAME = re.compile(r"(?:📦|🧠|💼|🏠|🪞|👤|🗺️|🎯)\s?[A-Z][\w'-]*(?:\s[\w'-]+){0,6}")
PROFILE = re.compile(r"(?<![\w-])\.claude-[A-Za-z0-9][\w-]*")
PROMPT = re.compile(r"^\s*Prompt:", re.M)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

OWNER = "JJ"
TEAM_NAMES = REPO / "release" / "team-names.txt"


def team_only() -> list[str]:
    """Further names to refuse, from a private list. A checkout without one has none."""
    if not TEAM_NAMES.exists():
        return []
    lines = (w.strip().lower() for w in TEAM_NAMES.read_text(encoding="utf-8").splitlines())
    return [w for w in lines if w and not w.startswith("#")]


TEAM_ONLY = team_only()
ACTS = r"(?:found|measured|noticed|caught|ruled|asked|relayed|planted|verified|reviewed|traced|saw)"
OWNS = (r"(?:go|ruling|call|card|read|run|plant|plants|gap|design|brief|finding|catch|review|acceptance|question|reading|"
        r"pre-read|rule|ask|note|word|check)")


def cast() -> list[str]:
    """The names an agent can be called by in this repository. Tokens Not Included: its cast's roster. Command Bridge,
    which has no cast: the team list its own comment check (who_when_check.py, beside this script) already holds."""
    roster = REPO / "web" / "cast" / "roster.json"
    if roster.exists():
        return list(json.loads(roster.read_text(encoding="utf-8")))
    try:
        from who_when_check import TEAM
    except ImportError:
        return []
    return list(TEAM)


def who_patterns(anywhere: bool) -> list[re.Pattern[str]]:
    """The agent named as the one who acted: comment-who-when's WHO. With `anywhere` (prose: a message, a pull request's
    text), a team agent that is no character of the cast fails wherever it is named, as in a comment; in a file's text only
    the acting shapes fail here: a name alone is a lane."""
    names = [*cast(), *TEAM_ONLY]
    if not names:
        # (with no name to match, `(?:)` is an empty alternation, and every pattern below would match any time or act
        # on any line)
        return [re.compile(r"\bthe team(?:'s)? (?:rule|lead|ruling)\b", re.I)]
    name = "(?:" + "|".join(re.escape(n) for n in names) + ")"
    stamp = r"(?:20\d\d-\d\d-\d\d|\d{1,2}-\d{2}\b|\d{1,2}:\d\d)"
    return [re.compile(p, re.I) for p in (
        # (an empty list would make `\b(?:)\b`, which matches any word)
        *([rf"\b(?:{'|'.join(map(re.escape, TEAM_ONLY))})\b"] if anywhere and TEAM_ONLY else []),
        rf"\b{name},?\s+{stamp}",
        rf"\b{name}'s\s+(?:[a-z-]+\s+)?{stamp}",
        rf"\b{name}'s\s+{OWNS}\b",
        rf"\b{name}\s+on\s+[0-9a-f]{{7}}\b",
        rf"\bvia\s+{name}\b",
        rf"\b{name}\s+{ACTS}\b",
        r"\bthe team(?:'s)? (?:rule|lead|ruling)\b")]


# Addresses that are the same for everybody, so they tell nothing of a machine: the private and tailnet blocks, written as
# blocks, the Android emulator's host, and Tailscale's resolver. A browser's version (`Chrome/130.0.0.0`) is no address.
EVERYBODYS = re.compile(r"(?<![\w.])(?:(?:10\.0\.0\.0/8|172\.16\.0\.0/12|192\.168\.0\.0/16|100\.64\.0\.0/10)(?!\d)"
                        r"|(?:10\.0\.2\.2|100\.100\.100\.100)(?![\w./:]|\.\d))"
                        r"|\b(?:Chrome|Chromium|Edg|Firefox)/\d+\.\d+\.\d+\.\d+(?![\d.])")


def public_ip(m: re.Match) -> bool:
    octets = [int(g) for g in m.groups()]
    if any(o > 255 for o in octets):
        return False
    a, b = octets[0], octets[1]
    # (loopback, the any-address, and the documentation ranges RFC 5737 sets aside for examples)
    return not (a == 127 or octets == [0, 0, 0, 0] or (a, b, octets[2]) in {(192, 0, 2), (198, 51, 100), (203, 0, 113)})


def addresses(line: str) -> list[str]:
    """The public IPv4 addresses on a line, as written: a dotted quad that is no package version's tail (`VERSION_TAIL`, the
    one rule for it, read by the release export's check too). Nothing in the digits tells a version from an address, so a
    bare dotted quad with no distribution's name right before it is still one."""
    everybodys = [m.span() for m in EVERYBODYS.finditer(line)]
    return [m.group(0) for m in IPV4.finditer(line) if public_ip(m) and not VERSION_TAIL.search(line[:m.start()])
            and not any(a <= m.start() and m.end() <= b for a, b in everybodys)]


def line_checks(line: str, made_up: frozenset[str] = frozenset()) -> list[str]:
    """The checks a line of any text breaks: files, messages and prose alike. `made_up`: the paths and addresses the allow
    list clears by their exact text for this file (`cleared_texts`); any other one on the line is still a hit."""
    out = []
    if any(not EXAMPLE_DOMAINS.search(m.group(1)) and not m.group(1).lower().endswith("users.noreply.github.com")
           for m in EMAIL.finditer(line)):
        out.append("email")
    if any(m.group(0) not in made_up for m in PATH.finditer(line)):
        out.append("path")
    for check, pat in (("host", HOST), ("key", KEY), ("session", SESSION), ("profile", PROFILE)):
        if pat.search(line):
            out.append(check)
    if not made_up.issuperset(addresses(line)):
        out.append("ip")
    if WIKILINK.search(line) or NOTE_NAME.search(line):
        out.append("vault")
    return out


_said: dict[bool, tuple[re.Pattern[str], list[re.Pattern[str]]]] = {}


def said_checks(line: str, prose: bool) -> list[str]:
    """What a line says about people: the owner quoted with a date or a time, an agent named as the one who acted. Read
    on every line of every text, strings and data files included: a dated quote in a string literal or a .json would
    otherwise pass where the same words in a comment fail. `prose`: a message or a pull request's text (who_patterns)."""
    if prose not in _said:
        # (beside this script: the one reader of a dated mention)
        sys.path.insert(0, str(REPO / "scripts"))
        import strip_quote_dates
        _said[prose] = (strip_quote_dates.dated(OWNER), who_patterns(prose))
    dated, who = _said[prose]
    return (["dated"] if dated.search(line) else []) + (["who"] if any(p.search(line) for p in who) else [])


def prose_hits(text: str) -> list[tuple[int, str]]:
    """(line, check) for a commit message or a pull request's prose: every line check, the prompt field, and what a line
    says about people. Every line, `#` ones included: a pull request's heading is one, and `git commit -m` keeps them in
    the message (its cleanup strips them only when an editor wrote it); git's own template lines carry nothing a check
    refuses."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        hits += [(n, c) for c in line_checks(line)]
        if PROMPT.match(line.lstrip("#").lstrip()):
            hits.append((n, "prompt"))
        hits += [(n, c) for c in said_checks(line, prose=True)]
    return hits


# --- images (the chunks that carry metadata, read without a library)

def png_chunks(data: bytes) -> list[str]:
    found, i = [], 8
    while i + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[i:i + 8])
        if kind in (b"tEXt", b"iTXt", b"zTXt", b"eXIf"):
            found.append(kind.decode())
        i += 12 + length
    return found


def webp_chunks(data: bytes) -> list[str]:
    found, i = [], 12
    while i + 8 <= len(data):
        kind, length = data[i:i + 4], struct.unpack("<I", data[i + 4:i + 8])[0]
        if kind in (b"EXIF", b"XMP "):
            found.append(kind.decode().strip())
        i += 8 + length + (length & 1)
    return found


def jpeg_chunks(data: bytes) -> list[str]:
    found, i = [], 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker, length = data[i + 1], struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker == 0xDA:   # (start of scan: the image data, no more markers worth reading)
            break
        if marker == 0xE1:
            found.append("APP1")
        elif marker == 0xFE:
            found.append("COM")
        i += 2 + length
    return found


LOOPING = (b"NETSCAPE2.0", b"ANIMEXTS1.0")


def gif_chunks(data: bytes) -> list[str]:
    """A comment or plain-text extension, an application extension other than the looping one (XMP is one), or bytes
    after the trailer, found by walking the GIF's blocks: never by searching its bytes, since an image's compressed data
    holds any byte pair by chance (both README clips held 21 FE and 21 FF 0B with no comment in them). A GIF that can't
    be walked to its trailer is "unreadable", a hit, so a file the walk can't vouch for is looked at rather than passed."""
    found: list[str] = []

    def table(packed: int) -> int:
        return 3 * 2 ** ((packed & 7) + 1) if packed & 0x80 else 0

    def sub_blocks(i: int) -> tuple[bytes, int]:
        """The first sub-block's bytes and the index after the terminator."""
        first = None
        while True:
            size = data[i]
            if size == 0:
                return first or b"", i + 1
            if first is None:
                first = data[i + 1:i + 1 + size]
            i += 1 + size

    try:
        if data[:6] not in (b"GIF87a", b"GIF89a"):
            return ["unreadable"]
        i = 13 + table(data[10])
        while True:
            kind = data[i]
            if kind == 0x3B:   # (the trailer; anything after it is data no viewer shows, carried along)
                return found + (["trailing"] if data[i + 1:] else [])
            if kind == 0x21:
                label = data[i + 1]
                first, i = sub_blocks(i + 2)
                if label == 0xFE:
                    found.append("comment")
                elif label == 0x01:   # (a plain-text extension: words drawn over the image, or kept in it unseen)
                    found.append("text")
                elif label == 0xFF and first[:11] not in LOOPING:
                    found.append("application")
            elif kind == 0x2C:
                i += 10 + table(data[i + 9])
                _, i = sub_blocks(i + 1)   # (after the LZW minimum code size byte)
            else:
                return found + ["unreadable"]
    except IndexError:
        return found + ["unreadable"]


def metadata(name: str, data: bytes) -> list[str]:
    """The metadata chunks an image carries (empty when clean); a video is always a hit, its metadata unread."""
    ext = pathlib.PurePosixPath(name).suffix.lower()
    if ext in VIDEOS:
        return ["video"]
    reader = {".png": png_chunks, ".webp": webp_chunks, ".jpg": jpeg_chunks, ".jpeg": jpeg_chunks, ".gif": gif_chunks}
    return reader[ext](data) if ext in reader else []


# --- the owner's real words in a test's data

QUOTED = re.compile(r"[\"“]([^\"“”\n]+)[\"”]")
OWNER_LINE = re.compile(r"\bJJ\b|\bthe owner|\bthe project owner", re.I)
QUOTE_WORDS = 3
# (a test file's kind, as strip_quote_dates reads comments: `//` and `/* */`, `#` and docstrings)
SCRIPTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
TEST_KINDS = {**dict.fromkeys(SCRIPTS, "c"), ".py": "py", ".ps1": "sh"}
DATA = ("tests/fixtures/", "web/fixtures/")


def phrase(s: str) -> str:
    """A quoted phrase as it is compared: lower case, one space between words, no punctuation at its ends."""
    return " ".join(s.lower().split()).strip(" .,;:!?*")


def owner_quotes(files: dict[str, str]) -> set[str]:
    """Every quote of the owner the tree holds outside tests/: a quoted phrase on a line that names the owner, in a
    comment, a doc or a page. These are real; the owner's rule lets them stand, undated."""
    found = set()
    for rel, text in files.items():
        if rel.startswith("tests/"):
            continue
        for line in text.splitlines():
            if OWNER_LINE.search(line):
                found |= {phrase(m.group(1)) for m in QUOTED.finditer(line)}
    return {q for q in found if len(q.split()) >= QUOTE_WORDS}


def quote_test(shipped: set[str]):
    """A test of a test file's line: does it carry the owner's real words as its data? A quoted phrase of QUOTE_WORDS or
    more words that is, or is part of, a quote the tree holds elsewhere. A test's cases are made up; the owner's words
    with a made-up date beside them would publish a wrong date for them, and beside a real one, the real one."""
    def hit(line: str) -> bool:
        for m in QUOTED.finditer(line):
            p = phrase(m.group(1))
            if len(p.split()) >= QUOTE_WORDS and any(p in q for q in shipped):
                return True
        return False
    return hit


def test_data(rel: str, lines: list[str]) -> list[str]:
    """A test file's lines with their comment text taken out: its code and strings, its made-up data. A file of no kind
    the comment reader knows is all data."""
    kind = TEST_KINDS.get(pathlib.PurePosixPath(rel).suffix.lower())
    if not kind:
        return lines
    # (beside this script: the one reader of comments)
    sys.path.insert(0, str(REPO / "scripts"))
    import strip_quote_dates
    spans = strip_quote_dates.comment_spans(lines, kind)
    return [line[:s[0]] + line[s[1]:] if s else line for line, s in zip(lines, spans, strict=False)]


_shipped: set[str] | None = None


def tree_quotes() -> set[str]:
    """The owner's quotes the working tree holds outside tests/, read once per run."""
    global _shipped
    if _shipped is None:
        files = {}
        for rel in (n for n in git("ls-files", "-z").split("\0") if n and not n.startswith("tests/")):
            if pathlib.PurePosixPath(rel).suffix.lower() in BINARY:
                continue
            try:
                files[rel] = (REPO / rel).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        _shipped = owner_quotes(files)
    return _shipped


def recorded(name: str, text: str) -> bool:
    """A real session's record: a file named by a session id, or JSON lines that carry a session id (a transcript) or a
    lane's turns (a turn log)."""
    if UUID.search(pathlib.PurePosixPath(name).name):
        return True
    for line in text.splitlines()[:50]:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        # (a transcript's key: Claude Code writes sessionId, this repository's own logs session_id)
        if isinstance(rec, dict) and ("sessionId" in rec or "session_id" in rec or ("lane" in rec and "text" in rec)):
            return True
    return False


def file_hits(name: str, data: bytes, shipped: set[str] | None = None) -> list[tuple[int, str]]:
    """(line, check) for one file's bytes: its name read as a line too (line 0). A test file's data is also held to the
    owner's quotes (`shipped`, by default the tree's own), never the fixtures' data."""
    made_up = cleared_texts(name)
    hits = [(0, c) for c in line_checks(name, made_up)]
    if pathlib.PurePosixPath(name).suffix.lower() in BINARY:
        return hits + [(0, "metadata") for _ in metadata(name, data)[:1]]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return hits
    lines = text.splitlines()
    for n, line in enumerate(lines, 1):
        hits += [(n, c) for c in line_checks(line, made_up) + said_checks(line, prose=False)]
    if name.startswith("tests/") and not name.startswith(DATA):
        quote = quote_test(tree_quotes() if shipped is None else shipped)
        hits += [(n, "quote") for n, line in enumerate(test_data(name, lines), 1) if quote(line)]
    if recorded(name, text):
        hits.append((0, "fixture"))
    return hits


# --- the allow list

def allowed() -> list[tuple[str, str]]:
    """(glob, check) pairs the allow list clears; a line clearing `key`, `session` outside SESSION_CASES, or
    short of its reason, is refused."""
    if not ALLOW.exists():
        return []
    rows = []
    for n, line in enumerate(ALLOW.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"{ALLOW.name} line {n}: wants <glob><TAB><check><TAB><reason>")
        if parts[1] == "key" or (parts[1] == "session" and parts[0] not in SESSION_CASES):
            raise ValueError(f"{ALLOW.name} line {n}: {parts[1]} can't be cleared")
        rows.append((parts[0], parts[1]))
    return rows


def cleared(name: str, check: str, allow: list[tuple[str, str]]) -> bool:
    return any(c == check and fnmatch.fnmatchcase(name, g) for g, c in allow)


_text_rows: tuple[str, list[tuple[str, list[str]]]] | None = None


def cleared_texts(name: str) -> frozenset[str]:
    """The made-up paths and addresses the allow list clears for this file by their exact text (a `path=<text>` row holds
    one, an `ip=<text> <text>` row any number), read once for each allow list (the release copy points ALLOW at its own)."""
    global _text_rows
    if _text_rows is None or _text_rows[0] != str(ALLOW):
        rows = [(g, *c.partition("=")[::2]) for g, c in allowed()]
        _text_rows = (str(ALLOW), [(g, [text] if check == "path" else text.split()) for g, check, text in rows
                                   if check in ("path", "ip") and text])
    # (the list names them itself; one in its comments or reasons that no row clears is still a hit)
    return frozenset(text for g, texts in _text_rows[1] if fnmatch.fnmatchcase(name, g) or name == f"scripts/{ALLOW.name}"
                     for text in texts)


# --- git

def git_bytes(*args: str) -> bytes:
    # (a hook's GIT_INDEX_FILE is kept: a commit of named paths stages them in an index of its own)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_INDEX_FILE"}
    r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def git(*args: str) -> str:
    return git_bytes(*args).decode("utf-8", errors="replace")


ZERO = "0" * 40


def commits_of_push(lines: list[str]) -> list[str]:
    """The commits a push sends: for each ref line, what the remote doesn't have yet (a new branch: what no remote has)."""
    out: list[str] = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4 or parts[1] == ZERO:   # (a deleted ref sends nothing)
            continue
        local, remote = parts[1], parts[3]
        spec = [local, "--not", "--remotes"] if remote == ZERO else [f"{remote}..{local}"]
        out += [c for c in git("rev-list", *spec).split() if c not in out]
    return out


def scan_commit(sha: str, allow) -> list[str]:
    """Every hit in one commit: its message, and each file it adds or changes, as that commit has it."""
    found = [f"commit {sha[:12]} message line {n}: {c}" for n, c in prose_hits(git("log", "-1", "--format=%B", sha))]
    changed = git("diff-tree", "--root", "--no-commit-id", "-r", "--diff-filter=AMRC", "--name-only", "-z", sha).split("\0")
    for name in filter(None, changed):
        data = git_bytes("show", f"{sha}:{name}")
        found += [f"commit {sha[:12]} {name}:{n}: {c}" for n, c in file_hits(name, data) if not cleared(name, c, allow)]
    return found


def scan_files(names: list[str], read, allow) -> list[str]:
    found = []
    for name in names:
        found += [f"{name}:{n}: {c}" for n, c in file_hits(name, read(name)) if not cleared(name, c, allow)]
    return found


def ci(allow) -> list[str]:
    """CI's step: a pull request's commits, its changed files as its head has them, and its title and body; a push's
    commits."""
    event = json.loads(pathlib.Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    found = []
    if "pull_request" in event:
        pr = event["pull_request"]
        found += [f"pull request text line {n}: {c}" for n, c in prose_hits(f"{pr.get('title') or ''}\n{pr.get('body') or ''}")]
        rng = f"{pr['base']['sha']}..{pr['head']['sha']}"
    else:
        before, after = event.get("before", ZERO), event["after"]
        rng = after if before == ZERO else f"{before}..{after}"
    for sha in git("rev-list", rng).split():
        found += scan_commit(sha, allow)
    return found


def main(argv: list[str]) -> int:
    utf8_stdio()
    if not argv or argv[0] not in ("--staged", "--message", "--push", "--range", "--text", "--tree", "--ci"):
        print((__doc__ or "").split("\n\n")[1], file=sys.stderr)
        return 2
    mode, rest = argv[0], argv[1:]
    try:
        allow = allowed()
    except ValueError as e:
        print(f"public scan: {e}", file=sys.stderr)
        return 2
    if mode in ("--message", "--text"):
        if len(rest) != 1:
            return main([])
        where = "commit message" if mode == "--message" else "text"
        found = [f"{where} line {n}: {c}" for n, c in prose_hits(pathlib.Path(rest[0]).read_text(encoding="utf-8"))]
    elif mode == "--staged":
        names = [n for n in git("diff", "--cached", "--name-only", "--diff-filter=AMRC", "-z").split("\0") if n]
        found = scan_files(names, lambda n: git_bytes("show", f":{n}"), allow)
    elif mode == "--tree":
        names = [n for n in git("ls-files", "-z").split("\0") if n]
        found = scan_files(names, lambda n: (REPO / n).read_bytes(), allow)
    elif mode == "--push":
        found = [h for sha in commits_of_push(sys.stdin.read().splitlines()) for h in scan_commit(sha, allow)]
    elif mode == "--range":
        if len(rest) != 1:
            return main([])
        found = [h for sha in git("rev-list", rest[0]).split() for h in scan_commit(sha, allow)]
    else:
        found = ci(allow)
    for h in found:
        print(h, file=sys.stderr)
    if found:
        why = "CONTRIBUTING.md" if (REPO / "CONTRIBUTING.md").exists() else "scripts/public_scan.py's own docstring"
        print(f"public scan: {len(found)} hit(s), refused. What each check refuses and why: {why}; a made-up "
              "placeholder a test needs is cleared in scripts/public-scan-allow.txt with its reason", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
