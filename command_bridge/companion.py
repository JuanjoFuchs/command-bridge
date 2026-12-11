"""command_bridge.companion — start the app that runs beside this one, when it isn't running.

JJ: *"I would like TNI to start together with Command Bridge."* · *"Always."* This tool
stays generic about it: it knows a command (`COMMAND_BRIDGE_COMPANION_CMD`) and the URL the app listens on
(`COMMAND_BRIDGE_TNI_URL`, the colony tab's), nothing about what the app is. Unset, nothing is started.

A serve asks at its start, and again when a `/tni/` request is refused (a companion that crashed comes back the
next time the tab asks). Each ask: set? → no other ask in flight? → no start within `COMPANION_RESTART_S`? →
nothing listening? → start it in its own process group with a hidden console (`spawn_options`), so it outlives this server: a `stop --restart`
leaves it running, and the next serve finds it listening and starts nothing.

DEAD, NOT SLOW (mizar): his start command (TNI's `serve.ps1`) kills whatever holds its port before it
starts, so a "down" that was only a busy server would kill a healthy one. Down is a refused TCP connection and
nothing else: a server that accepts and answers slowly, or a connect that times out, is left alone. And twice,
`CONFIRM_S` apart (mizar): Windows refuses a listener whose accept queue is full, so a server whose loop is
blocked for a moment reads refused once; one still refused seconds later is gone.

HUNG, NOT BUSY (JJ, on a TNI that held its port and answered nothing: "let's fix that"). A
serve also watches its companion every `HUNG_CHECK_S` (`watch_once`). A refused port goes to `ensure` as above. A
port that ACCEPTS and sends back not one byte of an HTTP answer to `GET /` within `HUNG_ANSWER_S` is silent; silent
on `HUNG_PROBES` checks in a row, the first and last at least `HUNG_MIN_S` apart, is hung, and the start command
runs (his `serve.ps1` replaces the node on its port). Any answer at all, even an error status, is alive. A busy TNI
answers a static page in well under a second even with the machine at 100% (its loop is free between frames), so
three silences of 10 s over a minute and a half is a loop that isn't coming back. Same rate limit and lock as
`ensure`, and a start resets the count, so the 20-odd seconds a new TNI takes to listen are never read as a hang.

PAUSED ON PURPOSE (vela): with a watch on, a TNI stopped on purpose (a demo, him) would be back
within half a minute. `command-bridge companion pause` writes a marker in the session directory; while it's there
neither `ensure` nor the watch starts anything. A file, not memory, so a CB restart keeps it; `companion resume`
removes it. CB never stops the companion itself: pause, then stop it any way you like.

GIVE UP, AND SAY SO (mizar: a TNI started by hand with `npm start` holds 8790 where serve.ps1 doesn't look, so
every replacement fails to bind and the serve would run serve.ps1 every two minutes forever). `MAX_UNANSWERED` starts
with no answer from the companion since are the last: the next ask is skipped as `gave up`, and the serve tells the
liaison once (an alert like the hang alarm's). Any answer clears it; so does a resume (its retry marker, taken by the next ask, so a pause and resume between
two looks counts too),
and a CB restart.

A START THAT SAYS NO IS HEARD AT ONCE (regulus; the design): his start command can refuse, and say why on
stderr: TNI's serve.ps1 exits `REFUSED_EXIT` on a build older than its source (live TNI ran a build from before a
merge). The start used to throw stderr away and never wait, so a refusal read as a TNI that never came
up: three starts a minute apart, then a generic "gave up", the reason lost. Now each start command runs under
`companion_run.py`, a process of its own that drains its stderr for its whole life, keeping only its last
`EXIT_TEXT_MAX` characters, and hands that end back on its own stderr when it exits (mizar: a start command that IS the
long-running app would fill a temp file unseen forever; a drained pipe keeps memory bounded and nothing on disk, and
nothing ever blocks on it). NOT A THREAD HERE (mizar, F1): a pipe this server read died with it, and a long-running
start command then got EPIPE on its next write after a Command Bridge restart; the runner lives as long as its child. A
reaper waits up to `EXIT_WAIT_S` for the runner's exit, then takes the end it handed back. `REFUSED_EXIT` gives up at
once, no retry (a stale build won't fix itself), and tells the liaison quoting the text; any other non-zero exit tells at
once with its text but keeps the retry (a port race can clear by itself). ONE FAILURE, TOLD ONCE (mizar, F2): the
same code and text again on a retry is the alert already told, and so is the giving up after it; only a changed code or
text is told again. A failure that lands while paused is kept but not told (someone is handling the companion by
hand), and the resume forgives it: the next start says it again if it still holds.

UP, NOT CAUGHT UP (vela): an answering TNI can still be catching up on its gatherer (its `/follow`: `ready` false, `seq`
N of `target` M, `since` T), serving its file reader's view meanwhile. After an answered look the watch reads `/follow`; not
caught up for longer than `BEHIND_S` is told to the liaison once, and caught up clears it. A `/follow` that can't be read,
or names no target, tells nothing.

STDLIB ONLY, but for one optional read: `port_holder` uses psutil when it is installed (the venv has it), for the
pid a start replaces in its timing-log stamp; without it that field is None and nothing else changes.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import config
from .companion_run import (  # noqa: F401 — EXIT_TEXT_MAX: its tests read it here
    DRAIN_SETTLE_S,
    EXIT_TEXT_MAX,
)
from .companion_run import Tail as _Tail

RUNNER = str(Path(__file__).with_name("companion_run.py"))
"""Every start command runs under this, by its path (`companion_run.py`: its stderr's reader lives as long as it does)."""
RUNNER_PYTHON: str = getattr(sys, "_base_executable", None) or sys.executable
"""The interpreter it runs on: the base one (vela: a venv's python.exe on Windows is a launcher that starts the
base interpreter as a second process, so `runner_pid` named the launcher). The runner is stdlib only, so it needs no venv."""

# A serve turns `on` (server._start_companion); a test that builds the app never spawns anything. `last` is the
# last START (an answered probe never moves it), so a crash right after a healthy start comes back at once.
STATE: dict[str, Any] = {"on": False, "last": float("-inf"), "pid": None, "silent": [], "unanswered": 0,
                         "gave_up": None, "told": False, "watching": False, "last_look_at": None, "last_look": None}
MAX_UNANSWERED = 3
"""Starts in a row with no answer from the companion between them, then no more (GIVE UP, AND SAY SO)."""
_ASKING = threading.Lock()   # one ask at a time: the serve's start and a burst of refused requests start it once

CONFIRM_S = 3.0
"""A first refused probe is asked again this much later; only both refused is down (DEAD, NOT SLOW)."""
PROBE_TIMEOUT_S = 5.0
"""Longer than Windows' ~2 s of retries before it reports a closed loopback port refused; a connect still pending
past it is NOT down (see DEAD, NOT SLOW)."""
HUNG_CHECK_S = 30.0
"""How often a serve looks at its companion (HUNG, NOT BUSY)."""
HUNG_ANSWER_S = 10.0
"""A connected `GET /` with not one byte back within this is silent."""
HUNG_PROBES = 3
"""Silent this many checks in a row..."""
HUNG_MIN_S = 60.0
"""...the first and last at least this far apart, is hung."""
REFUSED_EXIT = 2
"""The start command's own "refused, don't retry" exit: TNI's serve.ps1 on a build older than its source (A START THAT
SAYS NO). Given up at once and told, quoting its stderr."""
EXIT_WAIT_S = 60.0
"""How long a start command is waited on for its exit code. serve.ps1 returns once it has seen its node (up to 10 s)
or at once on a refusal; one still running past this is left alone and tells nothing."""
PID_WAIT_S = 5.0
"""How long a start waits for its runner to say the start command's pid before stamping the start without it (it says it
as it starts it: milliseconds warm, over 5 s on a cold python start); a pid said later still lands (`_child_pid`)."""
BEHIND_S = 120.0
"""An answering companion whose `/follow` says not caught up for longer than this is told to the liaison, once, quoting how
far it is (N of M) and since when (UP, NOT CAUGHT UP; vela). TNI serves its file reader's view meanwhile, so it is
no outage, only one worth knowing about past a normal start's catch-up (seconds)."""
FOLLOW_TIMEOUT_S = 3.0
"""The companion's `/follow` read, after an answered look: a slow one is unknown, never behind."""


PAUSE_FILE = "companion.paused"


def pause_path() -> str:
    return os.path.join(config.session_dir(), PAUSE_FILE)


def paused() -> bool:
    return os.path.exists(pause_path())


def status_view() -> dict[str, Any]:
    """The watch as `status` reports it (`companion_watch`; vela): on (this serve owns a
    companion), watching (its loop is running), paused, and the last look, when and what `watch_once` returned.
    Before this nothing said the watch was alive until it acted."""
    since = paused_since()
    return {"on": bool(STATE.get("on")), "watching": bool(STATE.get("watching")), "paused": since is not None,
            "paused_since": since, "last_look_at": STATE.get("last_look_at"), "last_look": STATE.get("last_look"),
            "pid": STATE.get("pid"), "gave_up": STATE.get("gave_up"), "starts_unanswered": STATE.get("unanswered", 0),
            "starting_left_s": round(starting_left(), 1)}


def paused_since() -> str | None:
    """`HH:MM` the pause was written, local time, or None when not paused."""
    try:
        return time.strftime("%H:%M", time.localtime(os.path.getmtime(pause_path())))
    except OSError:
        return None


def pause() -> dict[str, Any]:
    path = pause_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n")
    return {"paused": True, "marker": path}


RETRY_FILE = "companion.retry"


def resume() -> dict[str, Any]:
    """Remove the pause, and leave a retry marker: a pause and a resume between two looks would otherwise never be
    seen, and a serve that gave up would stay given up (mizar). The serve's next ask takes the marker."""
    path = pause_path()
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    with open(os.path.join(os.path.dirname(path), RETRY_FILE), "w", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n")
    return {"paused": False, "marker": path}


def _take_retry() -> None:
    """A resume since the last ask: forgive, and take the marker."""
    path = os.path.join(config.session_dir(), RETRY_FILE)
    try:
        os.remove(path)
    except FileNotFoundError:
        return
    except OSError:
        pass
    _forgive()


LEASE_FILE = "companion.starting"


def lease_path() -> str:
    return os.path.join(config.session_dir(), LEASE_FILE)


def starting(for_s: float | None = None, now: float | None = None, by: str = "cli") -> dict[str, Any]:
    """Write the STARTING LEASE: the companion is being started until `now + for_s`, so a refused or silent port
    meanwhile is a start in progress, not a companion that is down (STARTING IS NOT DOWN)."""
    now = time.time() if now is None else now
    for_s = config.COMPANION_LEASE_DEFAULT_S if for_s is None else float(for_s)
    path = lease_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"until": now + for_s, "at": now, "by": by}, f)
    return {"starting": True, "for_s": for_s, "until": now + for_s, "marker": path}


