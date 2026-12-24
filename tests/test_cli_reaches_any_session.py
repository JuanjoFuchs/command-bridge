"""A command for a session the one server hosts reaches it, even when that session has no runtime file yet.

One server hosts every session (spec 059), but a session's own `sessions/<name>.server.json` is written only once the
server's voice side has made a state for it. A session that exists only as a canvas (frames drawn in `demo`) had none,
so `point --session demo` answered `no_server` while the server stood there. The seam: `cli._request`, against a stub
HTTP server on a free port, with a temporary sessions folder. No real server, no model.
"""
import http.server
import json
import threading

import pytest

from command_bridge import cli, config


@pytest.fixture
def session_reply():
    """What the stub answers to /session: by default, as the server does, naming its default session."""
    return {"status": 200,
            "body": {"default": config.DEFAULT_SESSION, "sessions": [{"name": config.DEFAULT_SESSION}]}}


@pytest.fixture
def stub(tmp_path, monkeypatch, session_reply):
    """A stub server that records each path it is asked for, and a sessions folder with ONLY the default's file."""
    seen: list[str] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            asked = self.path.startswith("/session")
            answer = session_reply["body"] if asked else {"ok": True}
            body = json.dumps(answer).encode()
            self.send_response(session_reply["status"] if asked else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(config, "session_dir", lambda: str(tmp_path))
    (tmp_path / f"{config.DEFAULT_SESSION}{cli.RUNTIME_SUFFIX}").write_text(json.dumps(
        {"host": "127.0.0.1", "port": srv.server_address[1], "token": "t", "pid": 1,
         "session": config.DEFAULT_SESSION}), encoding="utf-8")
    yield seen, tmp_path
    srv.shutdown()


def test_a_session_with_no_runtime_file_is_reached_through_the_one_server(stub):
    seen, folder = stub
    (folder / "demo.canvas").mkdir()                       # demo exists: it is a canvas (frames drawn in it)
    got = cli._request("demo", "/canvas/point", {"lane": "rigel"})
    assert got.get("code") != "no_server", got
    assert got == {"ok": True}
    assert len(seen) == 1 and "session=demo" in seen[0], seen      # it is FOR demo, not the default session


def test_a_session_nothing_made_is_never_reached_so_a_typo_makes_nothing(stub):
    """`point --session demmo` is a typo. The fallback reaches only a session that exists, a canvas folder
    or a turn log, as the canvas itself judges it; anything else is no_such_session, naming the sessions there are."""
    seen, folder = stub
    (folder / "demo.canvas").mkdir()
    got = cli._request("demmo", "/canvas/point", {"lane": "rigel"})
    assert got.get("code") == "no_such_session", got
    assert "demo" in got.get("sessions", []) and "demo" in got.get("remedy", ""), got
    assert seen == [], "nothing may reach the server"
    (folder / "logged.jsonl").write_text("", encoding="utf-8")
    assert cli._request("logged", "/canvas/point", {}) == {"ok": True}, "a session with a turn log exists"


def test_a_typo_leaves_nothing_on_disk_not_even_the_commands_log(stub, capsys):
    """Found on a rig: `point --session demmo` was refused, yet the CLI's own audit line left `demmo.commands.jsonl`.
    A command for a session that does not exist writes nothing; one for a session that does is still recorded."""
    seen, folder = stub
    (folder / "demo.canvas").mkdir()
    cli.main(["point", "plan", "--session", "demmo", "--lane", "rigel"])
    capsys.readouterr()
    assert not list(folder.glob("demmo*")), [p.name for p in folder.glob("demmo*")]
    cli.main(["point", "plan", "--session", "demo", "--lane", "rigel"])
    capsys.readouterr()
    assert (folder / "demo.commands.jsonl").exists(), "a session that exists keeps its audit trail"


def test_routing_through_the_default_file_leaves_the_sessions_folder_as_it_was(stub):
    """The fallback reads the default's file; it never writes one for the session (that stays the server's job)."""
    _, folder = stub
    (folder / "demo.canvas").mkdir()
    cli._request("demo", "/canvas/point", {"lane": "rigel"})
    assert not (folder / f"demo{cli.RUNTIME_SUFFIX}").exists()


def _demo_file_like_the_server_writes(folder):
    """The file the one server writes for a session the first time a request names it: pointing at itself."""
    main = json.loads((folder / f"{config.DEFAULT_SESSION}{cli.RUNTIME_SUFFIX}").read_text(encoding="utf-8"))
    (folder / f"demo{cli.RUNTIME_SUFFIX}").write_text(json.dumps({**main, "session": "demo"}), encoding="utf-8")


def test_stopping_a_session_never_stops_the_server_every_session_runs_on(stub):
    """Found on a rig: once the server had met `demo`, `stop --session demo` asked the one server to shut down, and it
    did, with every session on it. Refused now, and nothing is sent."""
    import types
    seen, folder = stub
    _demo_file_like_the_server_writes(folder)
    got = cli.cmd_stop(types.SimpleNamespace(session="demo", restart=False))
    assert got["stopped"] is False and got["code"] == "shared_server", got
    assert not [p for p in seen if p.startswith("/shutdown")], seen
    assert not [p for p in seen if "session=demo" in p], "asking must not name demo: that makes the server meet it"
    assert (folder / f"demo{cli.RUNTIME_SUFFIX}").exists()


def test_a_stale_session_file_never_stops_the_server_now_on_its_port(stub, monkeypatch):
    """Found on a rig: after the server stopped, `demo`'s runtime file stayed with the old pid; a new server came up on
    the same port and token, and `stop --session demo` (its pid unlike the new default's) shut the new server down.
    The refusal asks the server the file points at which session is its default, never the pid in a file."""
    import types
    seen, folder = stub
    _demo_file_like_the_server_writes(folder)
    demo = json.loads((folder / f"demo{cli.RUNTIME_SUFFIX}").read_text(encoding="utf-8"))
    (folder / f"demo{cli.RUNTIME_SUFFIX}").write_text(json.dumps({**demo, "pid": 99999}), encoding="utf-8")   # stale
    killed: list = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(pid))
    got = cli.cmd_stop(types.SimpleNamespace(session="demo", restart=False))
    assert got["stopped"] is False and got["code"] == "shared_server", got
    assert not [p for p in seen if p.startswith("/shutdown")] and killed == [], (seen, killed)


