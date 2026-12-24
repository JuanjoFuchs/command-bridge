"""A watch result settles nothing until it has reached stdout.

The lane's delivered cursor (where a bare re-arm resumes) moved even when the flush failed, so the turns in a result
that never left the process were skipped by the next watch. Now a failed flush moves nothing: the items handed over
stay with the server for the next watch, and the turns are read again. On a good flush the ack goes before the
cursor, which may wait on the state lock.
"""
import sys
import types

from command_bridge import cli


def _run(monkeypatch, flush_ok: bool) -> list:
    calls: list = []

    class Out:
        def flush(self):
            if not flush_ok:
                raise OSError("the pipe is gone")

    monkeypatch.setattr(sys, "stdout", Out())
    monkeypatch.setattr(cli, "_ack_handed", lambda a, r: calls.append("ack"))
    monkeypatch.setattr(cli, "_record_delivered", lambda a, r: calls.append("delivered"))
    cli._after_watch_printed(types.SimpleNamespace(session="printed", lane="fable"), {"cursor": 102})
    return calls


def test_a_result_that_did_not_reach_stdout_moves_neither_the_cursor_nor_the_ack(monkeypatch):
    assert _run(monkeypatch, flush_ok=False) == []


def test_a_printed_result_is_acked_first_then_its_cursor_recorded(monkeypatch):
    assert _run(monkeypatch, flush_ok=True) == ["ack", "delivered"]


def test_main_settles_a_watch_through_it():
    """The one place `main` settles a printed watch, so the order above is the order that runs."""
    import inspect
    src = inspect.getsource(cli.main)
    assert "_after_watch_printed(args, result)" in src
    assert "_record_delivered(" not in src and "_ack_handed(" not in src