def starting_left(now: float | None = None) -> float:
    """Seconds left on the starting lease, 0 when there is none. A run-out or unreadable lease is removed: it says
    nothing any more, and a crashed companion must not wait on it. Never raises."""
    path = lease_path()
    now = time.time() if now is None else now
    try:
        with open(path, encoding="utf-8") as f:
            until = json.load(f).get("until")
        if isinstance(until, (int, float)) and not isinstance(until, bool) and until > now:
            return float(until - now)
    except FileNotFoundError:
        return 0.0
    except (OSError, ValueError, AttributeError):
        pass
    _end_lease()
    return 0.0


def _end_lease() -> None:
    try:
        os.remove(lease_path())
    except OSError:
        pass


CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200


def spawn_options() -> dict[str, Any]:
    """Popen options for the companion: no window, its own process group, nothing inherited.

    NOT `agent_state.detached()` (mizar, live): that one is DETACHED_PROCESS, which gives a process
    no console at all, and `pwsh -File serve.ps1` under it exits 0, prints nothing and starts no node:
    PowerShell needs a console. CREATE_NO_WINDOW gives it a hidden one, and with CREATE_NEW_PROCESS_GROUP
    (0x8000200 together) node starts and the script prints its pid. The gatherer's node spawn keeps
    `detached()`, which works for it."""
    kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                          "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return kw


