"""Which of the page's own names a test's stand-in lacks.

Tests run pieces of the real page under node, with the rest of the page stood in for by hand. When a piece starts to use
a new name of the page, each stand-in without it breaks, one name at a time and only where the test happens to reach it.
`missing` reads the whole script before node does and names them all at once. conftest asks it for every node run.

A name counts when the page declares it at its top level, a whole page function in the script uses it, and nothing in
the script declares it. Read from the text with strings, comments and regexes blanked, not by a JavaScript parser."""
import functools
import re
from pathlib import Path

NEVER_REACHED = {
    "test_canvas_step.py": "F nextRepoLayout setRepoLayout",
    "test_clip_queue_gaps.py": "PRIMS channelOpen cutStream defaultLane echoGuard halfClipId heardAt lastPartial "
                               "lastPartialAt muted nativeRoutes noteServerRestarting pingSentAt pingsMissed "
                               "playingClipId readySeen refuseHeld showWatchBadge silencePlayback takeCameraStill",
    "test_history_diag.py": "loadOlder logPlaceRow logRows olderMaybe",
    "test_keyboard_shortcuts.py": "stepCanvas",
    "test_keys_from_frames.py": "agentViewsShown",
    "test_page_holds.py": "fleetTopWhy",
    "test_page_lost_connection.py": "checkKey echoGuard lastPartial lastPartialAt muted nativeRoutes "
                                    "noteServerRestarting showWatchBadge takeCameraStill",
    "test_reconnect_page.py": "channelOpen",
    "test_say_carries_frame.py": "canvasClosedAt",
    "test_shell_stop_stays_stopped.py": "checkKey",
    "test_typebox_room.py": "typedText typedWaiting",
    "test_views_shown.py": "CMD_OUTCOME REPO_BOX_ALPHA REPO_BOX_FILL SX SY cmdOutcomeCol colonyGate colonyLoads "
                           "colonyReloadsAway colonyShowsDown commitTick countRaf fBase fGit fleetAgeFade fleetCmdPhases "
                           "fleetCrewStrip fleetTreeDots fleetTreeExt fleetTreeLabels fleetTreeLinks laneHue lanes "
                           "listenForShortcuts repoBoxRects ringBg ringStyle roundRectPath runRingStyle strokeRing "
                           "titleRow token",
}
"""Names a stand-in lacks and its tests never reach, by file: the gaps there were when this check was written. A new gap
is stood in for in the test; it belongs here only when the piece of the page that uses it can't run in that test."""


def refuse_gaps(js: str, test_file: str) -> None:
    """Fail, naming every gap at once, when a script about to run under node stands in for less than its page uses."""
    known = NEVER_REACHED.get(test_file, "").split()
    if gaps := [g for g in missing(js) if g.split(" ")[0] not in known]:
        raise AssertionError(f"{test_file}'s stand-in for the page lacks {len(gaps)} name(s) the page now uses: "
                             f"{'; '.join(gaps)}. Declare them in the test's script (tests/page_standin.py).")


WEB = Path(__file__).resolve().parent.parent / "command_bridge" / "web"
PAGES = ("shell.html", "index.html")

_TEXT = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")
_REGEX = re.compile(r"/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[a-z]*")
_A_VALUE = re.compile(r"[\w$)\]}]\s*\Z")                                          # a `/` after it divides...
_NO_VALUE = re.compile(r"(?<![\w$.])(?:return|typeof|case|in|of|else)\s*\Z")      # ...but after these starts a regex
_WORD = re.compile(r"(?<![\w$])(?<!(?<!\.\.)\.)[A-Za-z_$][\w$]*(?![\w$])")        # not `x.name`, yet `...name`
_DECLARED = re.compile(r"\b(?:function\*?|class|const|let|var)\s+([A-Za-z_$][\w$]*)")
_FUNCTION = re.compile(r"^( *)(?:async )?function\*? ([A-Za-z_$][\w$]*)\(", re.M)


