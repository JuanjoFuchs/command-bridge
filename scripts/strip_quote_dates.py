"""The public scan's two readers (scripts/public_scan.py): a mention of the owner with a date or a time within reach
(the owner's ruling: "You can quote me, but you cannot specify dates and times."), and where a file's comment text is,
line by line, in each language this repository ships.

Kept to what the scan calls. The rewrite this came with (Tokens Not Included's script of the same name, ported to this
repository's .kt, .kts, .css and `#` comments) is not here: existing text stays as it is, and the hooks run
scripts/who_when_check.py on the lines a commit adds.
"""
import io
import re
import tokenize

# a date (a year's, or a month and day), a time of day (10:00, 10:00:00, 10:00:00-10:02:00), or a date then a time
# (never part of a longer number: "30:40" of "30:4000" is no time)
# (and times joined by a slash, "10:00/10:01", go whole)
TIME = r"\d{1,2}:\d\d(?::\d\d)?(?:\.\d+)?(?:-\d{1,2}(?::\d\d){0,2})?(?:/\d{1,2}:\d\d(?::\d\d)?)*(?!\d|:\d|\.\d)"
DATE = r"(?:20\d\d-\d\d-\d\d|(?<![\d-])\d{1,2}-\d\d(?![\d-]))"
# what stands between a stamp and the name after it
BEFORE = r"(?:;\s*|:\s*|,?\s+(?:from\s+)?)"


def dated(name: str) -> re.Pattern:
    """A mention of `name` with a date or time within reach, or a stamp set just before it: what the scan's `dated`
    check fails."""
    n = re.escape(name)
    return re.compile(rf"\b{n}\b[^\n]{{0,60}}?(?:{DATE}|\b{TIME})|(?:{DATE}|\b{TIME}){BEFORE}\(?{n}\b")


def py_spans(lines: list[str], page: bool, prose: bool = False) -> list[tuple[int, int] | None]:
    """A Python file's comments and docstrings, read by Python's own tokenizer, so a string that ends on a line of its own
    (the three quotes closing a page held in a string) is never taken for a docstring opening, and a `#` inside a string
    (a colour) is no comment. With `page`, a string spanning lines is an HTML page, and its own comments are read too.
    With `prose`, every string is prose for its reader (`describe`'s text)."""
    out: list[tuple[int, int] | None] = [None] * len(lines)

    def put(r: int, a: int, b: int) -> None:
        if 0 <= r < len(out) and out[r] is None and a < b:
            out[r] = (a, b)

    toks = list(tokenize.generate_tokens(io.StringIO("\n".join(lines) + "\n").readline))
    opens = {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}
    prev = None
    for k, t in enumerate(toks):
        (sr, sc), (er, ec) = t.start, t.end
        if t.type == tokenize.COMMENT:
            put(sr - 1, sc + 1, len(lines[sr - 1]))
        elif t.type == tokenize.STRING:
            nxt = next((u for u in toks[k + 1:] if u.type != tokenize.COMMENT), None)
            doc = (prev is None or prev.type in opens) and nxt is not None and nxt.type in (
                tokenize.NEWLINE, tokenize.ENDMARKER)
            if doc or prose:
                for r in range(sr, er + 1):
                    put(r - 1, sc if r == sr else 0, ec if r == er else len(lines[r - 1]))
            elif page and er > sr:
                for i, span in enumerate(comment_spans(lines[sr - 1:er], "html")):
                    if span:
                        r = sr - 1 + i
                        put(r, max(span[0], sc) if i == 0 else span[0], min(span[1], ec) if r == er - 1 else span[1])
        if t.type not in (tokenize.NL, tokenize.COMMENT):
            prev = t
    return out


def comment_spans(lines: list[str], kind: str) -> list[tuple[int, int] | None]:
    """For each line, where its comment text starts and ends (None: no comment on it). `kind`: c (`//`, `/* */`), py
    (`#` and docstrings; pypage and pyprose as in `py_spans`), sh (`#`), html (`<!-- -->`, `/* */`, `//`), md (every
    line)."""
    if kind in ("py", "pypage", "pyprose"):
        try:
            return py_spans(lines, kind == "pypage", kind == "pyprose")
        except (tokenize.TokenError, SyntaxError, IndentationError):
            kind = "py"  # (a file the tokenizer refuses: read line by line, as below)
    out: list[tuple[int, int] | None] = []
    block = False  # inside a docstring
    closing = ""  # inside a block comment: what closes it
    for line in lines:
        if kind == "md":
            out.append((0, len(line)))
            continue
        if kind == "py":
            t = line.strip()
            if block:
                out.append((0, len(line)))
                if '"""' in t or "'''" in t:
                    block = False
                continue
            if re.match(r'^[rbu]?("""|\'\'\')', t):
                out.append((0, len(line)))
                if len(re.findall(r'"""|\'\'\'', t)) < 2:
                    block = True
                continue
            m = re.search(r"(?:^|\s)#", line)
            out.append((m.end(), len(line)) if m else None)
            continue
        if kind == "sh":
            m = re.search(r"(?:^|\s)#", line)
            out.append((m.end(), len(line)) if m else None)
            continue
        # c-like and html (a page's own comments, and its style and script blocks'): block comments carry across lines
        pairs = [("<!--", "-->"), ("/*", "*/")] if kind == "html" else [("/*", "*/")]
        if closing:
            end = line.find(closing)
            out.append((0, len(line) if end < 0 else end))
            if end >= 0:
                closing = ""
            continue
        found = [(line.find(o), o, c) for o, c in pairs if line.find(o) >= 0]
        start, opener, closer = min(found) if found else (-1, "", "")
        line_c = re.search(r"(?:^|[\s;,)])//", line)
        if start >= 0 and (not line_c or start < line_c.start()):
            end = line.find(closer, start + len(opener))
            out.append((start, len(line) if end < 0 else end))
            if end < 0:
                closing = closer
            continue
        out.append((line_c.end(), len(line)) if line_c else None)
    return out