def down(url: str | None = None, timeout: float = PROBE_TIMEOUT_S) -> bool:
    """True only when nothing listens at `url`'s host and port: the connection is refused."""
    u = urllib.parse.urlsplit(url or config.tni_url())
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((u.hostname or "127.0.0.1", port), timeout=timeout):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:          # a timeout, an unreachable host: can't say it's dead, so it isn't
        return False


def probe(url: str | None = None, connect_s: float = PROBE_TIMEOUT_S, answer_s: float | None = None) -> str:
    """`"down"` (refused), `"silent"` (connected, no byte of an answer to `GET /` within `answer_s`, or closed with
    none), `"up"` (any byte back), or `"unknown"` (a connect that timed out or failed otherwise: can't say)."""
    u = urllib.parse.urlsplit(url or config.tni_url())
    host, port = u.hostname or "127.0.0.1", u.port or (443 if u.scheme == "https" else 80)
    try:
        sock = socket.create_connection((host, port), timeout=connect_s)
    except ConnectionRefusedError:
        return "down"
    except OSError:
        return "unknown"
    with sock:
        try:
            sock.settimeout(HUNG_ANSWER_S if answer_s is None else answer_s)
            sock.sendall(f"GET / HTTP/1.0\r\nHost: {host}:{port}\r\n\r\n".encode())
            return "up" if sock.recv(1) else "silent"
        except OSError:                  # a timeout, or reset with nothing said
            return "silent"


