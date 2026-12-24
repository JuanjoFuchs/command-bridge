"""Spec 058: the lead's watch is told when a worker under it stops, stalls or is done.

JJ: *"I think we need a deterministic, tool based way for doing this, so that you
don't have to remember to check ... especially when I am idle, after ruling on something."* · 11:42,
of dexter: *"It should show idle and it says API error connection loss mid response. So it might need
some nudging."*

PURE except for nothing: the server gathers the inputs (each worker's state from the agent-state
file, its pane id, its file activity, a pane's last lines) and calls `evaluate` with a clock. Each
alert fires ONCE per episode — a lane's stretch in one state, or one unbroken sighting of an API error
— and the tool decides nothing about what to do with it. DUMB like the rest of the tool: thresholds
over timestamps and a regex. Whether a worker is working, idle or blocked is not decided here: it
arrives as the agent-state file's word (TNI spec 002 FR11), and no word means no episode.
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any

from . import config
from . import liaison as liaison_mod

_STALL_RE = re.compile(config.STALL_BANNER)   # anchored: Claude Code's banner only, never words that quote it

KINDS = ("worker_idle", "teardown_ready", "worker_blocked", "worker_stalled", "lane_hung", "companion_down",
         "frame_edited", "engine_degraded", "asr_stalled", "clips_waiting", "fleet_digest", "lane_deaf", "bring_next",
         "heartbeat")

WAKE_KINDS = ("worker_blocked", "worker_stalled", "lane_hung", "companion_down", "frame_edited", "engine_degraded",
              "asr_stalled", "clips_waiting", "lane_deaf", "bring_next", "heartbeat")
"""`bring_next` is made by a lead's own watch, never queued: he is present and quiet after its clip and something is
still owed to him, so the lead brings the oldest open item instead of leaving him hanging."""

SNAPSHOT_KINDS = ("fleet_digest", "heartbeat")
"""A dated picture of the fleet, never stale, and only the newest of each is kept for a lead."""

OWN_LANE_KINDS = ("frame_edited", "clips_waiting")
"""News FOR the lane it names, not about a worker for its lead: his edit of the lane's frame, and the lane's own clips
waiting for him. Every watch takes it, it outlives liaison mode and a lead's removal, and it is a fact, never stale."""
"""The kinds that end a lead's watch on their own (2026-11-11). A hung worker is news now — JJ's standing
rule is *"whenever something's hung for a long time, I should know"* — while an idle or finished one can
wait for the lead's next real wake: one lead had 662 wakes in 7 days that only re-armed its watch, about
29% of its tokens. The other kinds still queue and ride back in `alerts` on whatever exit comes next."""

