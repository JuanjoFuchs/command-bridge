"""A frame app's spec, and the check that refuses one the tool could not build safely (`command-bridge frame check`).

An agent declares what an app shows: the command that prints its data, a layout, the kind of each card field, and the
actions a tap runs. The tool builds the page, the channel and the script from that (later slices); this module is the
gate in front of it. Every rule here is a failure the hand-written apps had:

- the page's look is the tool's: no markup, no CSS, no script, no pixel sizes, no hex colours in a spec (boxes that
  overlapped, text cut off, data with a closing script tag that broke a page);
- the layouts and field kinds are the tool's own, named, so a missing one is added to the tool with its tests, never
  written inside one app;
- a tap may send only what the spec declares: each `{placeholder}` in an action's argv is a card field, the item's key,
  or the layout's own slot (a board's `{column}` and `{row}`);
- no clock in the data: a wall-clock field changes every refresh and repaints the board for nothing; `age` is computed;
- and, given the data once, every field the spec names must be on every item.

Each problem is {code, at, message, remedy}. Pure: no I/O.
"""
from __future__ import annotations

import re
from typing import Any

from .live import EVERY_MIN_S

LAYOUTS: dict[str, tuple[str, ...]] = {
    # cards in columns by one field, optionally in rows (swimlanes) by another; column_order, column_map (a data value
    # -> the column it falls in), column_labels; limit {column, max} flags a row over it; flag_empty: a column every
    # row must have a card in (an idle agent)
    # recent {column: {field, days}}: that column keeps only cards whose date field is within days (0 = today)
    # running_toggle: true puts a button on the board that shows only the rows whose name is a lane running now (CB's
    # running_lanes)
    "board": ("columns", "rows", "column_order", "column_map", "column_labels", "limit", "flag_empty", "recent",
              "running_toggle"),
    "list": ("sort",),                # one column of cards, in the order of a field
    "grid": ("group",),               # tiles, optionally grouped by a field
}
"""Each layout kind and the keys it may be given."""

FIELD_KEYS = ("columns", "rows", "sort", "group")
"""The layout keys whose value names a field of the data (checked against the data)."""

LAYOUT_SLOTS: dict[str, tuple[str, ...]] = {"board": ("column", "row", "position"), "list": (), "grid": ("group",)}
"""What a tap on a layout knows besides the card: a board's drop target column and row, and the place in that cell it
was dropped at (`position`, from 1, the first card's place); a grid's group. An action naming `position` is the
board's REORDER: a card dropped in its own column runs it, a card dropped in another column runs `drag`."""

FIELD_KINDS = ("text", "lane", "age", "count", "link", "tag", "since_column")
"""How a card field is drawn: text as text; lane as his roster colour; age warming as it grows (from a date); count as a
bar; link as a frame or note link; tag as a chip; since_column as the minutes the card has sat in its column (the tool
remembers when it entered; the data holds no clock)."""

TOP_KEYS = {"name": True, "data": True, "layout": True, "card": True, "actions": False, "title": False}
"""Every key a spec may have, and whether it must."""

CLOCK_NAMES = re.compile(r"^(now|clock|time|timestamp|ts|(generated|updated|fetched|refreshed|rendered)_(at|on|time))$")
MARKUP_KEYS = {"html", "css", "style", "script", "js", "javascript", "template", "svg"}
MARKUP = re.compile(r"<\s*[a-zA-Z/!]|javascript:|\{[^{}]*:[^{}]*;[^{}]*\}")
PIXEL_KEYS = {"width", "height", "size", "color", "colour", "background", "font", "x", "y", "left", "top"}
PIXEL_OR_HEX = re.compile(r"\b\d+(\.\d+)?\s*(px|pt|em|rem|vh|vw)\b|#[0-9a-fA-F]{3,8}\b|\brgba?\(")
EVERY = re.compile(r"^\d+(s|m|h)$")
UNIT_S = {"s": 1, "m": 60, "h": 3600}


def every_seconds(every: str) -> int:
    """A checked `every` ("30s", "10m", "1h") in seconds."""
    return int(every[:-1]) * UNIT_S[every[-1]]
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
NAME = re.compile(r"^[a-z][a-z0-9-]*$")
RESERVED_ACTIONS = ("refresh",)
"""Action names the tool's manifest already uses: a spec action by that name would replace the scheduled read."""
RUNNER = re.compile(
    r"^(\{python\}|py|pythonw?|python\d+(\.\d+)?w?|node|nodejs|deno|bun|bunx|bash|sh|zsh|dash|ksh|fish|cmd|"
    r"powershell|powershell_ise|pwsh|wsl|perl|ruby|php|lua|osascript|wscript|cscript|java|rscript|"
    r"mshta|rundll32|regsvr32|busybox|"
    r"env|npx|npm|pnpm|yarn|uv|uvx|pipx|poetry|conda|sudo|start|call|xargs|nohup|nice|timeout|time)$")