def blanked(js: str) -> str:
    """The code with its texts blanked: strings, comments, regexes, and a template's text but not the code in its `${}`.
    In ONE pass: a `//` in a template is no comment, and a quote in a comment opens nothing."""
    out: list[str] = []
    stack: list = []                               # "`" inside a template's text, else the depth of a `${}`
    i = 0
    while i < len(js):
        c = js[i]
        text = bool(stack) and stack[-1] == "`"
        if text and c == "\\":
            i += 2
            continue
        if not text and c in "/\"'":
            m = _TEXT.match(js, i)
            if m is None and c == "/":
                before = "".join(out[-20:])
                if _NO_VALUE.search(before) or not _A_VALUE.search(before):
                    m = _REGEX.match(js, i)
            if m:
                out.append("\n" * m.group().count("\n") or " ")
                i = m.end()
                continue
        if c == "`":
            if text:
                stack.pop()
            else:
                stack.append("`")
            out.append(" ")
        elif text and js.startswith("${", i):
            stack.append(0)
            out.append(" (")
            i += 2
            continue
        elif not text:
            if stack and c == "{":
                stack[-1] += 1
            elif stack and c == "}":
                if stack[-1] == 0:
                    stack.pop()
                    out.append(") ")
                    i += 1
                    continue
                stack[-1] -= 1
            out.append(c)
        i += 1
    return "".join(out)


def _declared(code: str) -> set[str]:
    """Every name the code declares anywhere: also in a list (`let a = 1, b;`), a pattern, a parameter or globalThis."""
    names = set(_DECLARED.findall(code)) | set(re.findall(r"\b(?:globalThis|window|global)\.([\w$]+)\s*=", code))
    for m in re.finditer(r"\b(?:const|let|var)\b([^;]*)", code):
        names |= set(re.findall(r"(?:^|[,{\[])\s*(?:\.\.\.)?([A-Za-z_$][\w$]*)", m.group(1)))
        names |= set(re.findall(r":\s*([A-Za-z_$][\w$]*)\s*[,}=]", m.group(1)))
    for m in re.finditer(r"\bfunction\b[^(]*\(([^)]*)\)|\(([^()]*)\)\s*=>|([A-Za-z_$][\w$]*)\s*=>|\bcatch\s*\(([^)]*)\)", code):
        names |= set(_WORD.findall(next(g for g in m.groups() if g is not None)))
    return names


@functools.cache
def _page(name: str) -> tuple[frozenset[str], dict[str, str]]:
    """The page's top-level names, and each function it has: {its text, as a test cuts it out: its name}."""
    html = (WEB / name).read_text(encoding="utf-8")
    top: set[str] = set()
    functions: dict[str, str] = {}
    for script in re.findall(r"<script\b[^>]*>([\s\S]*?)</script>", html):
        code = blanked(script)
        indents = [len(m) for m in re.findall(r"^( *)(?:async )?function ", code, re.M)]
        if not indents:
            continue
        lead = min(indents)
        for ln in re.findall(rf"^ {{{lead}}}(?! )(.*)$", code, re.M):
            if m := re.match(r"(?:async )?function\*? ([\w$]+)|class ([\w$]+)", ln):
                top.add(m.group(1) or m.group(2))
            elif m := re.match(r"(?:const|let|var)\s+(.*)", ln):
                top |= set(re.findall(r"(?:^|,)\s*([A-Za-z_$][\w$]*)\s*(?==|,|;|$)", m.group(1)))
        for m in _FUNCTION.finditer(script):
            end = re.compile(rf"^{m.group(1)}\}}", re.M).search(script, m.end())
            if end and "\n" in script[m.start():end.end()]:
                functions[script[m.start() + len(m.group(1)):end.end()]] = m.group(2)
    return frozenset(top), functions


def missing(js: str) -> list[str]:
    """`name (used by a, b)` for each name of the page the script's whole page functions use and nothing in it declares."""
    named = set(re.findall(r"\bfunction\*? ([\w$]+)\(", js))
    found: dict[str, set[str]] = {}
    declared: set[str] | None = None
    for page in PAGES:
        top, functions = _page(page)
        for text, name in functions.items():
            if name not in named or text not in js:
                continue
            declared = _declared(blanked(js)) if declared is None else declared
            code = blanked(text)
            keys = set(re.findall(r"[{,]\s*([A-Za-z_$][\w$]*)\s*:", code))      # an object's key is no use of the name
            for word in set(_WORD.findall(code)) & top - declared - keys:
                found.setdefault(word, set()).add(name)
    return [f"{word} (used by {', '.join(sorted(by))})" for word, by in sorted(found.items())]
