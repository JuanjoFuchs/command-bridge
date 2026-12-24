"""A graceful shutdown ends every canvas `/events` stream (mizar's edge on the socket-close port, vela).

His page holds canvas SSE streams (index.html's and shell.html's `/events`, and the canvas iframe's), and
`handle_events` loops on keep-alives until the browser goes. aiohttp's graceful shutdown waits its whole
`shutdown_timeout` (60 s under `run_app`) on a handler still in progress, so closing the voice sockets alone
still left a POSIX stop waiting a minute with his page open. `end_streams` hands each open stream an end, and the
handler returns, whether the end reaches it in its live loop or while it is still replaying the backlog. Pure:
the real handler on a fake response, no socket, no server.
"""
from __future__ import annotations

import asyncio

from command_bridge import server
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas


class _Resp:
    made: list[_Resp] = []

    def __init__(self, status: int = 200, headers: dict | None = None) -> None:
        self.writes: list[bytes] = []
        _Resp.made.append(self)

    async def prepare(self, request) -> None:
        return None

    async def write(self, data: bytes) -> None:
        self.writes.append(data)


class _Req:
    def __init__(self, session: str) -> None:
        self.query = {"session": session}
        self.method = "GET"                  # (the stream is a read: its session must already exist)
        self.app: dict = {}
        self.remote = "127.0.0.1"            # (what a stream is named by: canvas.tag_stream)
        self.headers: dict = {"User-Agent": "test"}


def _open(st) -> list:
    with canvas._lock:
        return [q for q in st.subscribers if not getattr(q, "dead", False)]


async def _returns(task: asyncio.Future) -> bool:
    """Did the handler return BY THE END, within 2 s (well inside one 15 s keep-alive)? Done is not enough: a handler
    that choked on the end marker also finishes, with an exception (found on e8b8fb7: three plants stayed green that
    way). So it must be done, not cancelled, and raise nothing. `asyncio.wait`, never `wait_for`: on a timeout
    `wait_for` cancels the task, the handler swallows the cancel and returns, and `wait_for` reports that as success."""
    done, _ = await asyncio.wait({task}, timeout=2.0)
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=2.0)
        return False
    assert not task.cancelled(), "the handler was cancelled, not ended"
    assert task.exception() is None, f"the handler ended on an exception, not the end: {task.exception()!r}"
    return True


def test_an_end_in_the_live_loop_returns_the_handler(monkeypatch):
    monkeypatch.setattr(aio.web, "StreamResponse", _Resp)
    st = canvas.state("endlive")

    async def scenario() -> bool:
        task = asyncio.ensure_future(aio.handle_events(_Req("endlive")))  # type: ignore[arg-type]
        for _ in range(200):
            await asyncio.sleep(0.01)
            if _open(st):
                break
        assert _open(st), "the stream never subscribed"
        resp = _Resp.made[-1]
        canvas.publish("probe", {"lane": "x"}, session="endlive")
        for _ in range(200):                       # the probe written = the handler is in its live loop
            await asyncio.sleep(0.01)
            if any(b"event: probe" in w for w in resp.writes):
                break
        assert any(b"event: probe" in w for w in resp.writes), "the handler never reached its live loop"
        written = len(resp.writes)
        assert aio.end_streams() >= 1
        ok = await _returns(task)
        assert len(resp.writes) == written, f"written after the end: {resp.writes[written:]!r}"
        return ok

    assert asyncio.run(scenario()), "the /events handler kept running after its stream was ended"
    assert not _open(st), "the ended stream still counts as a subscriber"


def test_an_end_during_the_replay_returns_the_handler(monkeypatch):
    monkeypatch.setattr(aio.web, "StreamResponse", _Resp)
    st = canvas.state("endreplay")
    real_replay = canvas._replay

    def replay_then_end(s):
        backlog, lane_ids, hidden = real_replay(s)
        s.subscribers[-1].end()                    # the shutdown lands while this stream has not finished its replay
        # one frame to replay: the handler yields after it, the end reaches the queue, and the replay's pump reads it
        return [("x", {"id": "f1"}), *backlog], lane_ids, hidden

    monkeypatch.setattr(canvas, "_replay", replay_then_end)

    async def scenario() -> bool:
        return await _returns(asyncio.ensure_future(aio.handle_events(_Req("endreplay"))))  # type: ignore[arg-type]

    assert asyncio.run(scenario()), "an end that arrived during the replay was never acted on"
    assert not _open(st)


def test_the_shutdown_ends_the_canvas_streams(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    hooks = list(server.build_app("t", token=None).on_shutdown)
    assert server._end_canvas_streams_on_shutdown in hooks
    assert hooks.index(server._flush_on_shutdown) < hooks.index(server._end_canvas_streams_on_shutdown)
