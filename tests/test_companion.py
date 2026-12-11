"""The companion starts with Command Bridge (companion.py). JJ: "I would like TNI to start
together with Command Bridge." · "Always."

No process is started: `popen` and the probe are injected, the probe's own tests use throwaway local sockets, and
the server-side tests stub `companion.ensure`. Each guard here was seen red with its rule taken out.
"""
import asyncio
import io
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from command_bridge import companion, companion_run, config, server


class _Popen:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, argv, **kw):
        if self.fail:
            raise OSError("no such file")
        self.calls.append((argv, kw))
        return type("P", (), {"pid": 4242})()


CMD = 'pwsh -NoProfile -File "D:/my tni/scripts/serve.ps1" -PrivateArt D:/art'
DOWN, UP = (lambda: True), (lambda: False)


def _set(monkeypatch, cmd=CMD):
    monkeypatch.setenv("COMMAND_BRIDGE_COMPANION_CMD", cmd)


@pytest.fixture(autouse=True)
def _no_confirm_wait(monkeypatch):
    monkeypatch.setattr(companion, "CONFIRM_S", 0.0)


def test_refused_once_then_listening_is_a_busy_server_and_starts_nothing(monkeypatch):
    """Windows refuses a listener whose accept queue is full: a TNI whose loop is blocked a moment reads refused
    once, and his start command would kill it (mizar). Down is refused twice, CONFIRM_S apart."""
    _set(monkeypatch)
    monkeypatch.setattr(companion, "CONFIRM_S", 3.0)
    pop, answers, slept = _Popen(), iter([True, False]), []
    got = companion.ensure(now=1000.0, popen=pop, is_down=lambda: next(answers), sleep=slept.append)
    assert got == {"skipped": "listening"} and pop.calls == [] and slept == [3.0]
    answers = iter([True, True])
    assert companion.ensure(now=1000.0, popen=pop, is_down=lambda: next(answers), sleep=slept.append)["started"]


# ------------------------------------------------------------------ ensure: the guards


def test_down_it_starts_the_command_with_a_hidden_console_in_its_own_group(monkeypatch):
    """mizar, live: under DETACHED_PROCESS (the gatherer's flags) `pwsh -File serve.ps1` exits 0 and
    starts no node, because PowerShell needs a console. CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP works."""
    _set(monkeypatch)
    monkeypatch.setattr(companion.os, "name", "nt")
    pop = _Popen()
    got = companion.ensure(now=1000.0, popen=pop, is_down=DOWN)
    assert got["started"] == 4242
    argv, kw = pop.calls[0]
    argv = argv[3:]                                              # (after its runner: python -I companion_run.py)
    assert re.search(r"pwsh", argv[0], re.I)
    assert argv[1:] == ["-NoProfile", "-File", "D:/my tni/scripts/serve.ps1", "-PrivateArt", "D:/art"]
    assert kw["creationflags"] == 0x08000200                     # the literal mizar proved, not a constant read back
    assert not kw["creationflags"] & 0x00000008                  # never DETACHED_PROCESS
    # (the runner's stdout says its child's pid, R1; the child's own stdout is DEVNULL, companion_run.run)
    assert kw["stdout"] is subprocess.PIPE and kw["stdin"] is subprocess.DEVNULL and kw["close_fds"]


def test_the_gatherer_keeps_its_own_flags():
    """Only the companion changed: the gatherer's node runs fine detached (vela)."""
    import os

    from command_bridge import agent_state
    if os.name == "nt":
        assert agent_state.detached()["creationflags"] & 0x00000008


def test_listening_it_starts_nothing(monkeypatch):
    """The normal path on every restart: TNI outlived the old serve, the new one finds it listening."""
    _set(monkeypatch)
    pop = _Popen()
    assert companion.ensure(now=1000.0, popen=pop, is_down=UP) == {"skipped": "listening"}
    assert pop.calls == []


def test_unset_it_starts_nothing_and_never_probes(monkeypatch):
    """A fresh install: no companion, no change."""
    _set(monkeypatch, "")
    probed = []
    assert companion.ensure(now=1000.0, popen=_Popen(), is_down=lambda: probed.append(1) or True) == {
        "skipped": "no companion set"}
    assert probed == []


def test_at_most_one_start_per_window(monkeypatch):
    """A companion that dies as it starts isn't relaunched on every 3 s retry of the colony tab."""
    _set(monkeypatch)
    pop = _Popen()
    companion.ensure(now=1000.0, popen=pop, is_down=DOWN)
    # (the window is now held by the start's own lease, on disk so a CB restart keeps it: test_companion_lease.py)
    assert companion.ensure(now=1000.0 + config.COMPANION_RESTART_S - 1, popen=pop, is_down=DOWN) == {
        "skipped": "starting"}
    assert len(pop.calls) == 1
    companion.ensure(now=1000.0 + config.COMPANION_RESTART_S, popen=pop, is_down=DOWN)
    assert len(pop.calls) == 2


def test_a_listening_probe_doesnt_use_up_the_window(monkeypatch):
    """Up at the serve's start, crashed a second later: the first refused request brings it back (mizar)."""
    _set(monkeypatch)
    pop = _Popen()
    companion.ensure(now=1000.0, popen=pop, is_down=UP)
    companion.ensure(now=1001.0, popen=pop, is_down=DOWN)
    assert len(pop.calls) == 1


