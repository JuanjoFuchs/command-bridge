"""The heartbeat: every HEARTBEAT_S each lead is woken with the evidence on every quiet lane under it.

JJ: *"We need a heartbeat ... that tells you who's idle and what they should be doing and prompts you to go check with
them and get them working."* · *"I think it should always tell you and prompt you to go check and spend inference and
decide how to unblock them."*

DUMB: it gathers facts about a quiet lane and orders them, likeliest stuck first. It labels no lane stuck, nudges
nobody and decides nothing; reading the facts is the lead's job. A lane may STATE what it waits on (`command-bridge
waiting`); a stated wait whose evidence agrees is accounted for and wakes nobody. PURE but for `read_slot`.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import subprocess
from typing import Any

from . import alerts as alerts_mod
from . import config, deaf, fleet_digest

IDLE_OVER_S = config.LIAISON_HANG_S_DEFAULT      # JOB_IDLE_CPU_S is how little counts as idle over this long

KINDS = ("command", "remote", "slot", "ruling", "stuck", "none")
"""What a lane can say it waits on: a command of its own, a job running elsewhere, the run slot, a person's ruling on
an ask (its key), nothing it can fix itself, or nothing (takes the last one back)."""

TAIL_LINES = 3
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_RULE = re.compile(r"^[─━═\-╭╮╰╯│\s]+$")


def quiet(lanes: list, inputs: dict, liaisons: dict, teams: dict | None, asks: list[dict] | None, now: float,
          th: dict, *, live: set[str] | frozenset[str] | None) -> list[str]:
    """The running lanes with nothing visibly under way: idle or blocked, or working with a silent session log.
    A lane with no lead above it is never one, nor one whose open asks are all `standing`. PURE."""
    out = []
    for lane in lanes:
        lead = alerts_mod._alert_lead(liaisons, teams, lane, lanes)
        if not lead or lead == lane or (live is not None and lane not in live):
            continue
        inp = inputs.get(lane) or {}
        state, progress = inp.get("state"), inp.get("progress")
        silent = state == "working" and isinstance(progress, (int, float)) and now - progress >= th["quiet_s"]
        if state not in ("idle", "blocked") and not silent:
            continue
        mine = [t.get("state") for t in asks or [] if t.get("owner") == lane]
        if mine and all(s == "standing" for s in mine):
            continue
        out.append(lane)
    return out


def _stated(wait: dict | None, now: float, ttl_s: float) -> dict | None:
    """The lane's stated wait, unless it is past its limit. A `ruling` has none: it ends when its ask does."""
    if not wait:
        return None
    age = now - float(wait["at"])
    if wait["kind"] != "ruling" and age > ttl_s:
        return None
    return {"kind": wait["kind"], "what": wait.get("what") or "", "age_s": int(age)}


def _first_seen(child: dict) -> bool:
    """Found for the first time, so there is nothing yet to measure its CPU against: believed until the next heartbeat."""
    return child["cpu_s"] is None and child["over_s"] == 0


def _busy(child: dict) -> bool | None:
    """Is it using CPU, by the hang alarm's own measure (JOB_IDLE_CPU_S in LIAISON_HANG_S's default)? None = unknown."""
    if child["cpu_s"] is None:
        return None
    return child["cpu_s"] > 0 and child["cpu_s"] >= child["over_s"] * config.JOB_IDLE_CPU_S / IDLE_OVER_S


def _confirmed(stated: dict | None, children: list, slot: list[str] | None, asks: list[dict] | None,
               lane: str) -> bool | None:
    """Does the evidence agree with the stated wait? None when there is nothing to judge, or it could not be read."""
    kind = stated["kind"] if stated else None
    if kind in ("command", "remote"):
        # A job elsewhere leaves only a waiter here, which may use next to nothing: any CPU at all will do for it.
        if any(_busy(k) or _first_seen(k) or (kind == "remote" and (k["cpu_s"] or 0) > 0) for k in children):
            return True
        return None if any(_busy(k) is None for k in children) else False
    if kind == "slot":
        return None if slot is None else lane in slot
    if kind == "ruling" and stated:
        return None if asks is None else any(t.get("key") == stated["what"] and t.get("state") == "waiting" for t in asks)
    return None