"""Interpreters (any version or w suffix) and the launchers that start one: programs that run code they are handed."""
TAKES_A_TAP = re.compile(
    r"^(\{python\}|py|pythonw?|python\d+(\.\d+)?w?|node|nodejs|deno|bun|bash|sh|zsh|dash|ksh|fish|pwsh|"
    r"perl|ruby|php|lua|osascript|java|rscript)$")
"""The only programs that may take a tap's value: they hand every word after a literal file to that file. Launchers, Windows
shells, script hosts and batch files are not among them. Matched on `exe_name`."""
LITERAL_FILE = re.compile(r"^[^-/{}\s][^{}\s]*\.[A-Za-z0-9]+\Z")
"""A script file named as it is: has an extension, starts with no dash or slash, holds no placeholder."""
POSIX_FILE = re.compile(r"^/(?:[^/{}\s]+/)+[^-/{}\s][^/{}\s]*\.[A-Za-z0-9]+\Z")
"""The same by its absolute path on Linux or macOS, one folder at least: `/opt/frames/move.py`."""


EXEC_EXT = re.compile(r"\.(exe|cmd|bat|com|ps1|vbs|vbe|js|jse|wsf|wsh|msc|cpl|scr|pif)$")
"""Windows runs a program named with any of these (PATHEXT and kin): python.cmd is python."""


def program(word: str) -> str:
    """A command word's program name: its file name, lower-case, without an executable extension."""
    return EXEC_EXT.sub("", re.split(r"[\\/]", word)[-1].lower())


def exe_name(word: str) -> str:
    """The file name, lower-case, with only `.exe` taken off."""
    return re.sub(r"\.exe$", "", re.split(r"[\\/]", word)[-1].lower())


def takes_a_tap(word: str) -> bool:
    return bool(TAKES_A_TAP.match(exe_name(word)))


def script_file(runner: str, word: str) -> bool:
    """`word` is a literal script file for this runner, and no runner itself. A POSIX path counts only for a program that
    may take a tap's value."""
    literal = LITERAL_FILE.match(word) or (takes_a_tap(runner) and POSIX_FILE.match(word))
    return bool(literal) and not RUNNER.match(exe_name(word))


def runner_problem(argv: list[str]) -> str | None:
    """Why this argv could hand a tap's value to an interpreter as code, or None. THE RULE: an interpreter or launcher
    may only run a literal file, [runner, <file>, ...], with no flag before the file and no placeholder in its place;
    whatever comes after the file goes to the script. A placeholder may not be the program either. One rule rather
    than a list of dangerous flags: flags combine (-lc), abbreviate (-Comm) and grow subcommands (deno eval)."""
    if not argv:
        return None
    if PLACEHOLDER.search(argv[0]) and argv[0] != "{python}":
        return f"`{argv[0]}` makes a tap's value the program"
    if not RUNNER.match(program(argv[0])):
        return None
    if len(argv) < 2 or not script_file(argv[0], argv[1]):
        return f"`{argv[0]}` runs only a literal script file, named right after it"
    return None


def runs_a_script(argv: list[str]) -> bool:
    """[interpreter, literal file, ...]: the frame's own script, which checks whatever a tap sends it."""
    return len(argv) >= 2 and takes_a_tap(argv[0]) and runner_problem(argv) is None


def placeholder_outside_script(argv: list[str]) -> list[int]:
    """Where a placeholder sits in an argv that is not a script run by its interpreter. THE RULE: a placeholder goes
    only among the arguments after [interpreter, literal file]; any other program may run what it is handed (git -c,
    find -exec, and long flags too: rsync --rsh, git --upload-pack), so it takes none, flag or no flag."""
    if runs_a_script(argv):
        return []
    return [i for i, w in enumerate(argv) if i > 0 and PLACEHOLDER.search(w)]


def _obj(spec: dict, key: str) -> dict:
    """spec[key] when it is an object, else {} (its shape is `_structure`'s to refuse)."""
    v = spec.get(key)
    return v if isinstance(v, dict) else {}


def _p(code: str, at: str, message: str, remedy: str) -> dict[str, str]:
    return {"code": code, "at": at, "message": message, "remedy": remedy}