def test_asks_at_once_start_it_once(monkeypatch):
    """The serve's start and a burst of refused /tni/ sub-requests, all while the first probe is pending (mizar):
    one start, the others skip."""
    _set(monkeypatch)
    pop, gate, entered = _Popen(), threading.Event(), threading.Event()

    def slow_down():
        entered.set()
        gate.wait(5)
        return True

    first = threading.Thread(target=companion.ensure, kwargs={"now": 1000.0, "popen": pop, "is_down": slow_down})
    first.start()
    entered.wait(5)
    others = [companion.ensure(now=1000.0, popen=pop, is_down=DOWN) for _ in range(20)]
    gate.set()
    first.join(5)
    assert len(pop.calls) == 1
    assert all(o == {"skipped": "another ask in flight"} for o in others)


def test_a_command_that_wont_start_is_an_error_with_a_remedy_and_holds_the_window(monkeypatch):
    _set(monkeypatch)
    got = companion.ensure(now=1000.0, popen=_Popen(fail=True), is_down=DOWN)
    assert got["code"] == "companion_start_failed" and "COMMAND_BRIDGE_COMPANION_CMD" in got["remedy"]
    assert companion.ensure(now=1010.0, popen=_Popen(), is_down=DOWN) == {"skipped": "started recently"}


# ------------------------------------------------------------------ the probe: dead, not slow


def _listener():
    """A socket that accepts connections and never answers them: a busy server."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(8)
    return s, f"http://127.0.0.1:{s.getsockname()[1]}"


def test_a_server_that_accepts_and_never_answers_is_not_down():
    """His start command kills whatever holds the port: a busy TNI must never read as down (mizar)."""
    s, url = _listener()
    try:
        assert companion.down(url, timeout=2.0) is False
    finally:
        s.close()


def test_a_refused_port_is_down():
    s, url = _listener()
    s.close()
    assert companion.down(url, timeout=5.0) is True


def test_a_connect_that_times_out_is_not_down(monkeypatch):
    def hang(*a, **k):
        raise TimeoutError("timed out")
    monkeypatch.setattr(companion.socket, "create_connection", hang)
    assert companion.down("http://127.0.0.1:8790") is False


# ------------------------------------------------------------------ the server's two asks


def test_a_real_serve_asks_at_its_start_and_a_built_app_never_does(monkeypatch):
    asked = []
    monkeypatch.setattr(companion, "ensure", lambda: asked.append(1) or {"skipped": "listening"})

    async def run(port):
        await server._start_companion(cast(Any, {"port": port}))   # only `app.get("port")` is read
        await asyncio.sleep(0.05)

    asyncio.run(run(None))
    assert asked == [] and companion.STATE["on"] is False
    asyncio.run(run(8765))
    assert asked == [1] and companion.STATE["on"] is True


def test_the_start_hook_is_registered():
    app = server.build_app(session="companion-test", token="t")
    assert server._start_companion in app.on_startup


def test_a_refused_tni_request_asks_only_on_a_serve_and_still_answers_at_once(monkeypatch):
    asked, gate = [], threading.Event()

    def ensure():
        gate.wait(2)      # a slow probe: the request mustn't wait for it
        asked.append(1)
        return {"skipped": "listening"}

    monkeypatch.setattr(companion, "ensure", ensure)
    req = type("R", (), {"method": "GET", "path": server.TNI_PREFIX + "world"})()

    async def refused():
        resp = server._tni_down(cast(Any, req))   # only `method` and `path` are read
        gate.set()
        await asyncio.sleep(0.1)
        return resp

    assert asyncio.run(refused()).status == 503 and asked == []
    gate.clear()
    companion.STATE["on"] = True
    resp = asyncio.run(refused())
    assert resp.status == 503 and asked == [1]


# ------------------------------------------------------------------ hung, not busy (JJ)


def _looks(*seen):
    it = iter(seen)
    return lambda: next(it)


def _watch(times, seen, pop):
    look = _looks(*seen)
    return [companion.watch_once(now=t, popen=pop, look=look, sleep=lambda s: None) for t in times]


SPAN = companion.HUNG_MIN_S / (companion.HUNG_PROBES - 1)   # three looks, first to last exactly HUNG_MIN_S


def test_silent_three_looks_over_a_minute_is_hung_and_starts_it(monkeypatch):
    """A TNI that holds its port and answers nothing: his start command replaces it."""
    _set(monkeypatch)
    pop = _Popen()
    got = _watch([1000.0, 1000.0 + SPAN, 1000.0 + 2 * SPAN], ["silent"] * 3, pop)
    assert [g.get("skipped") for g in got[:2]] == ["silent", "silent"]
    assert got[2]["started"] == 4242 and got[2]["hung"] == 3 and len(pop.calls) == 1


def test_three_silences_inside_a_minute_are_not_yet_hung(monkeypatch):
    """A loop blocked for half a minute (a big world, a GC) is busy, not hung: the silences must span HUNG_MIN_S."""
    _set(monkeypatch)
    pop = _Popen()
    got = _watch([1000.0, 1010.0, 1020.0, 1060.0, 1080.0], ["silent"] * 5, pop)
    assert [g.get("skipped") for g in got[:4]] == ["silent"] * 4      # 1010..1060: the last three span 50 s
    assert got[4]["started"] and len(pop.calls) == 1                 # 1020..1080: 60 s


def test_an_answer_between_silences_starts_the_count_over(monkeypatch):
    _set(monkeypatch)
    pop = _Popen()
    t = [1000.0 + i * SPAN for i in range(5)]
    got = _watch(t, ["silent", "silent", "up", "silent", "silent"], pop)
    assert pop.calls == [] and got[2] == {"skipped": "up"} and got[4]["silent"] == 2


def test_a_look_that_cant_say_is_not_a_silence(monkeypatch):
    """A connect that timed out isn't evidence of a hang any more than of a death (DEAD, NOT SLOW)."""
    _set(monkeypatch)
    pop = _Popen()
    _watch([1000.0 + i * SPAN for i in range(4)], ["silent", "unknown", "silent", "silent"], pop)
    assert pop.calls == []