def wakes(alert: Any) -> bool:
    """Does this alert end a lead's watch on its own? Its kind (WAKE_KINDS), or a fleet digest (spec 068) that carries a
    new or re-nagged flag, which the digest decides and marks `wake`; a quiet digest rides the next exit."""
    if not isinstance(alert, dict):
        return False
    return alert.get("kind") in WAKE_KINDS or (alert.get("kind") == "fleet_digest" and bool(alert.get("wake")))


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
    """How many files this worker edited or wrote still hold its own uncommitted lines (KD4); None when its activity
    carries no file list. A file's `own_dirty` (fleet: whether a line this session wrote is still among the file's
    uncommitted additions) decides when present: a shared note dirtied only by others is not this worker's work, and
    counting it held agents that edit shared project notes at several "uncommitted" with none of their lines left.
    Without it (an older fleet, or a file whose lines were all too short to know) the file counts when dirty."""
    files = act.get("files") if isinstance(act, dict) else None
    if not isinstance(files, dict):
        return None
    return sum(1 for f in files.values()
               if isinstance(f, dict) and f.get("in_repo") and f.get("dirty")
               and (f.get("edit") or f.get("write"))
               and f.get("own_dirty", True))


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
    """An epoch as local ISO time, never raising: Windows' local-time conversion refuses an epoch near or before
    1970 (OSError 22), and an alert's `since` is display text, never worth losing the alert, or the loop, over. Such
    an epoch is written in UTC instead; one no clock can show (out of range, not a number) as the number itself."""
    try:
        return _dt.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        try:
            return _dt.datetime.fromtimestamp(epoch, tz=_dt.timezone.utc).isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            return str(epoch)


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
        # deaf lanes (deaf.py) as of the last alert pass: (lane, oldest brief's epoch); set by the server's deaf check
        self.deaf: set[tuple[str, float]] = set()
        # each found background job's CPU, per pid of its tree, over time: (lane, job key) -> [(at, {pid: cpu_s})]
        self.job_cpu: dict[tuple[str, str], list[tuple[float, dict[int, float]]]] = {}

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
        if kind in OWN_LANE_KINDS or kind in SNAPSHOT_KINDS:   # a fact, not an episode; a digest is a dated snapshot
            return True
        if kind == "companion_down":           # until it answers, or a pause or a restart forgives it
            from . import companion
            ex, b = companion.STATE.get("exit") or {}, companion.STATE.get("behind") or {}
            return companion.STATE.get("gave_up") == since or ex.get("at") == since or b.get("since") == since
        if kind == "lane_hung":
            return self.hangs.get(str(lane)) == since
        if kind == "lane_deaf":                # until the lane hears its briefs (its watch takes them)
            return (str(lane), since) in self.deaf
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
        idle = extra.get("job_cpu_s")
        text = (f"hung: {lane}, working with no progress for {dur}" + (f", {jobs} job(s) running" if jobs else "")
                + (f", using {idle:g} CPU s between them" if idle is not None else ""))
        nxt = (f"{lane} reads working but its session log hasn't grown for {dur}"
               + (" (a background job of its own is still running)" if jobs and idle is None else "")
               + (f" and its background job(s) used {idle:g} CPU seconds in that time: waiting, not working"
                  if idle is not None else "") + ". Read its screen "
               f"(`herdr pane read {pane_ref} --source recent --lines 30`). Mid-call: wait for the call or "
               f"interrupt it; a stalled reply: nudge it, `herdr agent prompt {pane_ref} \"continue\"`. "
               f"Tell him if it doesn't recover.")
    elif kind == "companion_down" and extra.get("behind"):
        # UP, NOT CAUGHT UP (companion.py): it answers, from its file reader's view, while its gatherer side catches up
        text = f"companion not caught up: {extra.get('seq')} of {extra.get('target')}, for {dur}"
        nxt = ("Tokens Not Included answers, but its gatherer side hasn't caught up on the gatherer's stream "
               f"({extra.get('seq')} of {extra.get('target')} events, for {dur}); it serves its file reader's view meanwhile. "
               "Read its /follow; if the seq isn't moving, the gatherer is stalled: check tni-agents.log. "
               "Tell him if it doesn't catch up.")
    elif kind == "companion_down" and extra.get("code") is not None:
        # A START THAT SAYS NO (companion.py): its own words, at once
        code, said = extra.get("code"), extra.get("said") or "(it printed nothing on stderr)"
        if extra.get("refused"):
            text = f"companion refused to start (exit {code}), {dur} ago: {said}"
            nxt = ("The serve's companion (COMMAND_BRIDGE_COMPANION_CMD, Tokens Not Included) refused to start and it "
                   "won't be retried, since a refusal doesn't fix itself. Do what it says (a build older than its source: "
                   "`npm run build` in that checkout), then `command-bridge companion pause` and `resume` to start it "
                   "again. Tell him if it won't come up.")
        else:
            text = f"companion start failed (exit {code}), {dur} ago: {said}"
            nxt = ("The serve's companion (COMMAND_BRIDGE_COMPANION_CMD, Tokens Not Included) exited with an error. It "
                   f"is tried again every {int(config.COMPANION_RESTART_S)} s and given up after a few with no answer; "
                   "if what it said won't clear by itself, fix it, then `command-bridge companion pause` and `resume`. "
                   "Tell him if it won't come up.")
    elif kind == "companion_down":
        n = extra.get("starts") or 0
        text = f"companion down: {n} starts with no answer, gave up {dur} ago"
        nxt = ("The serve started its companion (COMMAND_BRIDGE_COMPANION_CMD, Tokens Not Included) "
               f"{n} times and it never answered at COMMAND_BRIDGE_TNI_URL, so it stopped trying. Usually "
               "something else holds the port (a TNI started by hand, `npm start`): find it "
               "(`Get-NetTCPConnection -LocalPort 8790 -State Listen`), stop it, then "
               "`command-bridge companion pause` and `resume` to try again. Tell him if it won't come up.")
    elif kind == "asr_stalled":
        # A DECODE THAT HUNG (server._transcribe_turn; the stall): said at once, every time, since he is talking
        text = (f"speech recognizer hung: turn {extra.get('utt')} not transcribed after {extra.get('waited_s')} s "
                f"on the {extra.get('provider') or 'configured'} engine")
        nxt = ("Command Bridge moved him to a fresh recognizer on the CPU and is transcribing that turn again there; his "
               "queued turns follow, slower until the GPU call returns. Something is likely holding the GPU: "
               "`command-bridge doctor` lists the other GPU processes. Tell him in one sentence that his last words "
               "were late, not lost.")
    elif kind == "engine_degraded":
        # SAID ONCE PER START (degraded.py; magnus): it still hears him, on a fallback
        text = f"{extra.get('engine')} on a fallback: {extra.get('fallback')}, since {dur} ago: {extra.get('why')}"
        nxt = (f"Command Bridge is serving, but its {extra.get('engine')} runs on {extra.get('fallback')} "
               f"({extra.get('why')}). It still hears him, more slowly or less well. Tell him in one sentence; "
               "`command-bridge doctor` names the fix, and a restart after it clears this.")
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
    liaison that speaks for it. JJ: *"you talk to Phoenix and Phoenix talks to its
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


