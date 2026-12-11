"""A lane gone deaf: briefs waiting for it and no watch to hear them. Its lead is told, and an idle pane gets one line.

Seen live: two workers sat with briefs unread for minutes, each having let its watch lapse, and nothing said
so until a lead went looking. A lane is DEAF when it has briefs pending, the oldest older than DEAF_S, and no live
watch. The alert loop tells its lead once per deaf episode; and when the lane's pane sits idle at its prompt with
nothing typed in its input box, the loop types ONE line into it through herdr: how many briefs wait, and the command
that re-arms the watch. Never the briefs themselves: they stay in their queue and the watch delivers them once, so
nothing arrives twice or outside the brief channel. A pane mid-turn is never typed into.

The input box is read the way scripts/herdr/pane-input.ps1 reads it (its Split-PaneInput, ported): Claude Code draws a
suggested next prompt after its prompt glyph in DIM text (SGR 2), which as plain text reads exactly like something a
person typed; only non-dim text is typed. The lead approved the nudge on that condition.
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any

DEAF_S = 120.0          # the oldest brief waiting this long, with no watch: the lane is deaf

PROMPT_GLYPHS = "❯›"
_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_SGR_ANY = re.compile(r"\x1b\[[0-9;]*m")


def split_pane_input(ansi: str) -> dict:
    """The input box in an ANSI screen (herdr pane read --ansi): the LAST line holding a prompt glyph, plus the wrapped
    lines under it up to the box's bottom border or a blank line. Every non-space character drawn dim (SGR 2) is
    suggestion; the rest is typed. found is False when the screen has no prompt line (the transcript screen, a shell)."""
    lines = re.split(r"\r?\n", ansi or "")
    at = -1
    for i in range(len(lines) - 1, -1, -1):
        plain = _SGR_ANY.sub("", lines[i])
        if re.match(rf"^\s*[{PROMPT_GLYPHS}]", plain):
            at = i
            break
    if at < 0:
        return {"found": False, "typed": "", "suggestion": ""}
    box = [lines[at]]
    for j in range(at + 1, len(lines)):
        plain = _SGR_ANY.sub("", lines[j]).strip()
        if not plain or re.match(r"^[─━-]", plain):
            break
        box.append(lines[j])
    typed: list[str] = []
    sugg: list[str] = []
    dim = seen_glyph = False
    glyph = next((c for c in _SGR_ANY.sub("", lines[at]) if c in PROMPT_GLYPHS), "")
    for line in box:
        if seen_glyph:
            typed.append("\n")
            sugg.append("\n")
        k = 0
        while k < len(line):
            if line[k] == "\x1b":
                m = _SGR.match(line, k)
                if m:
                    for code in m.group(1).split(";"):
                        if code in ("", "0", "22"):
                            dim = False
                        elif code == "2":
                            dim = True
                    k = m.end()
                    continue
            c = line[k]
            k += 1
            if not seen_glyph:
                if c in PROMPT_GLYPHS:
                    seen_glyph = True
                continue
            (sugg if dim else typed).append(c)

    def clean(s: str) -> str:
        return " ".join(part.strip() for part in s.replace("\xa0", " ").split("\n") if part.strip())
    return {"found": True, "typed": clean("".join(typed)), "suggestion": clean("".join(sugg)), "glyph": glyph}


def _epoch(at: Any) -> float | None:
    try:
        return _dt.datetime.fromisoformat(str(at)).timestamp()
    except (TypeError, ValueError):
        return None


def deaf_lanes(briefs: dict, watching: set, now: float, deaf_s: float = DEAF_S) -> dict[str, dict]:
    """{lane: {n, oldest}} for every lane with briefs pending, the oldest older than `deaf_s`, and no live watch.
    `briefs` is the server's lane_briefs ({lane: [{text, at}, ...]}); `oldest` is the oldest brief's epoch."""
    out: dict[str, dict] = {}
    for lane, pending in (briefs or {}).items():
        if not pending or lane in watching:
            continue
        times = [t for t in (_epoch(b.get("at")) for b in pending if isinstance(b, dict)) if t is not None]
        if times and now - min(times) >= deaf_s:
            out[lane] = {"n": len(pending), "oldest": min(times)}
    return out


RUNNING_STATES = ("working", "idle", "blocked")


def brief_reader(lane: str, watching: set, agent_row: dict | None, panes: dict | None, panes_age: float | None,
                 fresh_s: float) -> str:
    """Who will read a brief to `lane`, said plainly on the brief's reply, so a brief to a lane nobody runs on can't
    read as delivered; the lane is never started for it. PURE.

    `listening`: a watch is open on it now. `running`: no watch, but the agent-state file has its pane up, so it hears
    the brief at its next watch. `none`: the state file has its pane down, or, when that file doesn't name the lane,
    herdr's live pane list (read within `fresh_s`) has no agent pane for it. `unknown`: neither source can say."""
    if lane in watching:
        return "listening"
    state = (agent_row or {}).get("state")
    if state in RUNNING_STATES:
        return "running"
    if state == "off":
        return "none"
    if panes_age is not None and panes_age <= fresh_s:
        return "running" if (panes or {}).get(lane) else "none"
    return "unknown"