STAMP_SESSION = config.DEFAULT_SESSION
"""The timing log the companion's starts go to. The companion is one per machine, not per session, so its starts are
stamped where his live session's are (`main.timing.jsonl`)."""


def _stamp(stage: str, **fields: Any) -> None:
    """EVERY START IS STAMPED (vela): TNI looked restarted and nothing could
    say whether this watch did it (it was nobody: serve.ps1 names its wrapper on start and the node on stop). Never
    raises: a full disk must not stop a start."""
    try:
        from . import timing
        timing.stamp(STAMP_SESSION, stage, **fields)
    except Exception:  # noqa: BLE001
        pass


def port_holder(url: str | None = None) -> int | None:
    """The pid listening on the companion's port right now, or None when nothing does or it can't be told. psutil's
    connection table, read only at a start (rare): the state is a constant there, where netstat's "LISTENING" is
    translated on a non-English Windows (mizar). No psutil installed: None. Never raises."""
    u = urllib.parse.urlsplit(url or config.tni_url())
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        import psutil
        for c in psutil.net_connections(kind="tcp"):
            if c.status == psutil.CONN_LISTEN and getattr(c.laddr, "port", None) == port and c.pid:
                return int(c.pid)
    except Exception:  # noqa: BLE001 — no psutil, access denied, anything: can't tell
        return None
    return None


def _forgive() -> None:
    """It answered, or someone paused it: the starts with no answer, and any giving up, are over."""
    STATE["unanswered"], STATE["gave_up"], STATE["told"] = 0, None, False
    STATE["exit"] = None


def follow_status(url: str | None = None, timeout: float = FOLLOW_TIMEOUT_S) -> dict[str, Any] | None:
    """The companion's `/follow` as JSON, or None when it can't be read (UP, NOT CAUGHT UP). Never raises."""
    u = urllib.parse.urlsplit(url or config.tni_url())
    target = urllib.parse.urlunsplit((u.scheme or "http", u.netloc, "/follow", "", ""))
    try:
        with urllib.request.urlopen(target, timeout=timeout) as r:
            got = json.loads(r.read().decode("utf-8"))
        return got if isinstance(got, dict) else None
    except Exception:  # noqa: BLE001 — not TNI, not up, too slow: can't say
        return None


def _behind(now: float, follow: Callable[[], dict[str, Any] | None]) -> None:
    """After an answered look: how far it is caught up (UP, NOT CAUGHT UP)."""
    st = follow()
    if not st or st.get("ready") is not False or not isinstance(st.get("target"), (int, float)):
        STATE["behind"] = None          # caught up, or can't say: nothing to tell, and any alert goes stale
        return
    since = st.get("since") if isinstance(st.get("since"), (int, float)) else now
    was = STATE.get("behind")
    told = bool(was and was.get("told") and was.get("since") == since)
    STATE["behind"] = {"since": since, "seq": int(st.get("seq") or 0), "target": int(st["target"]), "told": told, "at": now}