def at_prompt(turn_ended: bool | None, pane_mid_turn: bool | None) -> bool:
    """IDLE AT ITS PROMPT, NOT HUNG (magnus: rigel, lyra and pollux alarmed at 34 to 39 min, idle,
    only their watches running). The session log's last record ended the turn (fleet.turn_ended) and the screen doesn't
    show a turn running (fleet.pane_mid_turn: a done footer, or nothing readable). A log mid-turn, or none read, is never
    idle: a real hang still fires. PURE."""
    return turn_ended is True and pane_mid_turn is not True


def _hangs(tracker: Tracker, liaisons: dict, lanes: list, inputs: dict, now: float, hang_s: float,
           hang_job_s: float, teams: dict | None) -> list[dict]:
    """THE HANG ALARM (JJ: a no-progress alarm, "That's for the backlog. For
    Command Bridge."). Every lane with someone above it, leads included: one the agent-state file calls working
    whose session log and sub-agents' logs (`progress`, their newest write) haven't grown for `hang_s`, or
    `hang_job_s` while a background job of its own runs, is reported once per silence. A worker's goes to its team
    lead, a lead's up its team tree to the liaison; the liaison itself has nobody above it here."""
    out: list[dict] = []
    for lane in lanes:
        inp = inputs.get(lane) or {}
        progress = inp.get("progress")
        lead = _alert_lead(liaisons, teams, lane, lanes)
        if (inp.get("state") != "working" or not isinstance(progress, (int, float)) or not lead or lead == lane
                or at_prompt(inp.get("turn_ended"), inp.get("pane_mid_turn"))):
            tracker.hangs.pop(lane, None)
            continue
        tracker.hangs[lane] = float(progress)
        jobs = int(inp.get("jobs") or 0)
        key = (lane, "lane_hung", float(progress))
        idle_cpu = _jobs_idle_cpu(tracker, lane, inp.get("job_cpu"), jobs, now, hang_s) if jobs else None
        limit = hang_s if not jobs or idle_cpu is not None else hang_job_s
        if now - progress >= limit and key not in tracker.fired:
            tracker.fired.add(key)
            extra: dict[str, Any] = {"jobs": jobs}
            if isinstance(inp.get("judged"), dict):
                # WHAT IT JUDGED BY (procyon): the log, pane and session its progress came from, and how
                # many registrations the lane has, so a false alarm can be traced (antares named none).
                extra["judged"] = inp["judged"]
            if jobs and idle_cpu is not None:
                extra["job_cpu_s"] = round(idle_cpu, 1)
            out.append(_alert("lane_hung", lane, lead, "working", float(progress), now, inp.get("pane") or None,
                              **extra))
    for lane in [ln for ln in tracker.hangs if ln not in lanes]:
        tracker.hangs.pop(lane, None)
    for k in [k for k in tracker.job_cpu if k[0] not in tracker.hangs]:
        tracker.job_cpu.pop(k, None)
    return out