def test_down_goes_to_ensure_and_its_double_check(monkeypatch):
    """A refused port on a watch is a crash the colony tab never asked about (he opens TNI on 8790 too)."""
    _set(monkeypatch)
    pop, confirm = _Popen(), iter([True, True])      # ensure's own two probes, CONFIRM_S apart
    monkeypatch.setattr(companion, "down", lambda *a, **k: next(confirm))
    got = companion.watch_once(now=1000.0, popen=pop, look=lambda: "down", sleep=lambda s: None)
    assert got["started"] == 4242


def test_a_new_one_still_coming_up_is_never_counted(monkeypatch):
    """TNI takes ~25 s to listen after a start (mizar): silences inside COMPANION_RESTART_S don't count."""
    _set(monkeypatch)
    pop = _Popen()
    companion.STATE["last"] = 1000.0
    w = config.COMPANION_RESTART_S
    got = _watch([1000.0 + w - 2, 1000.0 + w - 1, 1000.0 + w, 1000.0 + w + SPAN], ["silent"] * 4, pop)
    assert [g.get("skipped") for g in got] == ["started recently", "started recently", "silent", "silent"]
    assert pop.calls == []


def test_after_a_hung_start_the_count_starts_over(monkeypatch):
    _set(monkeypatch)
    pop = _Popen()
    _watch([1000.0, 1000.0 + SPAN, 1000.0 + 2 * SPAN], ["silent"] * 3, pop)
    assert companion.STATE["silent"] == []
    after = 1000.0 + 2 * SPAN + config.COMPANION_RESTART_S
    got = _watch([after, after + SPAN], ["silent"] * 2, pop)
    assert len(pop.calls) == 1 and got[1]["silent"] == 2


def test_unset_never_looks(monkeypatch):
    _set(monkeypatch, "")
    looked = []
    got = companion.watch_once(now=1000.0, popen=_Popen(), look=lambda: looked.append(1) or "silent")
    assert got == {"skipped": "no companion set"} and looked == []


def test_the_probe_reads_silent_up_down_and_unknown(monkeypatch):
    s, url = _listener()                      # accepts, never answers
    try:
        assert companion.probe(url, answer_s=0.3) == "silent"
    finally:
        s.close()
    assert companion.probe(url) == "down"

    s, url = _listener()                      # answers with an error: still alive

    def answer():
        conn, _ = s.accept()
        conn.recv(1024)
        conn.sendall(b"HTTP/1.1 500 Internal Server Error\r\n\r\n")
        conn.close()
    t = threading.Thread(target=answer)
    t.start()
    try:
        assert companion.probe(url, answer_s=5.0) == "up"
    finally:
        t.join(5)
        s.close()

    def hang(*a, **k):
        raise TimeoutError("timed out")
    monkeypatch.setattr(companion.socket, "create_connection", hang)
    assert companion.probe(url) == "unknown"


def test_a_serve_watches_its_companion_and_stops_watching_on_cleanup(monkeypatch):
    looks = []
    monkeypatch.setattr(companion, "ensure", lambda: {"skipped": "listening"})
    monkeypatch.setattr(companion, "watch_once", lambda: looks.append(1) or {"skipped": "up"})
    monkeypatch.setattr(companion, "HUNG_CHECK_S", 0.01)
    told = []
    monkeypatch.setattr(server, "_tell_companion_down", lambda states: told.append([s.session for s in states]))
    hub = type("H", (), {"sessions": {"main": type("S", (), {"session": "main"})()}})()

    async def run():
        app: dict[str, Any] = {"port": 8765, "state": type("B", (), {"hub": hub})()}
        await server._start_companion(cast(Any, app))
        await asyncio.sleep(0.1)
        await server._stop_companion(cast(Any, app))
        n = len(looks)
        await asyncio.sleep(0.05)
        return n, app["companion_task"].done()

    n, done = asyncio.run(run())
    assert n >= 2 and done and len(looks) == n
    assert told and all(t == ["main"] for t in told)       # after every look, each session may hear it gave up
    app = server.build_app(session="companion-test", token="t")
    assert server._stop_companion in app.on_cleanup