def test_a_session_file_whose_server_is_gone_signals_no_pid(stub, monkeypatch):
    """A non-default session's file pointing at a server that no longer answers is stale: its pid may be another
    process by now, so it is reported, never signalled."""
    import types
    _, folder = stub
    (folder / f"demo{cli.RUNTIME_SUFFIX}").write_text(json.dumps(
        {"host": "127.0.0.1", "port": 9, "token": "t", "pid": 99999, "session": "demo"}), encoding="utf-8")
    killed: list = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(pid))
    got = cli.cmd_stop(types.SimpleNamespace(session="demo", restart=False))
    assert got["stopped"] is False and got["code"] == "stale_runtime_file", got
    assert killed == []


def test_a_server_that_will_not_say_its_default_is_never_stopped(stub, session_reply, monkeypatch):
    """A leftover file in front of a server with another token gets 403 and an error from
    /session, with no `default` in it. Not knowing which session the server is for, stop sends nothing."""
    import types
    seen, folder = stub
    session_reply.update(status=403, body={"error": "bad token"})
    _demo_file_like_the_server_writes(folder)
    killed: list = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(pid))
    got = cli.cmd_stop(types.SimpleNamespace(session="demo", restart=False))
    assert got["stopped"] is False, got
    assert any(p.startswith("/session") for p in seen), "the server was asked"
    assert not [p for p in seen if p.startswith("/shutdown")] and killed == [], (seen, killed)