def news() -> dict[str, Any] | None:
    """What the serve should tell the liaison, else None: a failed start's exit first (A START THAT SAYS NO:
    `{"since", "starts", "code", "text", "refused"}`), then a giving up (GIVE UP, AND SAY SO: `{"since", "starts"}`).
    Asked again until `told()`: with no liaison on, nobody heard it, and one turned on later still should (mizar)."""
    ex = STATE.get("exit")
    if ex and not ex.get("told"):
        if paused():             # (kept, not told: someone is handling it by hand, and the resume forgives it)
            return None
        return {"since": ex["at"], "starts": ex.get("starts", STATE.get("unanswered", 0)), "code": ex["code"],
                "text": ex["text"], "refused": ex["code"] == REFUSED_EXIT}
    # (a giving up after a failed start already told is that failure again: its alert said the retries stop after a few)
    if STATE.get("gave_up") is not None and not STATE.get("told") and not ex:
        return {"since": STATE["gave_up"], "starts": STATE.get("unanswered", 0)}
    b = STATE.get("behind")
    if b and not b.get("told") and b["at"] - b["since"] > BEHIND_S:
        return {"since": b["since"], "starts": STATE.get("unanswered", 0), "behind": True, "seq": b["seq"], "target": b["target"]}
    return None


def told() -> None:
    """What `news` returned reached a liaison: once is enough. A refusal is its own giving up, so telling it tells both."""
    ex = STATE.get("exit")
    if ex and not ex.get("told"):
        ex["told"] = True
        if ex["code"] == REFUSED_EXIT:
            STATE["told"] = True
        return
    if STATE.get("gave_up") is not None and not STATE.get("told"):
        STATE["told"] = True
        return
    b = STATE.get("behind")
    if b and not b.get("told"):
        b["told"] = True


def _reap(proc: Any, tail: _Tail | None, started: float) -> None:
    """Wait for a start command's exit (up to `EXIT_WAIT_S`) and keep a failure with the end of its stderr (A START
    THAT SAYS NO). `REFUSED_EXIT` gives up at once, so no ask retries it. Still running past the wait: nothing told,
    the drain goes on. The same failure as the one already told stays that one, told (ONE FAILURE, TOLD ONCE). Never
    raises."""
    try:
        code = proc.wait(timeout=EXIT_WAIT_S)
    except Exception:  # noqa: BLE001 — still running past the wait, or a stand-in with no wait: nothing to tell
        return
    if code == 0:            # (it no longer fails that way: a failure told before is over, and a giving up is its own news)
        STATE["exit"] = None
        return
    if tail is not None:
        tail.done.wait(DRAIN_SETTLE_S)
    text = tail.text() if tail is not None else ""
    was = STATE.get("exit")
    if not (was and was.get("told") and was["code"] == code and _gist(was["text"]) == _gist(text)):
        # (`starts`: the starts made, kept before a refusal sets the count to the giving up's, mizar's live run)
        STATE["exit"] = {"at": started, "code": code, "text": text, "told": False,
                         "starts": STATE.get("unanswered", 0)}
    if code == REFUSED_EXIT:
        STATE["unanswered"] = max(STATE.get("unanswered", 0), MAX_UNANSWERED)
        STATE["gave_up"], STATE["told"] = started, False
    _stamp("companion_start_refused" if code == REFUSED_EXIT else "companion_start_exited",
           at=started, code=code, text=text)


_NUMBERS = re.compile(r"[0-9A-Fa-f]*[0-9][0-9A-Fa-f]*")


def _gist(text: str) -> str:
    """A failure's text with its numbers masked, to tell the same failure again (vela, R2: a node crash trace carries
    a time, a pid and addresses that change every start). Every run of digits, or of hex characters holding a digit, is
    one `#`; words stay."""
    return _NUMBERS.sub("#", text)


def _pid_of(line: bytes) -> int | None:
    try:
        return int(line) if line.strip() else None
    except ValueError:
        return None