# ------------------------------------------------------------------ paused on purpose (vela)


@pytest.fixture
def _dir(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path / "sessions"))
    return tmp_path / "sessions"


def test_paused_nothing_starts_it_and_nothing_probes(monkeypatch, _dir):
    """A demo or he stopped TNI on purpose: neither the refused-request ask nor the watch brings it back."""
    _set(monkeypatch)
    companion.pause()
    pop, probed = _Popen(), []
    assert companion.ensure(now=1000.0, popen=pop, is_down=lambda: probed.append(1) or True) == {"skipped": "paused"}
    assert companion.watch_once(now=1000.0, popen=pop, look=lambda: probed.append(1) or "down") == {
        "skipped": "paused"}
    assert pop.calls == [] and probed == []


def test_resume_lets_the_next_look_start_it(monkeypatch, _dir):
    _set(monkeypatch)
    companion.pause()
    assert companion.resume()["paused"] is False
    assert companion.ensure(now=1000.0, popen=_Popen(), is_down=DOWN)["started"] == 4242
    assert companion.resume()["paused"] is False          # resuming twice is fine


def test_the_pause_is_a_file_so_a_restart_keeps_it(monkeypatch, _dir):
    """A CB restart is a new process: the pause must be on disk, where the session directory is."""
    _set(monkeypatch)
    got = companion.pause()
    assert (_dir / companion.PAUSE_FILE).exists() and got["marker"] == str(_dir / companion.PAUSE_FILE)
    monkeypatch.setattr(companion, "STATE", {"on": True, "last": float("-inf"), "pid": None, "silent": []})
    assert companion.ensure(now=1000.0, popen=_Popen(), is_down=DOWN) == {"skipped": "paused"}


def test_a_pause_written_while_an_ask_probes_still_wins(monkeypatch, _dir):
    """ensure's two probes are CONFIRM_S apart: a pause in that gap must stop the start, and not use the window."""
    _set(monkeypatch)
    pop, n = _Popen(), []

    def down_then_pause():
        n.append(1)
        if len(n) == 2:
            companion.pause()
        return True
    assert companion.ensure(now=1000.0, popen=pop, is_down=down_then_pause) == {"skipped": "paused"}
    assert pop.calls == [] and companion.STATE["last"] == float("-inf")


def test_paused_the_silences_are_forgotten(monkeypatch, _dir):
    """Paused across a hang, then resumed: the old silences mustn't restart it on the first look after."""
    _set(monkeypatch)
    pop = _Popen()
    _watch([1000.0, 1000.0 + SPAN], ["silent"] * 2, pop)
    companion.pause()
    companion.watch_once(now=1000.0 + 1.5 * SPAN, popen=pop, look=lambda: "silent")
    companion.resume()
    got = companion.watch_once(now=1000.0 + 2 * SPAN, popen=pop, look=lambda: "silent")
    assert pop.calls == [] and got["silent"] == 1


def test_the_cli_pauses_resumes_and_reports(monkeypatch, _dir, capsys):
    from command_bridge import cli
    for action, want in (("pause", True), ("status", True), ("resume", False), ("status", False)):
        got = cli.cmd_companion(type("A", (), {"action": action})())
        assert got["paused"] is want, action


def _status(monkeypatch):
    from command_bridge import cli
    monkeypatch.setattr(cli, "_request", lambda session, path: {"running": True})
    monkeypatch.setattr(cli, "read_runtime", lambda session: None)
    args = type("A", (), {"session": "main", "lane": "", "debug": False, "phone": False, "canvas": False})()
    return cli.cmd_status(args)


def test_status_says_paused_since_when_and_nothing_otherwise(monkeypatch, _dir):
    """mizar: a plant that dropped the status line stayed green, so it is pinned on `status` itself."""
    assert "companion" not in _status(monkeypatch)
    companion.pause()
    got = _status(monkeypatch)["companion"]
    assert re.fullmatch(r"paused since \d\d:\d\d", got)
    companion.resume()
    assert "companion" not in _status(monkeypatch)


# ------------------------------------------------------------------ give up, and say so (mizar)


def _never_answers(monkeypatch, pop, times):
    """Every look refused, each start never comes up (a TNI started by hand holds the port where serve.ps1 can't see)."""
    monkeypatch.setattr(companion, "down", lambda *a, **k: True)
    return [companion.watch_once(now=t, popen=pop, look=lambda: "down", sleep=lambda s: None) for t in times]


EVERY = config.COMPANION_RESTART_S + 1


def test_three_starts_with_no_answer_then_it_gives_up_and_says_so_once(monkeypatch):
    _set(monkeypatch)
    pop = _Popen()
    got = _never_answers(monkeypatch, pop, [1000.0 + i * EVERY for i in range(6)])
    assert len(pop.calls) == companion.MAX_UNANSWERED == 3
    assert [g.get("skipped") for g in got[3:]] == ["gave up"] * 3
    assert companion.news() == {"since": 1000.0 + 3 * EVERY, "starts": 3}
    assert companion.news() is not None                 # until it reaches a liaison
    companion.told()
    assert companion.news() is None                     # then once per giving up


