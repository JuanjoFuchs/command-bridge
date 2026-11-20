"""`command-bridge status` shows the errors the server reports (mizar, 2026-11-10).

The server's /status carries `errors`, one entry per subsystem that failed (a held-clips file set
aside, a voice engine down). The CLI's default summary left the key out, so an agent reading
`status` saw no error while the server held one.
"""
from types import SimpleNamespace

from command_bridge import cli


def _args(**kw):
    base = {"session": "main", "lane": "procyon", "debug": False, "phone": False, "canvas": False}
    base.update(kw)
    return SimpleNamespace(**base)


def _serve(monkeypatch, status: dict) -> None:
    def fake_request(session, path, *a, **k):
        return dict(status) if path == "/status" else {"error": "not mounted"}
    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "read_runtime", lambda session: None)


def test_status_shows_the_errors_the_server_reports(monkeypatch):
    _serve(monkeypatch, {"running": True, "last_error": None,
                         "errors": {"transport": "held clips file would not load; set aside"}})
    out = cli.cmd_status(_args())
    assert out["errors"] == {"transport": "held clips file would not load; set aside"}


def test_status_leaves_out_an_empty_errors_map(monkeypatch):
    _serve(monkeypatch, {"running": True, "errors": {}})
    assert "errors" not in cli.cmd_status(_args())
