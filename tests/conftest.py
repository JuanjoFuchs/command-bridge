import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts/ too, last: a test that loads a script by path (test_layout_harness, test_tnitab_source...) runs that script's
# `import browser_low`, which a script run directly finds beside itself (scripts/browser_low.py)
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import pytest

from command_bridge import config


def _never_the_same(clock):
    """`clock`, but a reading that did not move is a microsecond later than the last one."""
    last = 0.0

    def read() -> float:
        nonlocal last
        now = clock()
        last = now if now > last or now < last - 1 else last + 1e-6      # a real step back is let through
        return last

    return read


time.time = _never_the_same(time.time)
"""On Windows before Python 3.13 the clock moves in steps, so two replies said in one test could read the same time, and which
was said first was a guess: the tests of their order failed there by chance. In use, each comes from a command of its own.
What the server must do when the clock has NOT moved is a test of its own, which holds it still
(test_a_half_reply_comes_again_on_a_clock_that_has_not_moved)."""


@pytest.fixture(autouse=True)
def hermetic_settings(tmp_path, monkeypatch):
    """Cut every test off from the developer's real `.env`, real session directory, and from the
    previous test's leftovers.

    Three leaks to close, all of which produce the worst kind of failure — one that depends on who
    is running the suite:

    * `command_bridge/config.py` now loads `<repo>/.env` into os.environ. A suite that reads it would pass or
      fail according to whatever the developer last persisted, so COMMAND_BRIDGE_ENV_FILE is pointed at a
      path that does not exist.
    * `load_env_file` mutates os.environ directly, so a test that triggers a load leaves COMMAND_BRIDGE_*
      variables set for every test that follows. Snapshot and restore them.
    * **COMMAND_BRIDGE_DIR, since spec 011 FR3.** Session isolation used to be OPT-IN (`tmp_sessions`
      below) and that was survivable only because `cmd_say` persisted NOTHING — a test could call it
      with `--session dev` and touch no disk. FR3 gave `cmd_say` and `cmd_watch` a per-session state
      file at `<session_dir>/<session>.watch.json`, so every unisolated test now READS AND WRITES the
      real `sessions/` directory. Both halves of that bite:

      - **Reads make tests order-dependent.** `test_say_refusal.py`'s two CLI-level tests both run
        `say --session dev`; the second one saw the `next_branch` memo the first one had just left
        behind and got FR3's shortened `next` string, so the first test's `"restated" in next`
        assertion passed only on that ordering. A test whose verdict depends on which test ran
        before it is not a test.
      - **Writes corrupt a live conversation.** `sessions/s.watch.json` was observed being rewritten
        at 15:49:54 by a suite run; its `empty_streak` survived only because FR3's writer is
        read-modify-write. A suite must never be able to reach into a session a human is mid-sentence
        in.

      Isolation therefore belongs here, autouse, next to the other two — not in a fixture a test has
      to remember to ask for. `tmp_sessions` keeps working unchanged: it points at the same
      `tmp_path / "sessions"`, so opting in now only adds the mkdir.
    """
    monkeypatch.setenv("COMMAND_BRIDGE_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path / "sessions"))
    before = {k: v for k, v in os.environ.items() if k.startswith("COMMAND_BRIDGE_")}
    config._LOAD_REPORT = {}
    yield
    for key in [k for k in os.environ if k.startswith("COMMAND_BRIDGE_")]:
        if key not in before:
            del os.environ[key]
    os.environ.update(before)
    config._LOAD_REPORT = {}


def pytest_configure(config):
    config.addinivalue_line("markers", "voice_check: run with the real COMMAND_BRIDGE_VOICE_CHECK, so the test may "
                                       "warm its ONNX model (a model load, heavy); a light run deselects them with "
                                       "-m 'not voice_check'")
    config.addinivalue_line("markers", "page_script: in a file that runs pieces of the page under node (set by the "
                                       "file's text, never by hand); run them all after a change to a page")


def pytest_collection_modifyitems(items):
    runs_node: dict = {}
    for item in items:
        if item.path not in runs_node:
            text = item.path.read_text(encoding="utf-8")
            runs_node[item.path] = 'which("node")' in text or '["node", "-' in text
        if runs_node[item.path]:
            item.add_marker(pytest.mark.page_script)


@pytest.fixture(autouse=True)
def page_standins_whole(request, monkeypatch):
    """A script a test hands to node stands in for every name its pieces of the page use (`page_standin`)."""
    import subprocess

    from tests import page_standin
    run = subprocess.run

    def checked(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) > 1 and os.path.basename(str(cmd[0])).split(".")[0] == "node":
            js = cmd[2] if cmd[1] == "-e" and len(cmd) > 2 else kwargs.get("input") if cmd[1] == "-" else ""
            page_standin.refuse_gaps(js or "", request.path.name)
        return run(cmd, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", checked)


@pytest.fixture(autouse=True)
def herdr_exe_fresh():
    """config.herdr_exe keeps its answer per setting, isolation and PATH; a test that fakes `shutil.which` must not get
    an earlier test's answer."""
    from command_bridge import config
    config._HERDR_CACHE.clear()
    yield
    config._HERDR_CACHE.clear()


@pytest.fixture(autouse=True)
def voice_check_off(request, monkeypatch):
    """No test warms the voice-check ONNX model unless it asks (procyon, 2026-11-14; vela 14:02). `cmd_doctor` and
    the server's voice check call `VoiceModel().warm()`, a model load on the CPU, so a "light" run that reached a
    full doctor (test_download.py, test_serve_url_handoff.py) was a heavy run on his working machine. A test that
    needs the real setting carries `@pytest.mark.voice_check`."""
    if request.node.get_closest_marker("voice_check") is None:
        monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CHECK", "0")


@pytest.fixture(autouse=True)
def no_live_gatherer(monkeypatch):
    """Cut every test off from the live agent-state gatherer (127.0.0.1:8792), the board's default source since TNI
    spec 005 stage 2. A board built from whatever the machine's agents did today is not a test. Every test's gatherer
    is the RECORDED one (`tests/fixtures/gatherer-entities-v1.json`), so the default source is the gatherer path
    here too; a test of the fallback makes its fetch fail. The source's memory (the last good document, a fallback's
    back-off) and the board's 1 s cache are reset, so no test inherits another's.

    It can't START the real one either: a server under test that finds no agent state runs COMMAND_BRIDGE_AGENTS_CMD,
    and `test_sessions_side_by_side` started a real `tni-agents` under a fake home, which took
    8792 in a gatherer restart gap and kept TNI down for 5 minutes. A name nothing answers to fails the start
    harmlessly, and a server a test spawns inherits it."""
    import json as _json

    from command_bridge import fleet, gatherer_board
    from tests import gatherer_path
    monkeypatch.setenv("COMMAND_BRIDGE_AGENTS_CMD", "tni-agents-never-started-by-a-test")
    # nor the companion (TNI's page server, companion.py): set but empty, so his .env's line never reaches a test
    # server, which would start a real TNI on 8790 the moment its probe found it in a restart gap
    monkeypatch.setenv("COMMAND_BRIDGE_COMPANION_CMD", "")
    from command_bridge import companion
    monkeypatch.setattr(companion, "STATE", {"on": False, "last": float("-inf"), "pid": None, "silent": [],
                                              "unanswered": 0, "gave_up": None, "told": False})
    doc = gatherer_path.recorded()
    monkeypatch.setattr(gatherer_board, "fetch_entities", lambda timeout=None, held=None: _json.loads(_json.dumps(doc)))
    monkeypatch.setattr(fleet, "_SOURCE", {"last": None, "down_until": 0.0, "error": None})
    monkeypatch.setattr(fleet, "_GDOC", {"doc": None, "at": 0.0, "inflight": False})
    import threading as _threading
    monkeypatch.setattr(fleet, "_GDOC_FIRST", _threading.Event())   # every test starts as a fresh server
    # ...with a fetch thread of its own: the last test's thread, still asleep in a fetch or not yet scheduled on its wake,
    # finds on waking it is no longer the server's and leaves, so it never starts a fetch under this test's stand-ins
    monkeypatch.setattr(fleet, "_GDOC_WORKER", {"thread": None})
    monkeypatch.setattr(fleet, "_GDOC_WAKE", _threading.Event())
    monkeypatch.setattr(gatherer_board, "STREAM", gatherer_board.MessageRing())   # the follower's ring, per test
    monkeypatch.setattr(gatherer_board, "_LANES", {})                             # no lane kept from another test
    monkeypatch.setattr(fleet, "_CACHE", {"ts": 0.0, "hours": None, "data": None})
    monkeypatch.setattr(fleet, "_BUILT", {"key": None, "at": 0.0, "board": None})   # no board kept from another test
    monkeypatch.setattr(fleet, "_GDOC_COUNTS", {"whole": 0, "delta": 0, "unchanged": 0, "failed": 0, "bytes": 0,
                                                 "parse_s": 0.0})                         # counted per test
    monkeypatch.setattr(fleet, "_BOARD_PATHS", {"gatherer_built": 0, "gatherer_reused": 0, "parser": 0})
    worker, wake = fleet._GDOC_WORKER, fleet._GDOC_WAKE
    yield
    # (and this test's fetch thread leaves with it: no longer the server's, woken on its own wake, it leaves at once if
    # idle, or once its fetch ends, so threads don't pile up over the suite)
    thread, worker["thread"] = worker["thread"], None
    wake.set()
    if thread is not None:
        thread.join(1)


@pytest.fixture(autouse=True, scope="module")
def no_canvas_subscriber_left_behind():
    """A test module must leave the canvas's `/events` subscribers as it found them (mizar, 2026-11-13).

    Page tests run the canvas app on a loop they stop at module teardown; stopped without cancelling its tasks,
    the `/events` handler never reached the `finally` that removes its queue, so each such module left one
    behind and a later test counting subscribers failed only after them. Module scope because a module-scoped
    server's handler legitimately lives until that module's teardown, which runs before this check (autouse
    fixtures are set up first, so torn down last). Fix a failure here with `tests.aio_loop.stop_loop`."""
    from command_bridge.canvas import server as canvas

    # Counted as the publisher counts them: a stream's end marks its queue dead, and the count drops it.
    before = canvas.subscriber_count()
    yield
    after = canvas.subscriber_count()
    if after > before:
        del canvas._subscribers[before:]          # so one leaker doesn't fail every module after it
        pytest.fail(f"this module left {after - before} canvas /events subscriber(s) behind "
                    f"({before} -> {after}): stop its server loop with tests.aio_loop.stop_loop", pytrace=False)


@pytest.fixture(params=["fleet", "gatherer"])
def board_source(request):
    """AC7: a fleet test taking this runs twice, once on the board as given and once on the board the gatherer path
    makes from it (`tests/gatherer_path.use_board`)."""
    return request.param


@pytest.fixture(autouse=True)
def no_live_tunnel(monkeypatch):
    """Cut every test off from whatever forwarder happens to be running on this machine.

    `status.phone.ready` now asks ngrok's local agent API whether anything is fronting the port,
    which is the fix for a verdict that could never be true — and it is also a second version of
    the leak `hermetic_settings` closes one fixture above. The suite writes runtime files on the
    DEFAULT port, so on a developer machine with a live tunnel `_phone_reachability("127.0.0.1")`
    correctly answered `ready: true` and failed a test asserting loopback is not phone-ready. The
    test was right and the environment was wrong: a result that depends on whether the author
    happens to be mid-conversation is not a test.

    Off by default, so "no tunnel" is what every test gets unless it says otherwise; the ones
    about detection patch `_ngrok_fronts` or set COMMAND_BRIDGE_PUBLIC_URL themselves.
    """
    from command_bridge import cli

    monkeypatch.setattr(cli, "_ngrok_fronts", lambda port: None)
    monkeypatch.delenv("COMMAND_BRIDGE_PUBLIC_URL", raising=False)
    # An asserted front is checked live by the server (a GET of its /health): never from a test. "Not answering" unless
    # a test says, and no server result left over from another test.
    if hasattr(cli, "_front_check"):
        monkeypatch.setattr(cli, "_front_check", lambda url: False)
    # ...and `doctor`'s own live probe of it (a DNS lookup of the front's name): never from a test either.
    if hasattr(cli, "_front_resolves"):
        monkeypatch.setattr(cli, "_front_resolves", lambda url: False)
    # ...nor what the real Tailscale serves
    from command_bridge import paths
    if hasattr(paths, "serve_config"):
        monkeypatch.setattr(paths, "serve_config", lambda: None)
    # ...nor ask the real Tailscale, nor open a TLS connection to a tailnet IP
    if hasattr(cli, "_tailscale_ips"):
        monkeypatch.setattr(cli, "_tailscale_ips", lambda host: None)
    if hasattr(cli, "_pinned_health"):
        monkeypatch.setattr(cli, "_pinned_health", lambda host, ip, port: False)
    from command_bridge import server as _server
    if hasattr(_server, "FRONT_CHECK"):
        monkeypatch.setattr(_server, "FRONT_CHECK", {})


@pytest.fixture(autouse=True)
def draw_shots(monkeypatch):
    """Stop a `/draw` in any test from launching a real screenshot browser (spec 015, JJ).

    `apply("/draw")` now fires an auto-shot subprocess, so a human draw reaches the agent WITH its
    picture rather than a pointer to run `shot`. That subprocess launches Playwright and expects a
    running server — neither of which a unit test has — so left alone, every draw test would spawn a
    doomed multi-second browser. Replace the spawn with a recorder: the one test that cares reads this
    list to assert the shot fired for the right lane at the path the turn names; every other draw test
    is simply spared the browser.
    """
    from command_bridge.canvas import server as canvas

    calls: list = []
    monkeypatch.setattr(canvas, "_spawn_draw_shot",
                        lambda lane, out, session=None: calls.append((lane, out)))
    return calls


@pytest.fixture(autouse=True)
def legacy_canvas(tmp_path, monkeypatch):
    """Keep spec 022's one-time migration away from the developer's REAL canvas.

    `start_folder` migrates `~/.command-bridge-canvas.json` into the session's lane folders and
    renames it `.migrated`. Under test the session dir is a tmp path, so without this a test that
    calls `init_canvas` would move his real canvas into a directory pytest then deletes."""
    from command_bridge.canvas import folder

    path = tmp_path / "legacy-canvas.json"
    monkeypatch.setattr(folder, "LEGACY_FILE", path)
    return path


@pytest.fixture()
def kokoro_trim(monkeypatch):
    """Give the timed Kokoro path a `kokoro_onnx.trim` when the extra is not installed.

    `_ResidentKokoro.synthesize` imports `kokoro_onnx.trim` inline on the durations path, and the
    word-timing tests drive that path through a fake model. On the CI floor (core deps only — no
    kokoro-onnx) the import raised, so those tests failed on every runner while passing on a
    machine with the extra. Stub ONLY when the real module is absent: where kokoro-onnx is
    installed the tests keep exercising the library's own trim. The stub trims nothing, which is
    what the real trim does to audio with no leading or trailing silence to remove.
    """
    import importlib.util
    import types

    if importlib.util.find_spec("kokoro_onnx") is not None:
        return
    pkg = types.ModuleType("kokoro_onnx")
    trim = types.ModuleType("kokoro_onnx.trim")
    setattr(trim, "trim", lambda samples: (samples, (0, len(samples))))  # noqa: B010
    setattr(pkg, "trim", trim)  # noqa: B010
    monkeypatch.setitem(sys.modules, "kokoro_onnx", pkg)
    monkeypatch.setitem(sys.modules, "kokoro_onnx.trim", trim)


@pytest.fixture()
def tmp_sessions(tmp_path, monkeypatch):
    """Isolate turn logs per test so nothing leaks between them or into the repo.

    Now a formality rather than a defence: `hermetic_settings` above points COMMAND_BRIDGE_DIR at this
    same path for EVERY test, so what this adds is the mkdir and the returned path for tests that
    want to write fixture files into the directory themselves.
    """
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(d))
    return str(d)


@pytest.fixture
def no_stale_closer(monkeypatch):
    """The server's stale close never runs (config.STALE_CLOSE_TICK_S at ten hours), so a stop, mute or switch
    after his page went quiet is the one that closes his open words: its backstop is tested on its own, and its
    reply must name what it flushed. With the closer on, it closes first (test_finished_means_logged).
    Here, not imported from a test file: an import that only names a fixture reads as unused and was tidied away."""
    monkeypatch.setenv("COMMAND_BRIDGE_STALE_CLOSE_TICK_MS", str(10 * 3600 * 1000))
