"""Specs 037/038: liaison mode — the liaisons speak to him and hold the camera; the others work quietly.

JJ, 2026-10-09: *"there are two layers: a liaison, an agent that I speak to, versus the rest of agents
that only speak through my liaisons."* · *"maybe Phoenix [is] the other liaison, focused on
[another project], and Phoenix manages Atlas and Vega."*

The mode is a map: each liaison lane → the worker lanes it manages explicitly. A lane no liaison claims
belongs to the FIRST liaison (the one he set up first, magnus), so a newly started agent always has
someone to speak for it. While the map is non-empty:

- only a liaison's explicit `point --look` moves the camera (a file edit never does, in any mode);
- a worker's `say` and camera moves are refused, naming ITS liaison;
- a worker's held clips stay held; he cannot switch to a worker's lane.

Persisted per session, so a restart keeps it. DUMB like the rest of the tool: one JSON file.

TEAMS — a worker that leads workers of its own (2026-10-27). JJ, 10:48: *"make sure that the agent tree
view supports multiple levels because Mira should be under Phoenix"* · 10:49: *"you talk to Phoenix,
right? And Phoenix controls Mira."* A team lead is NOT a liaison (a second liaison is a promoted lead,
its own root — JJ, 10-26 16:29): it does not speak to him, its `say` is still refused naming the TOP
liaison, and so is every one of its workers'. The team map is only {team lead: [its workers]}, kept
beside the liaison map: `liaison on magnus phoenix:mira,nova` — `=` makes a liaison, `:` a team. The
team lead itself sits wherever the liaison rules put it (claimed by a `lead=` list, else the first
liaison), and its workers speak through that same liaison. Teams nest (`mira:orion`); a cycle is
refused.
"""
from __future__ import annotations

import json
import os

from . import config

Liaisons = dict[str, list[str]]
Teams = dict[str, list[str]]
"""{team lead: [its workers]} — a worker that leads other workers without speaking to him."""


def path(session: str) -> str:
    return os.path.join(config.session_dir(), f"{session}.liaison.json")


def load(session: str) -> Liaisons:
    try:
        with open(path(session), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    raw = data.get("liaisons")
    if isinstance(raw, dict):
        return {str(k): [str(w) for w in (v or []) if isinstance(w, str)]
                for k, v in raw.items() if isinstance(k, str) and k}
    lane = data.get("lane")   # spec 037's single-liaison file
    return {lane: []} if isinstance(lane, str) and lane else {}


def load_teams(session: str) -> Teams:
    """The team map from the same file; {} for a file written before teams existed."""
    try:
        with open(path(session), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    raw = data.get("teams") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(k): [str(w) for w in (v or []) if isinstance(w, str)]
            for k, v in raw.items() if isinstance(k, str) and k}


def save(session: str, liaisons: Liaisons, teams: Teams | None = None) -> None:
    p = path(session)
    if not liaisons:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    data: dict = {"liaisons": liaisons}
    if teams:
        data["teams"] = teams          # absent when there are none, so the file is byte-identical to before
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, p)


def parse_all(specs: list[str]) -> tuple[Liaisons, Teams]:
    """`["magnus", "aria=atlas", "phoenix:mira,nova"]` → `({"magnus": [], "aria": ["atlas"]},
    {"phoenix": ["mira", "nova"]})`, each in order. `lead[=workers]` is a liaison, `lead:workers` a team.
    Raises ValueError on an empty name, a lane claimed twice, a team led by a liaison, a team with no
    workers or no liaison above it, a spec mixing `=` and `:`, or a cycle of teams."""
    liaisons: Liaisons = {}
    teams: Teams = {}
    seen: set[str] = set()     # every lane at most once as a liaison or as someone's worker

    def claim(name: str) -> None:
        if name in seen:
            raise ValueError(f"lane {name!r} appears twice")
        seen.add(name)

    team_specs = []
    for spec in specs:
        spec = str(spec)
        if "=" in spec and ":" in spec:
            raise ValueError(f"{spec!r} mixes '=' (a liaison) and ':' (a team) — give the team as its "
                             f"own argument, e.g. `magnus=phoenix phoenix:mira`")
        if ":" in spec:
            team_specs.append(spec)
            continue
        lead, _, rest = spec.partition("=")
        lead = lead.strip()
        workers = [w.strip() for w in rest.split(",") if w.strip()]
        if not lead:
            raise ValueError(f"empty liaison name in {spec!r}")
        for name in [lead, *workers]:
            claim(name)
        liaisons[lead] = workers
    for spec in team_specs:
        head, _, rest = spec.partition(":")
        head = head.strip()
        workers = [w.strip() for w in rest.split(",") if w.strip()]
        if not head:
            raise ValueError(f"empty team lead in {spec!r}")
        if head in liaisons:
            raise ValueError(f"{head!r} is a liaison; a liaison's workers are `{head}=" + ",".join(workers) + "`")
        if head in teams:
            raise ValueError(f"team lead {head!r} appears twice")
        if not workers:
            raise ValueError(f"team {head!r} names no workers (`{head}:mira,nova`)")
        for name in workers:
            claim(name)
        teams[head] = workers
    if teams and not liaisons:
        raise ValueError("a team needs a liaison above it (`liaison on magnus " + specs[0] + "`)")
    parent = team_parents(teams)
    for head in teams:
        node, path_ = head, {head}
        while node in parent:
            node = parent[node]
            if node in path_:
                raise ValueError(f"teams form a cycle through {head!r}")
            path_.add(node)
    return liaisons, teams