def _window_cpu(samples: list[tuple[float, dict[int, float]]], now: float, window_s: float) -> float | None:
    """CPU seconds a job's tree used over the last `window_s`, or None until there is a sample that old. Per pid: its
    last value seen minus its value at the window's start (0 for a pid born since), so a busy child that ended still
    counts the work it did, and never a fall in the tree's total."""
    base = None
    for at, cpu in samples:
        if at <= now - window_s:
            base = cpu
    if base is None:
        return None
    last: dict[int, float] = {}
    for at, cpu in samples:
        if at > now - window_s:
            last.update(cpu)
    return sum(max(0.0, v - base.get(pid, 0.0)) for pid, v in last.items())


def _jobs_idle_cpu(tracker: Tracker, lane: str, rows: Any, jobs: int, now: float, window_s: float) -> float | None:
    """The CPU every background job of the lane's used over the window, when EVERY one is found (jobcpu.match) and has
    been watched that long, and that total is under JOB_IDLE_CPU_S: then a silent lane is hung at the normal limit. None
    otherwise (one not found, ambiguous or busy, an old TNI with no fields, too young to judge): the hour stands."""
    rows = rows if isinstance(rows, list) else []
    if len(rows) != jobs or not jobs:
        return None
    total = 0.0
    verdict: float | None = 0.0
    for row in rows:
        if not isinstance(row, dict) or row.get("state") != "matched" or not isinstance(row.get("cpu"), dict):
            verdict = None
            continue
        samples = tracker.job_cpu.setdefault((lane, str(row.get("key"))), [])
        samples.append((now, {int(p): float(c) for p, c in row["cpu"].items()}))
        while len(samples) > 1 and samples[1][0] <= now - window_s:     # keep one sample older than the window
            samples.pop(0)
        used = _window_cpu(samples, now, window_s)
        if used is None:
            verdict = None
        else:
            total += used
    if verdict is None or total >= config.JOB_IDLE_CPU_S:
        return None
    return total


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
    # HIS EDITS STAY with the lane they belong to (frame_edited): they are not about a worker and need no lead. Only the
    # removed lane's own are dropped, with the lane.
    edits = {ln: [a for a in q if a.get("kind") in OWN_LANE_KINDS] for ln, q in queues.items() if ln != gone}
    edits = {ln: q for ln, q in edits.items() if q}
    if not liaisons:
        return edits
    out = {lead: [a for a in q if a.get("lane") != gone or a.get("kind") in OWN_LANE_KINDS]
           for lead, q in queues.items() if lead != gone}
    for a in queues.get(gone) or []:
        lane = str(a.get("lane"))
        if lane == gone or a.get("kind") in OWN_LANE_KINDS:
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


def companion_down(liaisons: dict, teams: dict | None, gave_up: dict, now: float) -> list[dict]:
    """The serve gave up starting its companion (companion.py, GIVE UP, AND SAY SO): one alert, to the liaison that
    speaks to him (the companion has no lane), as hung as the hang alarm's news. None with the mode off."""
    lead = liaison_mod.liaison_for(liaisons, "companion", teams)
    if not lead:
        return []
    extra = ({"code": gave_up["code"], "said": gave_up.get("text") or "", "refused": bool(gave_up.get("refused"))}
             if gave_up.get("code") is not None
             else {"behind": True, "seq": gave_up.get("seq"), "target": gave_up.get("target")} if gave_up.get("behind") else {})
    return [_alert("companion_down", "companion", lead, "down", float(gave_up["since"]), now, None,
                   starts=int(gave_up.get("starts") or 0), **extra)]