def test_the_session_a_server_was_started_for_still_stops_it(stub, session_reply):
    """`serve --session e2e` starts a server whose default is still `main`: e2e is the session it was started FOR,
    its home. The shared-server refusal took the default alone as the server's own session, so `stop --restart
    --session e2e` was refused, the old server kept the port, and the restart's new serve never came up. A server's
    home is its own session, the same as its default."""
    import types
    seen, folder = stub
    session_reply["body"] = {"default": config.DEFAULT_SESSION, "home": "e2e",
                             "sessions": [{"name": config.DEFAULT_SESSION}, {"name": "e2e"}]}
    main = json.loads((folder / f"{config.DEFAULT_SESSION}{cli.RUNTIME_SUFFIX}").read_text(encoding="utf-8"))
    (folder / f"e2e{cli.RUNTIME_SUFFIX}").write_text(json.dumps({**main, "session": "e2e"}), encoding="utf-8")
    got = cli.cmd_stop(types.SimpleNamespace(session="e2e", restart=True))
    assert got["stopped"] is True, got
    assert any(p.startswith("/shutdown") for p in seen), seen


def test_a_session_neither_home_nor_default_is_still_refused(stub, session_reply):
    """The home counts only for itself: `demo` on a server started for e2e, default main, is still a shared server."""
    import types
    seen, folder = stub
    session_reply["body"] = {"default": config.DEFAULT_SESSION, "home": "e2e", "sessions": []}
    _demo_file_like_the_server_writes(folder)
    got = cli.cmd_stop(types.SimpleNamespace(session="demo", restart=False))
    assert got["stopped"] is False and got["code"] == "shared_server", got
    assert not [p for p in seen if p.startswith("/shutdown")], seen


def test_the_live_server_started_for_main_still_refuses_a_stop_for_demo(stub, session_reply):
    """The live case the refusal exists for, with a server new enough to say its home: plain `serve` (home and default
    both main), a demo session drawn on it, and `stop --session demo` sends nothing."""
    import types
    seen, folder = stub
    session_reply["body"] = {"default": config.DEFAULT_SESSION, "home": config.DEFAULT_SESSION,
                             "sessions": [{"name": config.DEFAULT_SESSION}, {"name": "demo"}]}
    _demo_file_like_the_server_writes(folder)
    got = cli.cmd_stop(types.SimpleNamespace(session="demo", restart=True))
    assert got["stopped"] is False and got["code"] == "shared_server", got
    assert not [p for p in seen if p.startswith("/shutdown")], seen


def test_a_session_he_switched_to_is_still_refused(stub, session_reply):
    """Plain `serve` (home and default main) with the page switched to demo, so
    demo is the ACTIVE session. Active is where he is, never what the server is for: `stop --session demo` sends
    nothing."""
    import types
    seen, folder = stub
    session_reply["body"] = {"default": config.DEFAULT_SESSION, "home": config.DEFAULT_SESSION, "active": "demo",
                             "sessions": [{"name": config.DEFAULT_SESSION}, {"name": "demo"}]}
    _demo_file_like_the_server_writes(folder)
    got = cli.cmd_stop(types.SimpleNamespace(session="demo", restart=True))
    assert got["stopped"] is False and got["code"] == "shared_server", got
    assert not [p for p in seen if p.startswith("/shutdown")], seen


def test_stopping_main_still_ends_a_server_started_for_another_session(stub, session_reply):
    """A server started with `serve --session e2e` keeps main as its default: `stop` with no session (main) still ends
    it, as it did before the home was read."""
    import types
    seen, folder = stub
    session_reply["body"] = {"default": config.DEFAULT_SESSION, "home": "e2e", "active": "e2e", "sessions": []}
    got = cli.cmd_stop(types.SimpleNamespace(session=config.DEFAULT_SESSION, restart=True))
    assert got["stopped"] is True, got
    assert any(p.startswith("/shutdown") for p in seen), seen


def test_stopping_the_default_session_still_stops_its_server(stub):
    seen, folder = stub
    import types
    _demo_file_like_the_server_writes(folder)
    cli.cmd_stop(types.SimpleNamespace(session=config.DEFAULT_SESSION, restart=False))
    assert any(p.startswith("/shutdown") for p in seen), seen


# ---------------------------------------------------------------- the commands that read the file themselves
# `status`, `shot`, `watch` and a watch's fleet snapshot read the runtime file directly, so on a session that is only
# a canvas they still said no server while every request reached it.

def _shots(monkeypatch):
    from command_bridge import shot
    taken: list = []
    monkeypatch.setattr(shot, "capture", lambda url, out, **k: taken.append(url) or {"ok": True, "path": str(out)})
    return taken