def parse(specs: list[str]) -> Liaisons:
    """`["magnus", "phoenix=atlas,vega"]` → `{"magnus": [], "phoenix": ["atlas", "vega"]}`, in order.
    Raises ValueError on an empty name or a lane claimed twice. The liaison half of `parse_all`."""
    return parse_all(specs)[0]


def team_parents(teams: Teams | None) -> dict[str, str]:
    """{worker: its team lead} for every lane some team claims."""
    return {w: head for head, ws in (teams or {}).items() for w in ws}


def team_lead(teams: Teams | None, lane: str) -> str | None:
    """The team lead directly above `lane`, or None when no team claims it."""
    return team_parents(teams).get(lane)


def without(liaisons: Liaisons, lane: str) -> Liaisons:
    """The map once `lane` is gone: dropped as a liaison (its group with it) and as a worker. A lead
    whose workers are all gone stays a liaison while its own lane exists — it still speaks to him."""
    return {lead: [w for w in workers if w != lane] for lead, workers in liaisons.items() if lead != lane}


def teams_without(teams: Teams, lane: str) -> Teams:
    """The team map once `lane` is gone: its own team dissolves (those workers fall back to the liaison
    rules, like any unclaimed lane) and it leaves any team it was in; a team left empty goes too."""
    out = {head: [w for w in ws if w != lane] for head, ws in teams.items() if head != lane}
    return {head: ws for head, ws in out.items() if ws}


def _top(teams: Teams | None, lane: str) -> str:
    """Walk up the teams from `lane` to the worker no team claims (guarded against a cycle)."""
    parent = team_parents(teams)
    seen = {lane}
    while lane in parent and parent[lane] not in seen:
        lane = parent[lane]
        seen.add(lane)
    return lane


def liaison_for(liaisons: Liaisons, lane: str, teams: Teams | None = None) -> str | None:
    """Who speaks for `lane`: itself if it is a liaison, the liaison that claims it, else the first
    liaison. None when the mode is off. A team's worker is spoken for by the liaison above its team's
    lead — the TOP liaison, the one that speaks to him — never by the team lead."""
    if not liaisons:
        return None
    if lane in liaisons:
        return lane
    top = _top(teams, lane)
    if top in liaisons:
        return top
    for lead, workers in liaisons.items():
        if top in workers:
            return lead
    return next(iter(liaisons))


def is_worker(liaisons: Liaisons, lane: str) -> bool:
    return bool(liaisons) and lane not in liaisons


def groups(liaisons: Liaisons, lanes: list[str], teams: Teams | None = None) -> list[dict]:
    """Every registered lane, grouped under its liaison, in the liaisons' order: `[{lead, workers}]`.
    A liaison that is not a registered lane is still listed (its card is simply absent). A team's
    workers are in the group of the liaison that speaks for them; `teams` says how they nest."""
    out = [{"lead": lead, "workers": []} for lead in liaisons]
    index = {g["lead"]: g for g in out}
    for lane in lanes:
        if lane in liaisons:
            continue
        lead = liaison_for(liaisons, lane, teams)
        if lead is not None:
            index[lead]["workers"].append(lane)
    return out


def refusal(session: str, liaisons: Liaisons, lane: str, teams: Teams | None = None) -> dict:
    """The answer a worker lane's `say` gets: who speaks for it, and how to reach him through them."""
    lead = liaison_for(liaisons, lane, teams) or ""
    head = team_lead(teams, lane)
    if head:
        return {
            "spoke": False,
            "error": f"liaison mode: {lane} speaks to him through {lead}. Nothing was synthesized or queued.",
            "code": "liaison_mode",
            "liaison": lead,
            "team_lead": head,
            "liaisons": list(liaisons),
            "lane": lane,
            # Runnable verbatim (spec 061 FR10): the stub text is the brief to rewrite, never a
            # `<placeholder>` that fails when run. The prose is a `hint`, not a `next`.
            "remedy": f"command-bridge brief --session {session} --lane {head} \"[from {lane}] …\"",
            "hint": f"You are on {head}'s team: brief {head} (start it '[from {lane}]'), who reports up to "
                    f"{lead}, who decides what reaches him. Keep working; keep your watch armed.",
        }
    return {
        "spoke": False,
        "error": f"liaison mode: {lane} speaks to him through {lead}. Nothing was synthesized or queued.",
        "code": "liaison_mode",
        "liaison": lead,
        "liaisons": list(liaisons),
        "lane": lane,
        "remedy": f"command-bridge brief --session {session} --lane {lead} \"[from {lane}] …\"",
        "hint": f"Write what he needs to know (start it '[from {lane}]', voice-ready) and brief "
                f"{lead}, who decides what reaches him. A frame he must see: draw it on YOUR canvas and "
                f"name it in the brief; {lead} shows it with `canvas copy <frame> --from {lane}`. "
                f"A long brief goes in `--file`. Keep working; keep your watch armed.",
    }
