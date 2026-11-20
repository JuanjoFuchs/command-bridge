"""Spec 058: the lead's watch is told when a worker under it stops, stalls or is done.

JJ, 2026-10-16 11:37: *"I think we need a deterministic, tool based way for doing this, so that you
don't have to remember to check ... especially when I am idle, after ruling on something."* · 11:42,
of dexter: *"It should show idle and it says API error connection loss mid response. So it might need
some nudging."*

PURE except for nothing: the server gathers the inputs (each worker's state from the agent-state
file, its pane id, its file activity, a pane's last lines) and calls `evaluate` with a clock. Each
alert fires ONCE per episode — a lane's stretch in one state, or one unbroken sighting of an API error
— and the tool decides nothing about what to do with it. DUMB like the rest of the tool: thresholds
over timestamps and a regex. Whether a worker is working, idle or blocked is not decided here: it
arrives as the agent-state file's word (`agent_state.py`), and no word means no episode.
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any

from . import config
from . import liaison as liaison_mod

_STALL_RE = re.compile(config.STALL_BANNER)   # anchored: Claude Code's banner only, never words that quote it

KINDS = ("worker_idle", "teardown_ready", "worker_blocked", "worker_stalled", "lane_hung")

WAKE_KINDS = ("worker_blocked", "worker_stalled", "lane_hung")
"""The kinds that end a lead's watch on their own (2026-11-11). A hung worker is news now — JJ's standing
rule is *"whenever something's hung for a long time, I should know"* — while an idle or finished one can
wait for the lead's next real wake: one lead had 662 wakes in 7 days that only re-armed its watch, about
29% of its tokens. The other kinds still queue and ride back in `alerts` on whatever exit comes next."""

EPISODE_STATES = ("working", "idle", "blocked")
"""The agent-state words (in `/fleet/state`'s vocabulary) an episode is about. `off`, `unknown` and
an unavailable file are no state: nothing fires for a lane nobody can see."""


def find_api_error(text: str | None, tail: int = config.STALL_TAIL_LINES) -> str | None:
    """The API / connection error line among a pane's last `tail` non-blank-trailing lines, or None.
    An error above that window was followed by more output, so the agent carried on."""
    if not text:
        return None
    lines = [ln.rstrip() for ln in str(text).splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    for ln in reversed(lines[-tail:]):
        if _STALL_RE.search(ln):
            return " ".join(ln.split())[:200]
    return None


def uncommitted(act: Any) -> int | None:
    """How many files this worker edited or wrote are still uncommitted in their repo (KD4); None when
    its activity carries no file list."""
    files = act.get("files") if isinstance(act, dict) else None
    if not isinstance(files, dict):
        return None
    return sum(1 for f in files.values()
               if isinstance(f, dict) and f.get("in_repo") and f.get("dirty")
               and (f.get("edit") or f.get("write")))


def resume_verdict(lines: int | None, written: float | None, session_start: float | None,
                   path: str = "") -> dict:
    """The teardown gate on a worker's resume point (`_status.md`), as herdr-grid `-Remove` applies it: missing, over
    RESUME_MAX_LINES, or last written before the lane's current session began. `lines` None means no file. PURE."""
    out: dict[str, Any] = {"ok": False, "path": path}
    if lines is None:
        return {**out, "problem": "missing", "why": "no resume point"}
    out["lines"] = lines
    if lines > config.RESUME_MAX_LINES:
        return {**out, "problem": "too_long",
                "why": f"resume point {lines} lines, over {config.RESUME_MAX_LINES}"}
    if written is not None and session_start is not None and written < session_start:
        return {**out, "problem": "stale",
                "why": f"resume point not rewritten this session (last {_dt.datetime.fromtimestamp(written):%m-%d %H:%M})"}
    return {**out, "ok": True, "problem": None, "why": "resume point ok"}


def _resume_ask(lane: str, lead: str, resume: Any) -> str:
    """What the lead does about a failing resume point before a teardown: herdr-grid `-Remove` refuses until it is fixed."""
    if not isinstance(resume, dict) or resume.get("ok"):
        return ""
    return (f" Its {resume.get('why')}, and -Remove refuses it until fixed: `command-bridge brief --lane {lane} \"[from "
            f"{lead}] rewrite your _status.md: at most {config.RESUME_MAX_LINES} lines, only what nothing else can "
            f"answer, before a teardown\"`.")


def human(seconds: float) -> str:
    s = int(max(0.0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def _iso(epoch: float) -> str:
    return _dt.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


class Tracker:
    """When each worker entered its current state, which stall is on its screen, and which episodes
    have already been reported. In memory (KD5): a restart starts every episode at the restart, unless a
    graceful restart is carrying a pending alert, whose take has to find its episode here."""

    def __init__(self) -> None:
        self.episodes: dict[str, tuple[str, float]] = {}
        self.stalls: dict[str, tuple[float, str]] = {}
        # the hang alarm, every lane with a lead (workers and leads): its last progress while it reads working
        self.hangs: dict[str, float] = {}
        self.fired: set[tuple[str, str, float]] = set()

    def observe(self, lane: str, state: str | None, error: str | None, now: float,
                error_since: float | None = None) -> None:
        """`error_since`: when the stall began, if the reader knows (its log's last write before the screen read
        that found it; screens are read only when they can matter, so a sighting can come after the error did)."""
        prev = self.episodes.get(lane)
        if state is None:
            self.episodes.pop(lane, None)
        elif prev is None or prev[0] != state:
            self.episodes[lane] = (state, now)
        if error:
            if lane not in self.stalls:
                self.stalls[lane] = (min(now, error_since) if error_since else now, error)
            else:
                self.stalls[lane] = (self.stalls[lane][0], error)
        else:
            self.stalls.pop(lane, None)

    def forget(self, keep: set[str]) -> None:
        for lane in [ln for ln in self.episodes if ln not in keep]:
            self.episodes.pop(lane, None)
        for lane in [ln for ln in self.stalls if ln not in keep]:
            self.stalls.pop(lane, None)
        live = {(ln, since) for ln, (_s, since) in self.episodes.items()}
        live |= {(ln, since) for ln, (since, _e) in self.stalls.items()}
        live |= {(ln, since) for ln, since in self.hangs.items()}
        self.fired = {k for k in self.fired if (k[0], k[2]) in live}

    def current(self, alert: dict) -> bool:
        """Is the episode this alert reports still going on? (FR5: a stale one is dropped at take.)"""
        lane, kind, since = alert.get("lane"), alert.get("kind"), alert.get("_since")
        if kind == "lane_hung":
            return self.hangs.get(str(lane)) == since
        if kind == "worker_stalled":
            st = self.stalls.get(str(lane))
            return st is not None and st[0] == since
        ep = self.episodes.get(str(lane))
        want = "blocked" if kind == "worker_blocked" else "idle"
        return ep is not None and ep[0] == want and ep[1] == since


def _alert(kind: str, lane: str, lead: str, state: str, since: float, now: float,
           pane: str | None, **extra: Any) -> dict:
    dur = human(now - since)
    pane_ref = pane or "<its pane>"
    if kind == "lane_hung":
        jobs = extra.get("jobs") or 0
        text = f"hung: {lane}, working with no progress for {dur}" + (f", {jobs} job(s) running" if jobs else "")
        nxt = (f"{lane} reads working but its session log hasn't grown for {dur}"
               + (" (a background job of its own is still running)" if jobs else "") + ". Read its screen "
               f"(`herdr pane read {pane_ref} --source recent --lines 30`). Mid-call: wait for the call or "
               f"interrupt it; a stalled reply: nudge it, `herdr agent prompt {pane_ref} \"continue\"`. "
               f"Tell him if it doesn't recover.")
    elif kind == "worker_stalled":
        text = f"stalled: {lane}, {extra.get('error')}, {dur}"
        nxt = (f"{lane} has sat on an API / connection error for {dur} and is not retrying. Check its "
               f"screen (`herdr pane read {pane_ref} --source recent --lines 30`), then nudge it: "
               f"`herdr agent prompt {pane_ref} \"continue\"` (or type and ctrl+enter if it is "
               f"busy). Tell him only if it does not recover.")
    elif kind == "worker_blocked":
        text = f"blocked: {lane}, at a prompt in its terminal, {dur}"
        nxt = (f"{lane} has been stopped at a prompt for {dur}. Read what it is asking "
               f"(`herdr pane read {pane_ref} --source visible`). If you can answer it, do (brief it, "
               f"or keys through herdr); if only he can, put the ask on your board and bring it to "
               f"him with the agent's exact question.")
    elif kind == "teardown_ready":
        resume = extra.get("resume")
        text = f"teardown ready: {lane}, idle {dur}, nothing uncommitted" + (
            f", {resume.get('why')}" if isinstance(resume, dict) else "")
        nxt = (f"{lane} has been idle {dur} and everything it edited is committed. If its asks on "
               f"your board are done, it can be torn down; otherwise give it the next "
               f"one by `brief --lane {lane}`." + _resume_ask(lane, lead, resume))
    else:
        n = extra.get("uncommitted")
        resume = extra.get("resume")
        text = f"idle: {lane}, {dur}" + (f", {n} uncommitted" if n else "") + (
            f", {resume.get('why')}" if isinstance(resume, dict) else "")
        nxt = (f"{lane} has been idle {dur}. Find out what it needs: `command-bridge brief --lane "
               f"{lane} \"[from {lead}] status? what do you need, and from whom?\"`, or read its "
               f"screen (`herdr pane read {pane_ref} --source recent`). Waiting on him: put it on the "
               f"board. Waiting on you: answer it. Done but uncommitted: have it commit."
               + _resume_ask(lane, lead, resume))
    return {"kind": kind, "lane": lane, "lead": lead, "state": state,
            "for_s": int(max(0.0, now - since)), "since": _iso(since),
            **({"pane": pane} if pane else {}), **extra, "text": text, "next": nxt,
            "_since": since}


def _alert_lead(liaisons: dict, teams: dict | None, lane: str, lanes: list) -> str | None:
    """Who hears that `lane` stopped: its team lead, the nearest one up that still has a lane, else the
    liaison that speaks for it. JJ, 2026-10-22 09:21: *"you talk to Phoenix and Phoenix talks to its
    team"* — so atlas's alert is phoenix's to act on, not magnus's. A team lead with no lane would never
    take the alert, so it passes up instead of being dropped."""
    parent = liaison_mod.team_parents(teams)
    node, seen = lane, {lane}
    while node in parent and parent[node] not in seen:
        node = parent[node]
        seen.add(node)
        if node in lanes:
            return node
    return liaison_mod.liaison_for(liaisons, lane, teams)


def _hangs(tracker: Tracker, liaisons: dict, lanes: list, inputs: dict, now: float, hang_s: float,
           hang_job_s: float, teams: dict | None) -> list[dict]:
    """THE HANG ALARM (JJ, 2026-11-13 17:09-17:10, via magnus: a no-progress alarm, "That's for the backlog. For
    Command Bridge."). Every lane with someone above it, leads included: one the agent-state file calls working
    whose session log and sub-agents' logs (`progress`, their newest write) haven't grown for `hang_s`, or
    `hang_job_s` while a background job of its own runs, is reported once per silence. A worker's goes to its team
    lead, a lead's up its team tree to the liaison; the liaison itself has nobody above it here."""
    out: list[dict] = []
    for lane in lanes:
        inp = inputs.get(lane) or {}
        progress = inp.get("progress")
        lead = _alert_lead(liaisons, teams, lane, lanes)
        if inp.get("state") != "working" or not isinstance(progress, (int, float)) or not lead or lead == lane:
            tracker.hangs.pop(lane, None)
            continue
        tracker.hangs[lane] = float(progress)
        jobs = int(inp.get("jobs") or 0)
        key = (lane, "lane_hung", float(progress))
        if now - progress >= (hang_job_s if jobs else hang_s) and key not in tracker.fired:
            tracker.fired.add(key)
            out.append(_alert("lane_hung", lane, lead, "working", float(progress), now, inp.get("pane") or None,
                              jobs=jobs))
    for lane in [ln for ln in tracker.hangs if ln not in lanes]:
        tracker.hangs.pop(lane, None)
    return out


def evaluate(tracker: Tracker, liaisons: dict, lanes: list, inputs: dict, now: float,
             idle_s: float, blocked_s: float, stall_s: float, teams: dict | None = None,
             hang_s: float | None = None, hang_job_s: float | None = None) -> list[dict]:
    """One check (FR1-FR3): update the tracker from `inputs` ({lane: {state, activity, pane, error, progress,
    jobs}}, `state` the agent-state file's word for the lane or None) and return the alerts newly due, each
    naming its `lead`. Workers only, but for the hang alarm (`_hangs`, every lane with a lead, run when `hang_s`
    is given); nothing when the liaison map is empty."""
    out: list[dict] = []
    if not liaisons:
        tracker.hangs.clear()
        tracker.forget(set())
        return out
    if hang_s is not None:
        out += _hangs(tracker, liaisons, lanes, inputs, now, hang_s,
                      hang_s if hang_job_s is None else hang_job_s, teams)
    workers = [ln for ln in lanes if ln not in liaisons]
    for lane in workers:
        lead = _alert_lead(liaisons, teams, lane, lanes)
        if not lead:
            continue
        inp = inputs.get(lane) or {}
        act = inp.get("activity")
        state = inp.get("state") if inp.get("state") in EPISODE_STATES else None
        tracker.observe(lane, state, inp.get("error"), now, inp.get("error_since"))
        pane = inp.get("pane") or None
        stall = tracker.stalls.get(lane)
        if stall is not None:
            since, err = stall
            key = (lane, "worker_stalled", since)
            if now - since >= stall_s and key not in tracker.fired:
                tracker.fired.add(key)
                out.append(_alert("worker_stalled", lane, lead, state or "unknown", since, now, pane,
                                  error=err))
        ep = tracker.episodes.get(lane)
        if ep is None:
            continue
        st, since = ep
        if st == "blocked" and now - since >= blocked_s:
            key = (lane, "worker_blocked", since)
            if key not in tracker.fired:
                tracker.fired.add(key)
                out.append(_alert("worker_blocked", lane, lead, st, since, now, pane))
        elif st == "idle" and now - since >= idle_s and stall is None:
            n = uncommitted(act)
            kind = "teardown_ready" if n == 0 else "worker_idle"
            if (lane, "teardown_ready", since) in tracker.fired:
                continue
            if kind == "worker_idle" and (lane, "worker_idle", since) in tracker.fired:
                continue
            tracker.fired.add((lane, kind, since))
            out.append(_alert(kind, lane, lead, st, since, now, pane,
                              **({"uncommitted": n} if n is not None else {}),
                              **({"resume": inp["resume"]} if isinstance(inp.get("resume"), dict) else {})))
    tracker.forget(set(workers))
    return out


def hand_up(queues: dict, gone: str, liaisons: dict, teams: dict | None, lanes: list,
            now: float) -> dict:
    """The alert queues once lane `gone` is removed (mizar's gap on 2e1f37d, 2026-11-13): `gone`'s own
    queue is re-addressed to whoever hears each worker NOW — the maps passed are the ones after the
    removal, so it matches the next alert's lead — re-signed for that lead and appended behind what is
    there, capped. Alerts ABOUT `gone` are dropped everywhere: nobody needs to hear that a lane he just
    tore down went idle. With liaison mode off — `gone` was the last liaison — EVERY queue goes, a team
    lead's included: nobody is a lead any more, and a blocked alert left queued still counted as urgent
    (mizar, 2026-11-13, on 50f0cf4). PURE."""
    if not liaisons:
        return {}
    out = {lead: [a for a in q if a.get("lane") != gone] for lead, q in queues.items() if lead != gone}
    for a in queues.get(gone) or []:
        lane = str(a.get("lane"))
        if lane == gone:
            continue
        lead = _alert_lead(liaisons, teams, lane, lanes)
        if not lead or lead == lane:
            continue
        since = a.get("_since")
        extra = {k: a[k] for k in ("uncommitted", "error", "jobs", "resume") if k in a}
        moved = (_alert(str(a.get("kind")), lane, lead, str(a.get("state")), float(since), now,
                        a.get("pane"), **extra)
                 if isinstance(since, (int, float)) else {**a, "lead": lead})
        q = out.setdefault(lead, [])
        q.append(moved)
        del q[:-config.LIAISON_ALERTS_MAX]
    return {lead: q for lead, q in out.items() if q}


def public(alert: dict) -> dict:
    """The alert as the lead receives it (the private episode key removed)."""
    return {k: v for k, v in alert.items() if not k.startswith("_")}