def rows(lanes: list, inputs: dict, tracker: alerts_mod.Tracker, stated: dict, slot: list[str] | None,
         asks: list[dict] | None, now: float, th: dict) -> list[dict]:
    """One row of facts per quiet lane, likeliest stuck first. `accounted`: its stated wait is confirmed."""
    out = []
    for lane in lanes:
        inp = inputs.get(lane) or {}
        ep = tracker.episodes.get(lane)
        since = inp.get("progress") if inp.get("state") == "working" else ep[1] if ep else None
        kids = inp.get("children") or []
        wait = _stated(stated.get(lane), now, th["wait_ttl_s"])
        ok = _confirmed(wait, kids, slot, asks, lane)
        work = sorted((t for t in asks or [] if t.get("owner") == lane and t.get("state") in fleet_digest.WORK),
                      key=lambda t: str(t.get("asked") or ""))
        pane = inp.get("pane") or None
        # (a child whose CPU could not be read may be working: only a known idle one is no sign of it)
        no_cpu = all(_busy(k) is False for k in kids)
        group = (0 if not wait and no_cpu and work else 1 if wait and wait["kind"] == "stuck" else 2 if ok is False else 3)
        out.append({"lane": lane, "state": inp.get("state"), "quiet_for_s": int(now - since) if since else None,
                    "pane": pane, "look": f"herdr pane read {pane or '<its pane>'} --source recent --lines 30",
                    "stated": wait, "children": kids,
                    "slot": {"place": slot.index(lane) + 1} if slot and lane in slot else None,
                    "tail": inp.get("tail"),
                    # prior_work: the unmerged branches in its owner's repo that match the card (attached by the
                    # tasks command), so a lane told to pick its next ask sees the work already built for it
                    "next_ask": {"task": str(work[0].get("task") or "")[:120], "asked": work[0].get("asked"),
                                 "key": work[0].get("key"), "prior_work": work[0].get("prior_work") or []} if work else None,
                    "accounted": ok is True, "_group": group})
    out.sort(key=lambda r: (r["_group"], -(r["quiet_for_s"] or 0)))
    return [{k: v for k, v in r.items() if k != "_group"} for r in out]


def _say(row: dict) -> str:
    quiet_for = alerts_mod.human(row["quiet_for_s"]) if row["quiet_for_s"] is not None else "time unknown"
    bits = [quiet_for]
    if row["stated"]:
        bits.append("says " + row["stated"]["kind"] + (f": {row['stated']['what'][:60]}" if row["stated"]["what"] else ""))
    names = sorted({str(k.get("name")) for k in row["children"] if k.get("name")})
    bits.append((f"{len(row['children'])} running" + (f": {', '.join(names)[:60]}" if names else ""))
                if row["children"] else "nothing running")
    if row["next_ask"]:
        bits.append(f"next ask: {row['next_ask']['task'][:60]}")
    return f"{row['lane']} ({', '.join(bits)})"


def alerts_for(all_rows: list[dict], lanes: list, liaisons: dict, teams: dict | None, now: float,
               unread: dict) -> list[dict]:
    """One `heartbeat` alert per lead with a quiet lane its stated wait doesn't account for. Each lane goes to
    its nearest lead only. `unread`: {source: why it could not be read}. PURE."""
    by_lead: dict[str, list[dict]] = {}
    for r in all_rows:
        by_lead.setdefault(str(alerts_mod._alert_lead(liaisons, teams, r["lane"], lanes)), []).append(r)
    out = []
    for lead, mine in by_lead.items():
        shown = [{k: v for k, v in r.items() if k != "accounted"} for r in mine if not r["accounted"]]
        if not shown:
            continue
        first = shown[0]
        go = f"go look: {first['lane']} ({first['pane'] or 'pane unknown'})"
        at = _dt.datetime.fromtimestamp(now).strftime("%H:%M")
        out.append({"kind": "heartbeat", "lane": "fleet", "lead": lead, "state": "heartbeat", "for_s": 0,
                    "since": alerts_mod._iso(now), "rows": shown,
                    "accounted": [r["lane"] for r in mine if r["accounted"]],
                    **({"unread": dict(unread)} if unread else {}),
                    "text": f"heartbeat {at}: {len(shown)} quiet: {'; '.join(_say(r) for r in shown)}. {go}",
                    "next": first["look"], "_since": now})
    return out


def tail_of(ansi: str | None) -> list[str] | None:
    """The last lines of a screen above its input box, so neither the box nor its suggestion reads as output. PURE."""
    if ansi is None:
        return None
    lines = [_ANSI.sub("", ln).rstrip() for ln in re.split(r"\r?\n", ansi)]
    at = next((i for i in range(len(lines) - 1, -1, -1) if re.match(rf"^\s*[{deaf.PROMPT_GLYPHS}]", lines[i])), len(lines))
    return [ln.strip() for ln in lines[:at] if ln.strip() and not _RULE.match(ln)][-TAIL_LINES:]