def test_an_answer_between_starts_starts_the_count_over(monkeypatch):
    _set(monkeypatch)
    pop = _Popen()
    _never_answers(monkeypatch, pop, [1000.0, 1000.0 + EVERY])
    companion.watch_once(now=1000.0 + 2 * EVERY, popen=pop, look=lambda: "up")
    _never_answers(monkeypatch, pop, [1000.0 + 3 * EVERY + i * EVERY for i in range(3)])
    assert len(pop.calls) == 5 and companion.news() is None


def test_a_pause_forgives_it_so_resume_tries_again(monkeypatch, _dir):
    _set(monkeypatch)
    pop = _Popen()
    _never_answers(monkeypatch, pop, [1000.0 + i * EVERY for i in range(4)])
    assert companion.STATE["gave_up"] is not None
    companion.pause()
    companion.watch_once(now=1000.0 + 4 * EVERY, popen=pop, look=lambda: "down")
    companion.resume()
    got = _never_answers(monkeypatch, pop, [1000.0 + 5 * EVERY])
    assert got[0]["started"] and len(pop.calls) == 4


def test_a_quick_pause_and_resume_between_two_looks_still_forgives(monkeypatch, _dir):
    """mizar: both calls inside one 30 s gap, so no look ever saw the pause; it stayed given up forever."""
    _set(monkeypatch)
    pop = _Popen()
    _never_answers(monkeypatch, pop, [1000.0 + i * EVERY for i in range(4)])
    assert companion.STATE["gave_up"] is not None
    companion.pause()
    companion.resume()
    got = _never_answers(monkeypatch, pop, [1000.0 + 4 * EVERY])
    assert got[0]["started"] and len(pop.calls) == 4
    assert not (_dir / companion.RETRY_FILE).exists()     # taken, so it forgives once


def test_a_quick_pause_and_resume_forgives_a_hung_one_too(monkeypatch, _dir):
    """Given up on a companion that holds the port and never answers: the watch's own ask (no refused port, so no
    `ensure`) must take the retry marker too."""
    _set(monkeypatch)
    pop = _Popen()
    companion.STATE.update(gave_up=1000.0, unanswered=3)
    companion.pause()
    companion.resume()
    got = _watch([2000.0, 2000.0 + SPAN, 2000.0 + 2 * SPAN], ["silent"] * 3, pop)
    assert got[2]["started"] and len(pop.calls) == 1


def test_with_no_liaison_on_nothing_is_marked_told_so_one_turned_on_later_hears_it(monkeypatch):
    """mizar: news() marked itself told even when nobody was there to hear it."""
    queued = []
    monkeypatch.setattr(server, "queue_alerts", lambda state, new: queued.append(new))
    companion.STATE.update(gave_up=1793740000.0, unanswered=3, told=False)
    alone = cast(Any, type("S", (), {"liaisons": {}, "teams": None})())
    server._tell_companion_down([alone])
    assert queued == [] and companion.STATE["told"] is False
    led = cast(Any, type("S", (), {"liaisons": {"magnus": []}, "teams": None})())
    server._tell_companion_down([led])
    assert len(queued) == 1 and companion.STATE["told"] is True


def test_a_pause_seen_by_a_refused_tab_request_forgives_too(monkeypatch, _dir):
    """The colony tab's ask (ensure) may be the first to meet the pause, not the watch."""
    _set(monkeypatch)
    pop = _Popen()
    _never_answers(monkeypatch, pop, [1000.0 + i * EVERY for i in range(4)])
    companion.pause()
    assert companion.ensure(now=1000.0 + 4 * EVERY, popen=pop, is_down=DOWN) == {"skipped": "paused"}
    companion.resume()
    assert companion.ensure(now=1000.0 + 5 * EVERY, popen=pop, is_down=DOWN)["started"]


def test_the_alert_goes_to_the_liaison_wakes_its_watch_and_holds_while_given_up(monkeypatch):
    from command_bridge import alerts
    companion.STATE.update(gave_up=1793740000.0, unanswered=3)
    [a] = alerts.companion_down({"magnus": []}, None, {"since": 1793740000.0, "starts": 3}, 1793740100.0)
    assert a["lead"] == "magnus" and a["kind"] in alerts.WAKE_KINDS and "3 starts" in a["text"]
    assert alerts.Tracker().current(a)
    companion._forgive()
    assert not alerts.Tracker().current(a)               # it answered: the alert is stale at take
    assert alerts.companion_down({}, None, {"since": 1793740000.0, "starts": 3}, 1793740100.0) == []


def test_the_serve_tells_each_session_once(monkeypatch):
    queued = []
    monkeypatch.setattr(server, "queue_alerts", lambda state, new: queued.append((state, new)))
    s = cast(Any, type("S", (), {"liaisons": {"magnus": []}, "teams": None})())   # only these two are read
    server._tell_companion_down([s])
    assert queued == []
    companion.STATE.update(gave_up=1793740000.0, unanswered=3, told=False)
    server._tell_companion_down([s])
    server._tell_companion_down([s])
    assert len(queued) == 1 and queued[0][1][0]["kind"] == "companion_down"