def _child_pid(proc: Any, started: float) -> None:
    """Sets `STATE["pid"]` to the start command's own pid, as its runner says it on its stdout (vela, R1: the
    runner's pid as `pid` made one TNI read as two again); it stays None when the runner says none (its child never
    started). Waits up to `PID_WAIT_S`. A stand-in process with no stdout is its own child. Never raises.
    SAID LATE IS STILL SAID (vela, mizar: a cold python start took over 5 s): the read goes on
    (`STATE["pid_reading"]`), and a pid said after the wait lands in STATE and a `companion_pid` row, unless a newer start
    has been made since (its runner is no longer `STATE["runner_pid"]`).
    ONLY THE READER SETS IT (vela, mizar): the caller assigning what came back at the wait's end could overwrite a
    pid said in that same moment. The reader sets STATE before it looks at `waited`, and the caller sets `waited` before it
    reads STATE, so a pid is either in the start's stamp or in a `companion_pid` row, never lost."""
    out = getattr(proc, "stdout", None)
    runner = getattr(proc, "pid", None)
    if out is None:
        STATE["pid"] = runner
        return
    waited = threading.Event()

    def read() -> None:
        try:
            pid = _pid_of(out.readline())
        except Exception:  # noqa: BLE001 — a pipe gone: no pid
            pid = None
        if pid is None or STATE.get("runner_pid") != runner:
            return
        STATE["pid"] = pid
        if waited.is_set():
            _stamp("companion_pid", at=started, pid=pid, runner_pid=runner)
    STATE["pid_reading"] = threading.Thread(target=read, daemon=True, name="companion-pid")
    STATE["pid_reading"].start()
    STATE["pid_reading"].join(PID_WAIT_S)
    waited.set()


def _start(now: float, argv: list[str], popen: Callable[..., Any], reason: str = "down",
           silent: int = 0) -> dict[str, Any]:
    """Run the start command; the caller holds `_ASKING` and has checked the window. Takes the window and clears
    the silences either way. A pause written while the ask was probing still wins. After `MAX_UNANSWERED` starts
    with no answer between them, starts nothing and gives up (GIVE UP, AND SAY SO). `reason`: "down" (refused) or
    "hung" (silent `silent` looks in a row); every start, failed start and giving up is stamped (`_stamp`)."""
    if paused():
        STATE["silent"] = []
        return {"skipped": "paused"}
    if STATE.get("unanswered", 0) >= MAX_UNANSWERED:
        if STATE.get("gave_up") is None:
            STATE["gave_up"] = now
            _stamp("companion_gave_up", at=now, starts=STATE["unanswered"], reason=reason)
        STATE["silent"] = []
        return {"skipped": "gave up", "starts": STATE["unanswered"]}
    STATE["unanswered"] = STATE.get("unanswered", 0) + 1
    STATE["last"] = now
    STATE["silent"] = []
    old = port_holder()          # who held the port as the command ran: a hung node it replaces, or None
    try:                     # (under its runner, whose stderr hands back the end of its own: A START THAT SAYS NO; its
        # stdout says its child's pid)
        # (-I, vela: isolated, so a module beside it, a command_bridge/signal.py, never shadows the stdlib)
        proc = popen([RUNNER_PYTHON, "-I", RUNNER, *argv], **{**spawn_options(), "stdout": subprocess.PIPE, "stderr": subprocess.PIPE})
    except OSError as exc:
        _stamp("companion_start_failed", at=now, reason=reason, silent=silent, old_pid=old, error=str(exc)[:200])
        return {"error": f"can't start the companion: {exc}", "code": "companion_start_failed",
                "remedy": "check COMMAND_BRIDGE_COMPANION_CMD (`command-bridge config get "
                          "COMMAND_BRIDGE_COMPANION_CMD`)"}
    runner = getattr(proc, "pid", None)
    # on disk, not only in STATE["last"]: a CB restart while it is still loading must not start it again
    starting(for_s=config.COMPANION_RESTART_S, now=now, by="command-bridge")
    STATE["runner_pid"], STATE["pid"] = runner, None
    _child_pid(proc, now)        # (it sets STATE["pid"] itself, whenever the pid is said)
    pipe = getattr(proc, "stderr", None)
    tail = _Tail(pipe) if pipe is not None else None
    STATE["reaping"] = threading.Thread(target=_reap, args=(proc, tail, now), daemon=True, name="companion-reap")
    STATE["reaping"].start()
    # argv is his COMMAND_BRIDGE_COMPANION_CMD as split: a command and paths, the same `status` already shows.
    _stamp("companion_started", at=now, reason=reason, silent=silent, old_pid=old, pid=STATE["pid"], runner_pid=runner,
           starts=STATE["unanswered"], argv=list(argv))
    return {"started": STATE["pid"], "argv": argv}


