"""A shell reload is stamped in the timing log, with why.

2026-11-13 15:12:01, JJ on the laptop: *"you didn't focus that frame, so I couldn't see whatever you were
talking about."* A held `say --show` clip had played at 15:11:27 when his orb came on, and at 15:11:32 a
new socket connected: most likely the shell's quiet reload of an update pushed at 14:45, which took away
the canvas the clip had just opened. Nothing stamped a shell reload, so it could only be inferred.

The old page cannot be trusted to send anything as it unloads, so `hardReload(why)` leaves a note in
sessionStorage and the NEW page sends it once its socket is open; the server stamps `shell_reload`.
"""
import asyncio
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import server, timing

SHELL = pathlib.Path(server.WEB_DIR, "shell.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


class _WS:
    async def send_json(self, payload):
        pass


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("shellstamp", token=None)


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: got.append({"stage": stage, **f}))
    return got


def _control(state, ws, msg):
    asyncio.run(server._on_control(state, json.dumps(msg), ws))


@pytest.mark.parametrize("why", sorted(server.SHELL_RELOAD_WHY))
def test_the_server_stamps_a_shell_reload_with_its_reason_and_client(state, stamps, why):
    ws = _WS()
    server._client_connected(state, ws, peer="127.0.0.1")
    _control(state, ws, {"type": "shell_reload", "why": why, "ms": 840})
    rec = [s for s in stamps if s["stage"] == "shell_reload"][-1]
    assert rec["why"] == why and rec["ms"] == 840
    assert rec["client"] == "page" and rec["peer"] == "127.0.0.1"


@pytest.mark.parametrize("why, ms", [("<script>", 5), ("", "x"), (None, -3)])
def test_page_text_never_lands_in_the_log_as_is(state, stamps, why, ms):
    _control(state, _WS(), {"type": "shell_reload", "why": why, "ms": ms})
    rec = [s for s in stamps if s["stage"] == "shell_reload"][-1]
    assert rec["why"] == "unknown" and rec["ms"] >= 0


def test_a_shell_reload_changes_nothing_but_the_log(state, stamps):
    before = (state.channel_open, state.muted, state.capturing)
    _control(state, _WS(), {"type": "shell_reload", "why": "quiet", "ms": 1})
    assert (state.channel_open, state.muted, state.capturing) == before


def test_every_reload_the_shell_makes_names_a_known_reason():
    """Each `hardReload(...)` call passes one of the reasons the server knows, so none stamps "unknown"."""
    import re
    calls = re.findall(r"hardReload\(([^)]*)\)", SHELL)
    named = [c for c in calls if c and not c.startswith("why")]
    assert named, "no hardReload call found"
    assert {c.strip("\"'") for c in named} <= server.SHELL_RELOAD_WHY, named
    assert all(c for c in calls if not c.startswith("why")), "a hardReload() call names no reason"


def _block(src: str, start_marker: str) -> str:
    start = src.index(start_marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _page_kit() -> str:
    """The shell's reload-note code, run as a page would: `PAGE_START` runs the note's lines in document order."""
    lines = SHELL.splitlines()
    key = next(ln for ln in lines if "const RELOAD_KEY" in ln)
    take = next(ln for ln in lines if "let shellReloadNote = takeShellReloadNote()" in ln)
    return "\n".join([
        "const store = {}; const sessionStorage = { getItem: k => (k in store ? store[k] : null),"
        " setItem: (k, v) => { store[k] = String(v); }, removeItem: k => { delete store[k]; } };",
        "const sent = []; const WebSocket = { OPEN: 1 }; let ws = null;",
        "const location = { href: 'http://x/?token=t', replace() {}, reload() {} };",
        "const open = () => { ws = { readyState: 1, send: m => sent.push(JSON.parse(m)) }; };",
        key,
        _block(SHELL, "function takeShellReloadNote("),
        _block(SHELL, "function reportShellReload("),
        _block(SHELL, "function hardReload("),
        "hardReload('quiet');",                             # the old page, as it leaves
        "const PAGE_START = () => { " + take.strip().replace("let ", "globalThis.") + " };",
        "let shellReloadNote = null;",
    ])


def _run(js: str):
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    return json.loads(out.strip().splitlines()[-1])


@needs_node
def test_the_note_survives_the_reload_and_is_sent_once_by_the_new_page():
    got = _run(_page_kit() + "\nPAGE_START(); shellReloadNote = globalThis.shellReloadNote;"
               " open(); reportShellReload(); reportShellReload(); console.log(JSON.stringify(sent));")
    assert len(got) == 1
    assert got[0]["type"] == "shell_reload" and got[0]["why"] == "quiet" and got[0]["ms"] >= 0


@needs_node
def test_a_first_connect_that_fails_leaves_no_note_for_his_next_load():
    """mizar on a656fd0: a first connect refused mid-restart kept the note in storage, so his F5 minutes later
    reported a reload that old. The note is taken from storage as the page starts, connect or not."""
    got = _run(_page_kit() + "\nPAGE_START(); shellReloadNote = globalThis.shellReloadNote;"
               " reportShellReload();"                       # no socket yet: the first connect failed
               " console.log(JSON.stringify({left: store['cb.shellReload'] || null, sent}));")
    assert got["left"] is None and got["sent"] == []


@needs_node
def test_the_note_goes_out_on_a_later_connect_when_the_first_failed():
    got = _run(_page_kit() + "\nPAGE_START(); shellReloadNote = globalThis.shellReloadNote;"
               " reportShellReload(); open(); reportShellReload(); reportShellReload();"
               " console.log(JSON.stringify(sent));")
    assert len(got) == 1 and got[0]["why"] == "quiet"


@needs_node
def test_a_tab_duplicated_after_the_page_started_reports_nothing():
    """A duplicated tab copies sessionStorage; the note is gone from it once the first page has started."""
    got = _run(_page_kit() + "\nPAGE_START(); const copy = JSON.stringify(store);"
               " console.log(JSON.stringify(JSON.parse(copy)));")
    assert "cb.shellReload" not in got


def test_the_socket_reports_on_every_open_not_only_the_first_connect():
    """The send rides `ws.onopen` inside openSocket, so a reconnect after a failed first connect sends it."""
    import re
    start = SHELL.index("function openSocket(")
    onopen = SHELL.index("ws.onopen = () => {", start)
    body = _block(SHELL[onopen:], "ws.onopen = () => {")
    assert re.search(r"(?m)^\s*reportShellReload\(\);", body), "onopen does not call reportShellReload()"