def test_the_setting_is_registered_and_described():
    row = next(s for s in config.SETTINGS if s["key"] == "COMMAND_BRIDGE_COMPANION_CMD")
    assert "COMMAND_BRIDGE_TNI_URL" in row["what"] and row["resolve"]() == ""


# ------------------------------------------------------------------ a start that says no, heard at once (regulus)
# TNI's serve.ps1 now refuses a build older than its source (exit 2, the reason on stderr; live TNI ran a 16:10 build
# under the merge). The start used to throw stderr away and never wait, so a refusal read as a TNI
# that never came up: three starts a minute apart, then a generic "gave up", the reason lost.

STALE = "refused: the build (2026-11-14 16:10:36) is older than 1 source file(s), newest src\\server\\main.ts. Run npm run build"

T0 = 1793740000.0     # (an alert's time is formatted as local time: an epoch near 0 is out of range on Windows)


class _Exits:
    """A start command whose stderr pipe holds `err` and which exits `code` (`wait` a stand-in: may block or time out)."""

    def __init__(self, code, err="", wait=None):
        self.calls, self.code, self.err, self.wait = [], code, err, wait

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        code, wait = self.code, self.wait
        return type("P", (), {"pid": 4242, "stderr": io.BytesIO(self.err.encode("utf-8")),
                              "wait": lambda self, timeout=None: wait(timeout) if wait else code})()


def _start_and_reap(monkeypatch, pop, now=T0):
    got = companion.ensure(now=now, popen=pop, is_down=DOWN)
    t = companion.STATE.get("reaping")
    if t is not None:
        t.join(5)
    return got


def test_a_refused_start_is_told_at_once_quoting_its_reason_and_never_retried(monkeypatch):
    _set(monkeypatch)
    pop = _Exits(companion.REFUSED_EXIT, STALE)
    assert _start_and_reap(monkeypatch, pop)["started"]
    news = companion.news()
    assert news is not None and news["refused"] is True and news["code"] == 2 and STALE in news["text"]
    assert companion.ensure(now=T0 + EVERY, popen=pop, is_down=DOWN) == {"skipped": "gave up", "starts": 3}
    assert len(pop.calls) == 1                            # a stale build won't fix itself: no second start
    from command_bridge import alerts
    [a] = alerts.companion_down({"magnus": []}, None, news, T0 + 5)
    assert "refused" in a["text"] and STALE in a["text"] and "npm run build" in a["next"]
    assert alerts.Tracker().current(a)
    companion.told()
    assert companion.news() is None                       # told once


def test_a_refusal_says_how_many_starts_were_made_not_the_giving_ups_ceiling(monkeypatch):
    """mizar's live run (vela): one refused start, and the alert said starts 3, the count a refusal sets so no
    ask retries it. It says the starts actually made. (Ported from companion-refusal-alert 21719a1.)"""
    _set(monkeypatch)
    _start_and_reap(monkeypatch, _Exits(companion.REFUSED_EXIT, STALE))
    news = companion.news()
    assert news is not None and news["starts"] == 1
    from command_bridge import alerts
    [a] = alerts.companion_down({"magnus": []}, None, news, T0 + 5)
    assert "3" not in str(a.get("starts", "")) and "3 starts" not in a["text"]


def test_any_other_failed_start_is_told_at_once_with_its_text_and_still_retried(monkeypatch):
    _set(monkeypatch)
    pop = _Exits(1, "Get-NetTCPConnection : access denied")
    assert _start_and_reap(monkeypatch, pop)["started"]
    news = companion.news()
    assert news is not None and news["refused"] is False and news["code"] == 1 and "access denied" in news["text"]
    from command_bridge import alerts
    [a] = alerts.companion_down({"magnus": []}, None, news, T0 + 5)
    assert "exit 1" in a["text"] and "access denied" in a["text"]
    assert alerts.Tracker().current(a)
    companion.told()
    assert companion.news() is None
    assert _start_and_reap(monkeypatch, pop, now=T0 + EVERY)["started"]   # a port race can clear: it tries again
    assert len(pop.calls) == 2


def test_a_start_that_exits_0_tells_nothing(monkeypatch):
    _set(monkeypatch)
    _start_and_reap(monkeypatch, _Exits(0, "started node 1 (wrapper 2)"))
    assert companion.news() is None


def test_an_answer_forgives_a_failed_start_and_its_alert_goes_stale(monkeypatch):
    _set(monkeypatch)
    _start_and_reap(monkeypatch, _Exits(1, "boom"))
    news = companion.news()
    assert news is not None
    from command_bridge import alerts
    [a] = alerts.companion_down({"magnus": []}, None, news, T0 + 5)
    companion.watch_once(now=T0 + EVERY, popen=_Popen(), look=lambda: "up")
    assert not alerts.Tracker().current(a) and companion.news() is None


def test_the_start_keeps_its_stderr_not_devnull(monkeypatch):
    """Today's silent case at its root: the reason a start gave was written to DEVNULL."""
    _set(monkeypatch)
    pop = _Popen()
    companion.ensure(now=T0, popen=pop, is_down=DOWN)
    assert pop.calls[0][1]["stderr"] is subprocess.PIPE


