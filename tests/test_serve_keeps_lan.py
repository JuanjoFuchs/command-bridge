"""A restart keeps --lan: a serve that replaces a server which listened on the home Wi-Fi listens there too.

A hand restart that forgot --lan left the server on loopback alone and his phone app at home without its path. Now the
runtime file records the flags a restart must keep, the next serve reads them back (`kept: --lan`), `--no-lan` drops it
on purpose, a kept --lan that finds no Wi-Fi serves on the tunnel instead of refusing, and `status.listening` names every
address. No server is started: serve runs with server.run and the Wi-Fi reader stubbed.
"""
from __future__ import annotations

import json

import pytest

from command_bridge import cli, config, server
from command_bridge import lan as lan_mod

WIFI = {"ip": "192.0.2.42", "subnet": "192.0.2.0/24"}


@pytest.fixture
def serve(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "kokoro_cannot_start", lambda: None)
    ran: list = []
    monkeypatch.setattr(server, "run", lambda **kw: ran.append(kw))

    def go(*argv, wifi=WIFI, prev=None):
        if prev is not None:
            with open(cli.runtime_path("main"), "w", encoding="utf-8") as fh:
                json.dump(prev, fh)
        monkeypatch.setattr(lan_mod, "detect", lambda: wifi)
        ran.clear()
        cli.cmd_serve(cli.build_parser().parse_args(["serve", *argv]))
        return ran[-1]["lan"], cli.read_runtime("main")
    go.ran = ran                                          # type: ignore[attr-defined]
    return go


def _last_run(serve) -> dict:
    """The keywords serve handed `server.run` last time."""
    return dict(serve.ran[-1])


def test_the_runtime_file_records_the_flags_a_restart_keeps(serve):
    lan, rt = serve("--lan")
    assert lan and rt["serve_flags"] == ["--lan"]
    lan, rt = serve("--no-lan")
    assert lan is None and rt["serve_flags"] == []


def test_a_bare_serve_after_a_lan_server_listens_on_the_home_wifi_too(serve, capsys):
    serve("--lan")
    lan, rt = serve()                                   # the hand restart that forgot --lan
    assert lan and lan["ip"] == WIFI["ip"] and rt["serve_flags"] == ["--lan"]
    assert '"kept": "--lan"' in capsys.readouterr().out, "it says what it kept"


def test_a_file_from_before_the_field_keeps_lan_by_its_listener(serve):
    lan, _ = serve(prev={"host": "127.0.0.1", "port": 8765, "token": "t", "pid": 1, "session": "main",
                         "lan": {"ip": "192.0.2.42", "port": 8765}})
    assert lan


def test_no_lan_drops_it_on_purpose_and_a_loopback_server_stays_loopback(serve):
    serve("--lan")
    lan, _ = serve("--no-lan")
    assert lan is None
    lan, _ = serve()                                    # the server it replaces was loopback only
    assert lan is None


def test_a_kept_lan_away_from_home_serves_on_the_tunnel_and_an_asked_for_one_refuses(serve, capsys):
    serve("--lan")
    lan, rt = serve(wifi=None)
    # His intent is kept: away from home it serves on the tunnel, and the record still says --lan.
    assert lan is None and rt["serve_flags"] == ["--lan"]
    assert "serving on the tunnel only" in capsys.readouterr().out
    lan, _ = serve()                                    # the next restart, back home
    assert lan and lan["ip"] == WIFI["ip"]
    with pytest.raises(SystemExit):
        serve("--lan", wifi=None)


class _Hub:
    def __init__(self, runtime):
        self.runtime = runtime


class _State:
    def __init__(self, runtime):
        self.session, self.hub, self.failed = "main", _Hub(runtime), []

    def fail(self, *a):
        self.failed.append(a)


def test_the_servers_own_rewrite_keeps_the_flags(serve, monkeypatch):
    # The server rewrites every hosted session's runtime file once it is up (_write_session_runtime): that
    # rewrite must keep serve_flags, or the next bare serve keeps nothing. Run the real rewrite with what serve
    # handed the server.
    serve("--lan")
    kw = _last_run(serve)
    state = _State(server._runtime_record(kw["host"], kw["port"], kw["token"], kw["lan"], kw.get("serve_flags")))
    monkeypatch.setattr(cli, "_server_alive", lambda rt: False)
    server._write_session_runtime(state)                  # type: ignore[arg-type]
    assert state.failed == [] and kw["serve_flags"] == ["--lan"]
    assert cli.read_runtime("main")["serve_flags"] == ["--lan"]
    lan, _ = serve()                                    # and so the bare restart after it keeps --lan
    assert lan


def test_status_names_every_address_it_listens_on():
    rt = {"host": "127.0.0.1", "port": 8765}
    assert cli.listening_of(rt) == ["127.0.0.1:8765"]
    assert cli.listening_of({**rt, "lan": {"ip": "192.0.2.42", "port": 8765}}) == ["127.0.0.1:8765",
                                                                                     "192.0.2.42:8765"]


def test_describe_documents_it():
    serve_args = cli.DESCRIBE["commands"]["serve"]["args"]
    assert "--no-lan" in serve_args and "KEPT ACROSS A RESTART" in serve_args["--lan"]
    assert "listening" in json.dumps(cli.DESCRIBE["commands"]["status"])