def _shot_args(session, lane="", **kw):
    import types
    return types.SimpleNamespace(session=session, lane=lane, out="x.png", settle=0, url=None, viewport="390x844",
                                 color_scheme="", wait_for="", wait_for_ms=None, **kw)


def test_status_of_a_canvas_only_session_gives_its_pid_and_page(stub):
    import types
    _, folder = stub
    (folder / "demo.canvas").mkdir()
    got = cli.cmd_status(types.SimpleNamespace(session="demo", lane=None, canvas=False, full=False))
    assert got.get("pid") == 1 and got.get("url"), got


def test_a_shot_of_a_canvas_only_session_opens_that_sessions_canvas(stub, monkeypatch):
    _, folder = stub
    (folder / "demo.canvas").mkdir()
    taken = _shots(monkeypatch)
    got = cli.cmd_shot(_shot_args("demo"))
    assert got.get("code") != "no_server", got
    assert len(taken) == 1 and "/canvas?" in taken[0] and "session=demo" in taken[0], taken
    cli.cmd_shot(_shot_args("demo", lane="rigel"))
    assert "/canvas?" in taken[1] and "session=demo" in taken[1], taken


def test_a_shot_of_a_session_with_its_own_file_is_of_that_session_not_the_one_he_is_on(stub, monkeypatch):
    """The pages show the active session, so a shot of another session photographed whatever he was looking at."""
    _, folder = stub
    _demo_file_like_the_server_writes(folder)
    taken = _shots(monkeypatch)
    cli.cmd_shot(_shot_args("demo"))
    assert "/canvas?" in taken[0] and "session=demo" in taken[0], taken


def test_a_shot_of_the_default_session_is_the_whole_page_as_before(stub, monkeypatch):
    taken = _shots(monkeypatch)
    cli.cmd_shot(_shot_args(config.DEFAULT_SESSION))
    assert "/?" in taken[0] and "session=" not in taken[0], taken


def test_a_shot_of_a_typo_reaches_nothing(stub, monkeypatch):
    seen, folder = stub
    (folder / "demo.canvas").mkdir()
    taken = _shots(monkeypatch)
    got = cli.cmd_shot(_shot_args("demmo"))
    assert got.get("code") == "no_server" and taken == [] and seen == [], (got, taken, seen)


def test_a_watch_on_a_canvas_only_session_knows_its_server_and_gets_its_fleet(stub):
    seen, folder = stub
    (folder / "demo.canvas").mkdir()
    assert cli._watched_server("demo") is not None, "a restart to another server is seen"
    assert cli._fleet_snapshot("demo") != {"error": "no server registered"}
    assert any(p.startswith("/fleet/state") and "session=demo" in p for p in seen), seen
    assert cli._client_url("demo"), "status's page link"


@pytest.mark.parametrize("own_file", [False, True])
def test_say_show_verify_on_another_session_captures_that_sessions_canvas(stub, monkeypatch, own_file):
    """`say --show --verify` captures the canvas the frame went to: for a session other than the default, that
    session's canvas page, never the one he has on screen."""
    import types
    _, folder = stub
    (folder / "demo.canvas").mkdir()
    if own_file:
        _demo_file_like_the_server_writes(folder)
    taken = _shots(monkeypatch)
    monkeypatch.setattr(cli, "_await_legibility", lambda *a, **k: None)
    got = cli._capture_verify(types.SimpleNamespace(session="demo", lane="rigel", show="plan.md"), "")
    assert taken and all("/canvas?" in u and "session=demo" in u for u in taken), (got, taken)
    taken.clear()
    cli._capture_verify(types.SimpleNamespace(session=config.DEFAULT_SESSION, lane="rigel", show="plan.md"), "")
    assert taken and all("/canvas?" in u and "session=" not in u for u in taken), taken


def test_with_no_server_at_all_it_is_still_no_server(stub):
    _, folder = stub
    (folder / f"{config.DEFAULT_SESSION}{cli.RUNTIME_SUFFIX}").unlink()
    assert cli._request("demo", "/canvas/point", {})["code"] == "no_server"