def test_a_start_still_running_past_the_wait_tells_nothing(monkeypatch):
    """mizar: a start command that is the long-running app itself never exits; nothing is told, nothing waits."""
    _set(monkeypatch)

    def still_running(timeout):
        raise subprocess.TimeoutExpired("serve", timeout)
    _start_and_reap(monkeypatch, _Exits(None, "", wait=still_running))
    assert companion.news() is None and companion.STATE.get("exit") is None


def test_its_stderr_is_drained_for_its_life_and_only_the_tail_is_held(monkeypatch):
    """mizar: a long-running start writing to stderr all day must not grow anything; the alert gets the end."""
    big = io.BytesIO(b"x" * 1_000_000 + b"\nthe last words")
    tail = companion._Tail(big)
    assert tail.done.wait(5)
    assert len(tail.buf) <= 4 * companion.EXIT_TEXT_MAX and tail.text().endswith("the last words")


def test_a_refusal_that_lands_while_paused_is_kept_not_told_and_the_resume_forgives_it(monkeypatch, _dir):
    """mizar: started, then paused before its exit came back."""
    _set(monkeypatch)
    go = threading.Event()

    def exits_later(timeout):
        go.wait(5)
        return companion.REFUSED_EXIT
    pop = _Exits(companion.REFUSED_EXIT, STALE, wait=exits_later)
    assert companion.ensure(now=T0, popen=pop, is_down=DOWN)["started"]
    companion.pause()
    go.set()
    companion.STATE["reaping"].join(5)
    assert companion.STATE["exit"]["code"] == 2 and companion.news() is None      # kept, not told
    companion.resume()
    assert companion.ensure(now=T0 + EVERY, popen=pop, is_down=DOWN)["started"]   # forgiven: tried again
    assert len(pop.calls) == 2


# ------------------------------------------------------------------ a companion that answers but isn't caught up (vela)
# TNI's follower can answer while its gatherer side hasn't caught up (its /follow: ready false, seq N of target M, since T),
# serving the file reader's view meanwhile. Past BEHIND_S the liaison hears it once, quoting N of M and since; caught up
# clears it.

def _follow(ready: bool, seq: int = 2, target: int | None = 3, since: float | None = T0):
    return lambda: {"ready": ready, "seq": seq, "target": target, "since": since}


def test_up_but_not_caught_up_past_two_minutes_tells_the_liaison_once_quoting_how_far(monkeypatch):
    _set(monkeypatch)
    pop = _Popen()
    companion.watch_once(now=T0 + 60, popen=pop, look=lambda: "up", follow=_follow(False))
    assert companion.news() is None                                   # (a minute: still catching up)
    companion.watch_once(now=T0 + companion.BEHIND_S + 1, popen=pop, look=lambda: "up", follow=_follow(False))
    news = companion.news()
    assert news is not None and news["behind"] is True and (news["seq"], news["target"]) == (2, 3) and news["since"] == T0
    from command_bridge import alerts
    [a] = alerts.companion_down({"magnus": []}, None, news, T0 + companion.BEHIND_S + 5)
    assert "not caught up" in a["text"] and "2 of 3" in a["text"]
    assert alerts.Tracker().current(a)
    companion.told()
    assert companion.news() is None and pop.calls == []              # told once, and nothing restarted
    companion.watch_once(now=T0 + 300, popen=pop, look=lambda: "up", follow=_follow(True, since=None))
    assert not alerts.Tracker().current(a) and companion.news() is None   # caught up: cleared


def test_a_follow_that_cant_be_read_tells_nothing(monkeypatch):
    _set(monkeypatch)
    companion.watch_once(now=T0 + 600, popen=_Popen(), look=lambda: "up", follow=lambda: None)
    assert companion.news() is None


def test_a_companion_with_no_target_to_wait_for_tells_nothing(monkeypatch):
    """No snapshot named a seq (the quiet rule decides): nothing to quote, so nothing to tell."""
    _set(monkeypatch)
    companion.watch_once(now=T0 + 600, popen=_Popen(), look=lambda: "up", follow=_follow(False, target=None))
    assert companion.news() is None


# ------------------------------------------------------------------ its stderr's reader lives as long as it does (mizar, F1)
# With the server reading the start command's stderr, the pipe's reading end died with the server: a start command that IS
# the long-running app got EPIPE on its next write after a Command Bridge restart. The start command now runs under
# companion_run.py, a process of its own that reads its stderr for its whole life and hands only the end back.

RUNNER = str(Path(companion.__file__).with_name("companion_run.py"))


def test_the_start_command_runs_under_its_own_reader(monkeypatch):
    _set(monkeypatch)
    pop = _Popen()
    got = companion.ensure(now=T0, popen=pop, is_down=DOWN)
    argv, kw = pop.calls[0]
    # (the base interpreter, vela: a venv's python.exe is a launcher, so runner_pid named it, not the runner;
    # the runner is stdlib only, run by its path, so it needs no venv)
    # (-I, vela: isolated, so a command_bridge/signal.py or queue.py beside it can never shadow the stdlib)
    assert argv[:3] == [getattr(sys, "_base_executable", sys.executable), "-I", RUNNER]
    assert re.search(r"pwsh", argv[3], re.I) and argv[4:] == ["-NoProfile", "-File", "D:/my tni/scripts/serve.ps1", "-PrivateArt", "D:/art"]
    assert got["argv"] == argv[3:]                        # (what status and the stamp show: his command, not the runner)