def open_work(doc: Any) -> dict[str, list[dict]]:
    """Each lane's work running now, from the agent-state document: its background jobs, the long-lived background
    processes it started (the gatherer files those as `waits`: a log watcher is the lane's job, not idleness),
    and the call it is inside. Its own Command Bridge `watch` is how it listens, not work. PURE."""
    out: dict[str, list[dict]] = {}
    for a in (doc.get("agents") if isinstance(doc, dict) else None) or []:
        if not isinstance(a, dict):
            continue
        doing = a.get("doing")
        found = [{**j, "source": "job"} for j in a.get("jobs") or [] if isinstance(j, dict)]
        # (a lane whose job is a watch it started is at work, not stuck)
        found += [{**w, "source": "background"} for w in a.get("waits") or [] if isinstance(w, dict)]
        if isinstance(doing, dict) and doing.get("open"):
            found.append({**doing, "source": "call"})
        found = [j for j in found if not (j.get("command") == "command-bridge" and j.get("sub") == "watch")]
        if found:
            out[str(a.get("lane"))] = found
    return out


def _name(job: dict) -> str:
    """What the line calls a child: its program, else what started it. A background wait with no program (a Monitor,
    a backgrounded call) still gets a word, so the line never says `N running` and names none of them.

    THE SCRIPT IT RUNS FIRST, when the gatherer knows it (`ran`): a suite started through
    wrappers is filed under its first program, which says nothing of the suite."""
    ran = str(job.get("ran") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if ran and not re.fullmatch(r"[A-Za-z]:", ran):
        return ran
    # (a ran with no file name in it, a bare `/`, says nothing: the old order names the job, so it is never unnamed)
    if job.get("command"):
        return str(job["command"])
    if job.get("tool") == "Monitor":
        return "monitor"
    if job.get("source") == "background" or not job.get("tool"):
        return "background call"
    return str(job["tool"])


def children(work: dict[str, list[dict]], cpu: dict[str, list[dict]], seen: dict, now: float) -> dict[str, list[dict]]:
    """{lane: [{name, source, age_s, cpu_s, over_s}]}: what runs under each lane. `cpu_s` is what it used in the `over_s`
    since the last call with the same `seen` (updated here): None over 0 when it was found for the first time, and None
    over None when no process of its was found."""
    out: dict[str, list[dict]] = {}
    kept = {}
    for lane, jobs in work.items():
        found = {r["key"]: r.get("cpu") for r in cpu.get(lane) or [] if r.get("state") == "matched"}
        for job in jobs:
            t = job.get("t")
            key = f"{t}|{job.get('command')}|{job.get('target')}"
            now_cpu, (was, at) = found.get(key), seen.get((lane, key)) or (None, now)
            if now_cpu is not None:
                kept[(lane, key)] = (now_cpu, now)
            used = (round(sum(max(0.0, c - was.get(pid, 0.0)) for pid, c in now_cpu.items()), 1)
                    if now_cpu is not None and was is not None else None)
            out.setdefault(lane, []).append({"name": _name(job), "source": job["source"],
                                             "age_s": int(now - t) if isinstance(t, (int, float)) else None,
                                             "cpu_s": used,
                                             "over_s": int(now - at) if now_cpu is not None else None})
    seen.clear()
    seen.update(kept)
    return out


def read_slot(argv: list[str] | None, timeout_s: float) -> tuple[list[str] | None, str | None]:
    """(the lanes holding or waiting for the run slot, in order; None) or (None, why not). The command's stdout is one
    JSON object, `queue: [lane | {lane}]`. Never raises."""
    if not argv:
        return None, "no slot source (COMMAND_BRIDGE_SLOT_CMD unset)"
    try:
        code, out, err = fleet_digest._run_tree(argv, timeout_s)
        if code != 0:
            return None, f"slot source exited {code}: {err.strip()[-160:]}"
        doc = json.loads(out)
    except subprocess.TimeoutExpired:
        return None, f"slot source timed out after {timeout_s:g} s"
    except OSError as exc:
        return None, f"slot source could not start: {exc}"
    except ValueError:
        return None, "slot source printed no JSON"
    queue = doc.get("queue") if isinstance(doc, dict) else None
    if not isinstance(queue, list):
        return None, "slot source JSON has no queue list"
    return [str(q.get("lane") if isinstance(q, dict) else q) for q in queue], None