def _walk(node: Any, at: str = ""):
    """Every (path, key, value) under node, keys and string values alike."""
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{at}.{k}" if at else str(k)
            yield here, str(k), v
            yield from _walk(v, here)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            here = f"{at}[{i}]"
            yield here, None, v
            yield from _walk(v, here)


def _drawn(spec: dict) -> dict:
    """The spec without the commands it runs (data.from and every action's argv): those are passed to a program as
    words and never drawn, so "a<b" or "#fade" in one is an argument, not markup or a colour."""
    view = {k: v for k, v in spec.items() if k != "actions"}
    if isinstance(view.get("data"), dict):
        view["data"] = {k: v for k, v in view["data"].items() if k != "from"}
    return view


def _look(spec: dict) -> list[dict]:
    """Markup, pixel sizes and hex colours anywhere the page draws from, by key or by value."""
    out = []
    for at, key, value in _walk(_drawn(spec)):
        if key is not None and key.lower() in MARKUP_KEYS:
            out.append(_p("raw_markup", at, f"`{key}`: a spec carries no markup, CSS or script",
                          "remove it: the tool draws the page; name a layout and field kinds instead"))
        elif isinstance(value, str) and MARKUP.search(value):
            out.append(_p("raw_markup", at, f"{value[:40]!r} looks like markup, CSS or script",
                          "remove it: field values are drawn as text by the tool, never as HTML"))
        if key is not None and key.lower() in PIXEL_KEYS:
            out.append(_p("pixel_or_hex", at, f"`{key}`: sizes and colours are the tool's",
                          "remove it: the layout fits the canvas, and colours come from roles (a `lane` field is "
                          "his roster colour)"))
        elif isinstance(value, str) and PIXEL_OR_HEX.search(value):
            out.append(_p("pixel_or_hex", at, f"{value[:40]!r} is a size or a colour",
                          "remove it: the tool sizes to the canvas and colours by role"))
    return out


def _structure(spec: Any) -> list[dict]:
    if not isinstance(spec, dict):
        return [_p("bad_spec", "", "a spec is a JSON object", "write {name, data, layout, card, actions}")]
    out = []
    for k, must in TOP_KEYS.items():
        if must and k not in spec:
            out.append(_p("bad_spec", k, f"`{k}` is missing", f"add `{k}`"))
    for k in spec:
        if k not in TOP_KEYS and k.lower() not in MARKUP_KEYS and k.lower() not in PIXEL_KEYS:
            out.append(_p("bad_spec", k, f"`{k}` is not a spec key", f"the keys are {', '.join(TOP_KEYS)}"))
    if "name" in spec and not (isinstance(spec["name"], str) and NAME.match(spec["name"])):
        out.append(_p("bad_spec", "name", "the name is lower-case words joined by hyphens", "e.g. team-kanban"))
    data = spec.get("data")
    if "data" in spec:
        if not isinstance(data, dict):
            out.append(_p("bad_spec", "data", "`data` is an object", "{from: [argv...], every: \"10m\"}"))
        else:
            argv = data.get("from")
            if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
                out.append(_p("bad_spec", "data.from", "`from` is the data command as a list of words",
                              "e.g. [\"tasks-cli\", \"list\"]: never one shell string"))
            if not (isinstance(data.get("every"), str) and EVERY.match(data["every"])):
                out.append(_p("bad_spec", "data.every", "`every` is how often the data is read",
                              "a number and s, m or h: \"1m\", \"10m\", \"1h\""))
            elif every_seconds(data["every"]) < EVERY_MIN_S:
                # the server would raise it to a minute without a word, so the board would refresh less often than
                # its spec says; refused here instead, where the agent who wrote it can see why
                out.append(_p("every_too_short", "data.every",
                              f"`{data['every']}` is under a minute: the server runs a scheduled read at most once a "
                              "minute, whether or not anyone looks", "\"1m\" or longer"))
            filt = data.get("filter")
            if filt is not None and not (isinstance(filt, dict) and all(isinstance(v, list) for v in filt.values())):
                out.append(_p("bad_spec", "data.filter", "`filter` keeps items whose field is one of a list",
                              "e.g. {\"owner\": [\"kepler\", \"hadar\"]}"))
            if "items" in data and not isinstance(data["items"], str):
                out.append(_p("bad_spec", "data.items", "`items` names the list in the data's JSON",
                              "e.g. \"tasks\"; leave it out when the data is the list itself"))
    if "card" in spec and not (isinstance(spec["card"], dict) and spec["card"]):
        out.append(_p("bad_spec", "card", "`card` maps each field to its kind", "e.g. {\"title\": \"text\"}"))
    if "layout" in spec and not (isinstance(spec["layout"], dict) and isinstance(spec["layout"].get("kind"), str)):
        out.append(_p("bad_spec", "layout", "`layout` has a `kind`", f"one of {', '.join(LAYOUTS)}"))
    if "actions" in spec and not isinstance(spec["actions"], dict):
        out.append(_p("bad_spec", "actions", "`actions` maps a name to its argv", "{\"drag\": [\"{python}\", \"move.py\", \"--key\", \"{key}\"]}"))
    return out