def test_a_long_running_start_writes_on_after_the_server_that_started_it_is_gone():
    """The reader of the server's end gone (closed at once): the child still writes its stderr to the end and exits with
    its own code, not a broken pipe's."""
    r, w = os.pipe()
    os.close(r)                                           # (the server, gone)
    child = [sys.executable, "-c", "import sys, time\nfor _ in range(20):\n    sys.stderr.write('x' * 100 + '\\n'); sys.stderr.flush(); time.sleep(0.02)\nsys.exit(3)"]
    with os.fdopen(w, "wb") as out:
        assert companion_run.run(child, out) == 3


def test_the_runner_hands_back_the_end_of_its_stderr_and_its_code():
    out = io.BytesIO()
    out.close = lambda: None                              # (kept readable for the check)
    child = [sys.executable, "-c", "import sys\nsys.stderr.write('y' * 5000 + '\\nrefused: build older than source')\nsys.exit(2)"]
    assert companion_run.run(child, out) == 2
    said = out.getvalue().decode()
    assert said.endswith("refused: build older than source") and len(said) <= companion_run.EXIT_TEXT_MAX


def test_the_runner_says_its_childs_pid_as_it_starts_it():
    out, pid_out = io.BytesIO(), io.BytesIO()
    out.close = lambda: None
    pid_out.close = lambda: None
    # (the base interpreter: a venv's python.exe on Windows is a launcher that runs it as a second process)
    child = [getattr(sys, "_base_executable", sys.executable), "-c", "import os, sys\nsys.stderr.write(str(os.getpid()))"]
    assert companion_run.run(child, out, pid_out) == 0
    said = pid_out.getvalue().decode()
    assert said.endswith("\n") and int(said) == int(out.getvalue().decode()) != os.getpid()


def test_a_command_that_cant_start_is_a_failed_start_with_its_reason():
    out = io.BytesIO()
    out.close = lambda: None
    assert companion_run.run(["no-such-command-anywhere-xyz"], out) == companion_run.NOT_STARTED_EXIT
    assert "no-such-command-anywhere-xyz" in out.getvalue().decode()


# ------------------------------------------------------------------ one failure, told once (mizar, F2)
# A start that failed the same way on every retry alerted the liaison each time, and again at the giving up: the first
# exit is told, and after it only a changed code or text.

def test_the_same_failure_on_every_retry_is_told_once_and_the_giving_up_with_it(monkeypatch):
    _set(monkeypatch)
    pop = _Exits(1, "Get-NetTCPConnection : access denied")
    told = 0
    for i in range(companion.MAX_UNANSWERED + 1):
        _start_and_reap(monkeypatch, pop, now=T0 + i * EVERY)
        if companion.news() is not None:
            told += 1
            companion.told()
    assert companion.STATE.get("gave_up") is not None and told == 1


def test_a_changed_failure_is_told_again(monkeypatch):
    _set(monkeypatch)
    _start_and_reap(monkeypatch, _Exits(1, "access denied"))
    assert companion.news() is not None
    companion.told()
    _start_and_reap(monkeypatch, _Exits(1, "access denied"), now=T0 + EVERY)
    assert companion.news() is None
    _start_and_reap(monkeypatch, _Exits(1, "port 8790 in use"), now=T0 + 2 * EVERY)
    news = companion.news()
    assert news is not None and "port 8790" in news["text"]


def test_a_failure_whose_text_differs_only_in_its_numbers_is_the_same_failure(monkeypatch):
    """vela (R2): a node crash trace carries a time, a pid and addresses that change every start; compared
    exactly, it alerted on every retry. Digit and hex runs are masked for the comparison; the alert keeps the first text."""
    _set(monkeypatch)
    _start_and_reap(monkeypatch, _Exits(1, "crashed 2026-11-18T10:09:05 pid 4242 at 0x7ffe12ab: listen EADDRINUSE"))
    news = companion.news()
    assert news is not None
    companion.told()
    _start_and_reap(monkeypatch, _Exits(1, "crashed 2026-11-18T10:10:07 pid 5151 at 0x7ffe90cd: listen EADDRINUSE"), now=T0 + EVERY)
    assert companion.news() is None
    _start_and_reap(monkeypatch, _Exits(3, "crashed 2026-11-18T10:11:09 pid 6262 at 0x7ffe00ef: listen EADDRINUSE"), now=T0 + 2 * EVERY)
    assert companion.news() is not None                  # (another code is another failure)


def test_a_repeat_keeps_the_first_alert_current(monkeypatch):
    _set(monkeypatch)
    from command_bridge import alerts
    _start_and_reap(monkeypatch, _Exits(1, "boom"))
    news = companion.news()
    assert news is not None
    [a] = alerts.companion_down({"magnus": []}, None, news, T0 + 5)
    companion.told()
    _start_and_reap(monkeypatch, _Exits(1, "boom"), now=T0 + EVERY)
    assert alerts.Tracker().current(a)
