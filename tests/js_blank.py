"""Blank a page script's comments and string bodies, so a search or a brace count sees only code.

Shared by the page tests that read index.html and shell.html as text (test_audio_route, test_device_pills).

Comments have to go because they quote reports verbatim and name every function they discuss: an assertion that a
call site exists would match the paragraph explaining why it exists. Strings have to go for the same reason, and in
the SAME pass: the socket URL is a template literal containing `//`, so a comment-first stripper eats the rest of
that line, braces included. Newlines survive so reported line numbers still mean something.

REGEX LITERALS ARE LITERALS TOO (mizar's triage, vela 2026-11-18 10:26): the page gained `/["{]/`-shaped regexes,
read as the start of a string, and the blanker ate code behind them. A `/` starts a regex where an expression may
start: after an operator or `(`, `,`, `=`, `:`, `[`, `!`, `?`, `{`, `}`, `;`, at the start, or after a keyword like
`return`. After a name, a number, `)` or `]` it is a division.
"""

_REGEX_AFTER = set("(,=:[!&|?{};+-*%<>~^")
_REGEX_KEYWORDS = {"return", "typeof", "case", "in", "of", "void", "delete", "new", "throw", "yield", "await", "else"}


def _starts_regex(out: list[str], i: int) -> bool:
    """Is the `/` at `i` the start of a regex? Read back over the blanked text, so comments already gone."""
    k = i - 1
    while k >= 0 and out[k] in " \t\r\n":
        k -= 1
    if k < 0:
        return True
    if out[k] in _REGEX_AFTER:
        return True
    end = k + 1
    while k >= 0 and (out[k].isalnum() or out[k] in "_$"):
        k -= 1
    return "".join(out[k + 1:end]) in _REGEX_KEYWORDS


def blanked(js: str) -> str:
    out = list(js)
    i, n = 0, len(js)

    def blank(lo: int, hi: int) -> None:
        for k in range(lo, min(hi, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = js[i]
        if c == "/" and i + 1 < n and js[i + 1] == "*":
            end = js.find("*/", i + 2)
            end = n if end < 0 else end + 2
            blank(i, end)
            i = end
        elif c == "/" and i + 1 < n and js[i + 1] == "/":
            end = js.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif c in "\"'`":
            j = i + 1
            while j < n:
                if js[j] == "\\":
                    j += 2
                    continue
                if js[j] == c:
                    break
                j += 1
            blank(i + 1, j)
            i = min(j, n) + 1
        elif c == "/" and _starts_regex(out, i):
            j, in_class = i + 1, False
            while j < n and js[j] != "\n":
                if js[j] == "\\":
                    j += 2
                    continue
                if js[j] == "[":
                    in_class = True
                elif js[j] == "]":
                    in_class = False
                elif js[j] == "/" and not in_class:
                    break
                j += 1
            blank(i + 1, j)
            i = min(j, n) + 1
            while i < n and js[i].isalpha():            # flags
                i += 1
        else:
            i += 1
    return "".join(out)