def no_agent_reply(lane: str) -> dict:
    """The brief reply's error part for a lane nobody runs on: the brief is kept for the next agent there."""
    return {"error": (f"no agent is running on {lane}: nobody reads this brief until one starts there. It is kept, "
                      f"and the next agent on {lane} gets it at its first watch."),
            "code": "no_agent",
            "remedy": (f"start an agent on {lane}, or brief a lane that is running; `command-bridge status` "
                       f"lists the lanes and `watching_lanes`")}


class Tracker:
    """Which deaf episodes were told and nudged. An episode is a lane and its oldest waiting brief: a new oldest brief
    after the lane heard the last ones is a new episode. Episodes of lanes no longer deaf are forgotten."""

    def __init__(self) -> None:
        self.told: set[tuple[str, float]] = set()
        self.nudged: set[tuple[str, float]] = set()

    def forget(self, deaf: dict) -> None:
        live = {(lane, d["oldest"]) for lane, d in deaf.items()}
        self.told &= live
        self.nudged &= live


def _human(s: float) -> str:
    s = int(max(0, s))
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h{(s % 3600) // 60:02d}m"


def alerts(tracker: Tracker, deaf: dict, lead_of: Any, now: float, panes: dict | None = None) -> list[dict]:
    """A `lane_deaf` alert for each newly deaf lane that has a lead (`lead_of(lane)`), once per episode, in the
    liaison alerts' shape. A lane with no lead gets none (the nudge is its only help)."""
    out = []
    for lane, d in sorted(deaf.items()):
        key = (lane, d["oldest"])
        lead = lead_of(lane)
        if key in tracker.told or not lead:
            continue
        tracker.told.add(key)
        dur = _human(now - d["oldest"])
        pane = (panes or {}).get(lane) or ""
        out.append({"kind": "lane_deaf", "lane": lane, "lead": lead, "state": "deaf", "since": d["oldest"], "_since": d["oldest"],
                    "for_s": round(now - d["oldest"]), "briefs": d["n"], **({"pane": pane} if pane else {}),
                    "text": f"deaf: {lane}, {d['n']} brief(s) unread for {dur}",
                    "next": (f"{lane} has had no watch for {dur} with {d['n']} brief(s) waiting: it isn't hearing you. "
                             f"Command Bridge types a one-line nudge into its pane if it sits idle at its prompt; "
                             f"otherwise read its screen (`herdr pane read {pane or '<its pane>'} --source recent "
                             f"--lines 30`) and get it to re-arm `command-bridge watch --lane {lane} --context "
                             f"--background`."), "wake": True})
    return out


def nudge_line(lane: str, n: int, oldest: float) -> str:
    """The one line typed into a deaf lane's pane: how many briefs wait since when, and the command that hears them."""
    at = _dt.datetime.fromtimestamp(oldest).strftime("%H:%M")
    return (f"[from command-bridge] {n} brief(s) waiting for you since {at}; your watch is not running. Re-arm it: "
            f"command-bridge watch --lane {lane} --context --background")


def may_nudge(agent_state: str | None, box: dict) -> bool:
    """Only a pane idle at its prompt with NOTHING typed in its box: never a turn running, never the transcript screen
    (no prompt line, where a typed line silently drops), never over anything typed. A dim suggestion is not typing.
    Never a Codex pane (its › prompt): its relay holds the lane's watch and types briefs in itself."""
    return (agent_state == "idle" and bool(box.get("found")) and not box.get("typed")
            and box.get("glyph") != "›")