def watch_once(now: float | None = None, popen: Callable[..., Any] = subprocess.Popen,
               look: Callable[[], str] = probe, sleep: Callable[[float], None] = time.sleep,
               follow: Callable[[], dict[str, Any] | None] = follow_status) -> dict[str, Any]:
    """One look at the companion (HUNG, NOT BUSY): down goes to `ensure`; silent `HUNG_PROBES` times in a row over
    at least `HUNG_MIN_S` restarts it; anything else clears the count. An answered look also reads how far it is caught
    up (`follow`, UP, NOT CAUGHT UP). Returns what `ensure` does, plus `{"silent": n}` while counting. Never raises."""
    argv = config.companion_argv()
    if not argv:
        return {"skipped": "no companion set"}
    if paused():                 # (its resume leaves the retry marker that forgives, `_take_retry`)
        STATE["silent"] = []
        return {"skipped": "paused"}
    _take_retry()
    now = time.time() if now is None else now
    seen = look()
    if starting_left(now) > 0:
        if seen != "up":             # refused or silent while someone starts it: a start, never down or hung
            STATE["silent"] = []     # (and none of these silences, or those before it, carry over: found on a90ce4d)
            return {"skipped": "starting"}
        _end_lease()                 # it answers: the start is done, and a death from here on is news at once
    if seen == "down":
        STATE["silent"] = []
        return ensure(now=now, popen=popen, sleep=sleep)
    if seen == "up":
        _forgive()
        _behind(now, follow)
    if seen != "silent":
        STATE["silent"] = []
        return {"skipped": seen}
    if now - STATE["last"] < config.COMPANION_RESTART_S:     # a new one still coming up isn't hung
        STATE["silent"] = []
        return {"skipped": "started recently"}
    STATE["silent"] = (STATE.get("silent") or []) + [now]
    times = STATE["silent"][-HUNG_PROBES:]
    if len(times) < HUNG_PROBES or times[-1] - times[0] < HUNG_MIN_S:
        return {"skipped": "silent", "silent": len(STATE["silent"])}
    if not _ASKING.acquire(blocking=False):
        return {"skipped": "another ask in flight"}
    try:
        got = _start(now, argv, popen, reason="hung", silent=len(times))
        return {**got, "hung": len(times)} if "started" in got else got
    finally:
        _ASKING.release()


def ensure(now: float | None = None, popen: Callable[..., Any] = subprocess.Popen,
           is_down: Callable[[], bool] | None = None, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Start the companion if it's set, no other ask is in flight, it wasn't started within
    `COMPANION_RESTART_S`, and nothing listens, by two probes `CONFIRM_S` apart. Returns `{"started": pid, "argv"}`, `{"skipped": reason}` or
    `{error, code, remedy}`; never raises. Thread-safe: the server runs it off its event loop."""
    argv = config.companion_argv()
    if not argv:
        return {"skipped": "no companion set"}
    if paused():
        return {"skipped": "paused"}
    _take_retry()
    now = time.time() if now is None else now
    if starting_left(now) > 0:
        return {"skipped": "starting"}
    if not _ASKING.acquire(blocking=False):
        return {"skipped": "another ask in flight"}
    is_down = is_down or (lambda: down())   # looked up at call time, so a stand-in for `down` reaches it
    try:
        if now - STATE["last"] < config.COMPANION_RESTART_S:
            return {"skipped": "started recently"}
        if not is_down():
            return {"skipped": "listening"}
        sleep(CONFIRM_S)
        if not is_down():
            return {"skipped": "listening"}
        return _start(now, argv, popen)
    finally:
        _ASKING.release()