def _fields(spec: dict) -> list[dict]:
    out = []
    card = _obj(spec, "card")
    for name, kind in card.items():
        if CLOCK_NAMES.match(str(name).lower()):
            out.append(_p("clock_field", f"card.{name}", f"`{name}` is a wall clock: it changes every read and "
                          "repaints the board for nothing", "drop it; show how old a thing is with an `age` field "
                          "from the date it happened"))
        if kind not in FIELD_KINDS and not (isinstance(kind, str) and (MARKUP.search(kind) or PIXEL_OR_HEX.search(kind))):
            out.append(_p("unknown_field_kind", f"card.{name}", f"`{kind}` is not a field kind the tool draws",
                          f"one of {', '.join(FIELD_KINDS)}; a new kind is added to the tool with its tests"))
    layout = _obj(spec, "layout")
    kind = layout.get("kind")
    if isinstance(kind, str) and kind not in LAYOUTS:
        out.append(_p("unknown_layout", "layout.kind", f"`{kind}` is not a layout the tool has",
                      f"one of {', '.join(LAYOUTS)}; a new one is added to the tool with its tests"))
    elif kind in LAYOUTS:
        for k in layout:
            if k != "kind" and k not in LAYOUTS[kind] and k.lower() not in MARKUP_KEYS | PIXEL_KEYS:
                out.append(_p("bad_spec", f"layout.{k}", f"a {kind} layout takes no `{k}`",
                              f"a {kind} takes {', '.join(LAYOUTS[kind]) or 'nothing more'}"))
    return out


def _actions(spec: dict) -> list[dict]:
    out = []
    actions = _obj(spec, "actions")
    card = _obj(spec, "card")
    layout = _obj(spec, "layout")
    kind = str(layout.get("kind"))
    # an unknown layout is its own problem (unknown_layout): its slots aren't held against the actions as well
    slots = LAYOUT_SLOTS[kind] if kind in LAYOUT_SLOTS else {s for v in LAYOUT_SLOTS.values() for s in v}
    declared = set(card) | {"key", "python"} | set(slots)          # {python} is the interpreter, filled by the app
    for name, argv in actions.items():
        # a name becomes a manifest key and the page's message, and is no longer in the look scan: it is checked here
        if not NAME.match(str(name)):
            out.append(_p("bad_spec", f"actions.{name}", "an action's name is lower-case words joined by hyphens",
                          "e.g. drag, mark-done"))
        elif name in RESERVED_ACTIONS:
            out.append(_p("bad_spec", f"actions.{name}", f"`{name}` is the tool's own action (the scheduled read)",
                          "name it something else"))
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            out.append(_p("bad_spec", f"actions.{name}", "an action is its command as a list of words",
                          "e.g. [\"{python}\", \"move.py\", \"--key\", \"{key}\"]: the frame's own script, which "
                          "checks the value and calls the tool"))
            continue
        why = runner_problem(argv)
        if why:
            out.append(_p("interpreter_file", f"actions.{name}[0]", f"{why}: a tap's value could be run as code",
                          "put the code in a file beside the app and run that file, e.g. [\"{python}\", "
                          "\"move.py\", \"--key\", \"{key}\"]; no launcher, no flag before the file"))
        elif placeholder_outside_script(argv):
            i = placeholder_outside_script(argv)[0]
            out.append(_p("placeholder_outside_script", f"actions.{name}[{i}]",
                          f"`{argv[0]}` is handed a tap's value: a program can run what it is handed (git -c, "
                          "find -exec, rsync --rsh)",
                          "run a script of the frame's own that checks the value and calls the tool: "
                          "[\"{python}\", \"move.py\", \"--key\", \"{key}\"]"))
        for i, word in enumerate(argv):
            found = PLACEHOLDER.findall(word)
            for ph in found:
                if ph not in declared:
                    out.append(_p("undeclared_placeholder", f"actions.{name}[{i}]",
                                  f"`{{{ph}}}` is not something a tap can send",
                                  f"a tap sends only {', '.join(sorted(declared))}: add `{ph}` to `card`, or drop it"))
            # a value is one argument, never spliced into one, so it can't add to a flag or a path the program reads
            if found and not (len(found) == 1 and word == "{" + found[0] + "}"):
                out.append(_p("placeholder_in_word", f"actions.{name}[{i}]",
                              f"`{word}` puts a tap's value inside a word",
                              "make each placeholder a whole argument: [\"--key\", \"{key}\"], not \"--key={key}\""))
    # the reorder: one action at most names {position}, so a drop in a card's own column has one action to run
    reorders = sorted(n for n, argv in actions.items()
                      if isinstance(argv, list) and any(w == "{position}" for w in argv if isinstance(w, str)))
    if len(reorders) > 1:
        out.append(_p("bad_spec", f"actions.{reorders[1]}", f"{len(reorders)} actions name {{position}}: "
                      f"{', '.join(reorders)}", "one action is the board's reorder; drop {position} from the others"))
    return out


