"""A watch's result as plain lines (spec 072): what `watch` prints unless it is asked for `--json`.

A watch marks what it prints as read, so whatever a reader misses in it is gone. One long JSON line is
easy to read in part: a one-liner that prints only `turns` acks the briefs unread. So every
item gets a line of its own, and NOTHING IS LEFT OUT except an empty list. A field this module has never heard of is
printed by name, and so is a false or a null: `listening: false` and `user_speaking: null` are news, and the routine
values are already dropped before this runs (`cli._slim_watch`).

ONLY THIS MODULE STARTS A LINE. `HIM` at the start of a line means he said it, and a brief is another agent's text: a
line break inside any text continues with `CONT`, so no text can add a line that reads as his words."""
import json
import time
from typing import Any

CONT = "  | "      # the next line of the text above it
MORE = "    "      # a field of the item above it
RUNNING = "watch running"
ITEMS = {"turns": "HIM", "context": "BRIEF", "alerts": "ALERT", "expired": "NEVER HEARD", "played": "PLAYED",
         "not_heard": "NOT HEARD YET"}
NAMED = {"turns": ("id", "at"), "context": ("id", "at"), "alerts": ("kind", "lane"), "expired": ("clip",),
         "played": ("clip", "played_at"), "not_heard": ("clip", "where")}
"""What an item's line opens with, bare, in this order. Every other field of it is printed with its name."""


def _flat(value: Any) -> str:
    """A value on one line, whatever it holds."""
    return " ".join((value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)).splitlines())


def _text(value: Any) -> str:
    return ("\n" + CONT).join(str(value).splitlines())


def _empty(value: Any) -> bool:
    return isinstance(value, (list, dict, str)) and not value


def _balanced(text: str) -> bool:
    """Whether every bracket in it opens before it closes, so the bracket that ends an item's head is findable."""
    depth = 0
    for char in text:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return False
    return depth == 0


def _clock(epoch: Any) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(epoch)))
    except (TypeError, ValueError, OverflowError, OSError):
        return _flat(epoch)


def _item(kind: str, item: Any) -> str:
    if not isinstance(item, dict):
        return f"{ITEMS[kind]}: {_text(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))}"
    head, short, long = [ITEMS[kind]], [], []
    for key in NAMED[kind]:
        if item.get(key) is not None:
            head.append(_clock(item[key]) if key == "played_at" else _flat(item[key]))
    if item.get("cut"):
        head.append("CUT")
    elif kind == "played":
        head.append("to the end")
    for key, value in item.items():
        if key == "text" or _empty(value) or (key in NAMED[kind] and value is not None):
            continue
        inline = not isinstance(value, (list, dict)) and len(str(value)) <= 80 and _balanced(_flat(value))
        (short if inline else long).append(f"{key}: {_flat(value)}")
    line = " ".join(head) + (f" ({', '.join(short)})" if short else "")
    if not _empty(item.get("text", "")):
        line += ": " + _text(item["text"])
    return "\n".join([line, *(MORE + field for field in long)])


def render(result: dict[str, Any]) -> str:
    out = ["watch: " + _flat(result.get("reason") or result.get("code") or "no reason given")]
    if "finished" in result:
        out[0] += f" · finished: {_flat(result['finished'])}"
    if "cursor" in result:
        out[0] += f" · cursor: {_flat(result['cursor'])}"
    if "now" in result:
        out[0] += f" · now: {_flat(result['now'])}"
    for kind in ITEMS:
        value = result.get(kind)
        if isinstance(value, list):
            out += [_item(kind, item) for item in value]
    for key, value in result.items():
        if key in ("reason", "finished", "cursor", "now") or _empty(value) or (key in ITEMS and isinstance(value, list)):
            continue
        out.append(f"{key}: " + (_text(value) if isinstance(value, str) else _flat(value)))
    return "\n".join(out)


def running(lane: str | None) -> str:
    """The first line of a BACKGROUND watch's output file, there from the start. An empty file read as "nothing for me";
    this says the watch hasn't returned, and that a file ending here never did."""
    return (f"{RUNNING}{f' on lane {_flat(lane)}' if lane else ''} since {time.strftime('%H:%M:%S')}: no result yet "
            "unless a line starting `watch:` follows")


def read_back(text: str) -> dict[str, Any] | None:
    """`reason`, and the `turns` and `context` a printed result carried, for a script that audits output files. None when
    the text holds no result."""
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if line.startswith("watch: ")), None)
    if start is None:
        return None
    out: dict[str, Any] = {"reason": lines[start][len("watch: "):].split(" · ")[0], "turns": [], "context": []}
    item: dict[str, Any] | None = None
    for line in lines[start + 1:]:
        if line.startswith(CONT) and item is not None:
            item["text"] += "\n" + line[len(CONT):]
            continue
        kind = next((k for k in ("turns", "context") if line.startswith((ITEMS[k] + " ", ITEMS[k] + ":"))), None)
        if kind is None:
            item = None if not line.startswith(MORE) else item
            continue
        head, _, body = line.partition(": ") if " (" not in line.partition(": ")[0] else _split_named(line)
        words = head.split(" (")[0].split()[1:]
        item = {"text": body.rstrip("\r")}
        if kind == "turns" and words and words[0].isdigit():
            item["id"] = int(words[0])
        if words:
            item["at"] = words[-1]
        out[kind].append(item)
    return out


def _split_named(line: str) -> tuple[str, str, str]:
    """An item's line whose head holds `(name: value, …)`: its text starts after the bracket that closes the head."""
    depth = 0
    for i, char in enumerate(line):
        depth += (char == "(") - (char == ")")
        if char == ")" and depth == 0:
            return line[:i + 1], ": ", line[i + 1:].removeprefix(": ")
    return line, "", ""