def frame_edited(lane: str, fid: str, file: str, path: str, now: float) -> dict:
    """HE EDITED A FRAME ON THE CANVAS (JJ): addressed to the lane that owns it, which
    every watch takes (not only a `--context` one: a single agent on plain `watch` would otherwise rewrite the frame
    from its own copy over his edit, review of f79d329). It WAKES the watch, and never goes stale at take."""
    return {"kind": "frame_edited", "lane": lane, "lead": lane, "state": "edited", "for_s": 0, "since": _iso(now),
            "frame": fid, "file": file, "path": path,
            "text": f"he edited your frame {fid} ({file}) on the canvas",
            "next": (f"Re-read {path} before your next clip: his version is the current one. Build on it, never "
                     f"rewrite it from your own copy."),
            "_since": now}


def clips_waiting(lane: str, clips: list[dict], why: str, now: float, mark: int) -> dict:
    """THE LANE'S CLIPS WAITING FOR HIM, so it can still change them (JJ: *"I don't want a
    expiration. I want you To you know get a reminder and have the ability to edit the queueed up turns"*). `clips` are
    `held` rows (id, where, age_s, text); `why` is "reminder" (they have waited a while) or "restored" (a restart kept
    them longer than its window). Either way they play the moment he is back, so what he hears is only as fresh as the
    agent keeps it: each row carries the clip's whole text. Addressed to the lane itself, it wakes any watch. Past
    `mark` clips the queue is called long: nothing drops them, so the agent is asked to thin it."""
    rows = [{"id": c.get("id"), "where": c.get("where"), "age_s": c.get("age_s"),
             "text": str(c.get("text") or "")} for c in clips]
    oldest = max((float(r["age_s"] or 0) for r in rows), default=0.0)
    n = len(rows)
    text = (f"{n} clip{'s' if n != 1 else ''} of yours waiting for him, the oldest {human(oldest)}"
            + (f", more than {mark}" if n > mark else ""))
    nxt = (("A server restart kept these longer than its restart window. " if why == "restored" else "")
           + f"They play as soon as he is back and on your lane, so make them true for then, now: "
             f"`command-bridge edit --lane {lane} <id> \"new words\"` any that changed, `retract --lane {lane} <id>` "
             f"any he no longer needs. Nothing drops them on its own."
           + (f" {n} is a long queue for him to sit through: thin it." if n > mark else ""))
    return {"kind": "clips_waiting", "lane": lane, "lead": lane, "state": why, "for_s": int(oldest),
            "since": _iso(now - oldest), "clips": rows, "text": text, "next": nxt, "_since": now}


def engine_degraded(liaisons: dict, teams: dict | None, item: dict, now: float) -> list[dict]:
    """An engine on a fallback (degraded.py): one alert, to the liaison that speaks to him, as `companion_down`.
    None with the mode off."""
    lead = liaison_mod.liaison_for(liaisons, "engines", teams)
    if not lead:
        return []
    return [_alert("engine_degraded", "engines", lead, "degraded", float(item["since"]), now, None,
                   engine=item["engine"], fallback=item["fallback"], why=item["why"])]


def asr_stalled(liaisons: dict, teams: dict | None, item: dict, now: float) -> list[dict]:
    """A decode that hung (server._transcribe_turn): one alert per stall, to the liaison that speaks to him. None with
    the mode off."""
    lead = liaison_mod.liaison_for(liaisons, "engines", teams)
    if not lead:
        return []
    return [_alert("asr_stalled", "engines", lead, "stalled", float(item["since"]), now, None,
                   utt=item.get("utt"), waited_s=item.get("waited_s"), provider=item.get("provider"))]


def public(alert: dict) -> dict:
    """The alert as the lead receives it (the private episode key removed)."""
    return {k: v for k, v in alert.items() if not k.startswith("_")}