def _key(spec: dict) -> list[dict]:
    """A since_column field follows a card by its key across reads; a list index moves when the list reorders."""
    data = _obj(spec, "data")
    key = data.get("key")
    if "key" in data and not (isinstance(key, str) and key):
        return [_p("bad_spec", "data.key", "`key` names the field that identifies each item",
                   "e.g. \"id\": a field that stays the same for an item across reads")]
    if key is None and "since_column" in _obj(spec, "card").values():
        return [_p("no_stable_key", "data.key", "a since_column field needs each item's key, and none is declared",
                   "add data.key naming a field that stays the same for an item across reads (an id), never its "
                   "place in the list")]
    return []


def items_of(spec: dict, data: Any) -> list | None:
    """The data's list of items, where the spec says it is; None when it isn't there."""
    where = _obj(spec, "data").get("items")
    found = data.get(where) if where and isinstance(data, dict) else (data if not where else None)
    return found if isinstance(found, list) else None


def _against(spec: dict, data: Any) -> list[dict]:
    items = items_of(spec, data)
    if items is None:
        where = _obj(spec, "data").get("items")
        return [_p("no_items", "data.items", f"the data has no list at `{where}`" if where else "the data is not a list",
                   "name the list with data.items, or print the list itself")]
    card = _obj(spec, "card")
    layout = _obj(spec, "layout")
    filt = _obj(spec, "data").get("filter")
    wanted = ([(f"card.{f}", f) for f in card if card[f] != "since_column"]
              + [(f"layout.{k}", v) for k, v in layout.items() if k in FIELD_KEYS and isinstance(v, str)]
              + [(f"data.filter.{k}", k) for k in (filt if isinstance(filt, dict) else {})]
              + [(f"layout.recent.{c}.field", r["field"]) for c, r in (layout.get("recent") or {}).items()
                 if isinstance(r, dict) and isinstance(r.get("field"), str)])
    out = []
    seen: set[str] = set()
    for at, field in wanted:
        if field in seen:                  # a field the card and the layout both name is one problem, not two
            continue
        seen.add(field)
        lacking = sum(1 for it in items if not (isinstance(it, dict) and field in it))
        if lacking:
            out.append(_p("missing_field", at, f"`{field}` is missing on {lacking} of {len(items)} items",
                          f"print `{field}` on every item, or drop it from the spec"))
    key = _obj(spec, "data").get("key")
    if isinstance(key, str) and key and key not in seen:
        values = [it.get(key) for it in items if isinstance(it, dict)]
        lacking = sum(1 for it in items if not (isinstance(it, dict) and key in it))
        if lacking:
            out.append(_p("missing_field", "data.key", f"`{key}` is missing on {lacking} of {len(items)} items",
                          f"print `{key}` on every item: it is how a card is followed across reads"))
        elif len({json_key(v) for v in values}) < len(values):
            out.append(_p("duplicate_key", "data.key", f"`{key}` repeats: two items share a key",
                          f"make `{key}` unique per item, or name another field"))
    return out


def json_key(v: Any) -> str:
    """A key value as the app compares it: a string as itself, anything else as its JSON."""
    import json
    return v if isinstance(v, str) else json.dumps(v)


def check(spec: Any, data: Any = None) -> list[dict]:
    """Every problem with `spec` (and, given the data its command printed, with the fields), in the order: structure,
    the look, layouts and fields, actions, the data. An empty list means the tool can build it."""
    out = _structure(spec)
    if not isinstance(spec, dict):
        return out
    out += _look(spec) + _fields(spec) + _actions(spec) + _key(spec)
    if data is not None:
        out += _against(spec, data)
    return out
