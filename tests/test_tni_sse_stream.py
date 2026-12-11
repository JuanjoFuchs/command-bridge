"""Over real sockets: a stand-in TNI streams events slowly, past the proxy's total timeout, and each one reaches the
client through /tni/ at once, not when a buffer fills and not cut at the total.

The total is set to 1 s here and the events come 0.6 s apart for 3 s, so "past the total" takes seconds, not 30. Each
event's arrival is timed against when the stand-in sent it. STARTS SERVERS (two in-process aiohttp servers on ephemeral
ports): a slot run, never beside a timing tier. The faked-session half is tests/test_tni_sse.py.
"""
import asyncio
import time

import aiohttp
from aiohttp import web

from command_bridge import server

GAP_S, N = 0.6, 5
LAG_MAX_S = 0.25


async def _standin(request):
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    for i in range(N):
        await resp.write(f"event: world\ndata: {{\"seq\": {i}, \"sent\": {time.monotonic()}}}\n\n".encode())
        await asyncio.sleep(GAP_S)
    await resp.write_eof()
    return resp


async def _run(monkeypatch):
    up = web.Application()
    up.router.add_get("/world/stream", _standin)
    up_runner = web.AppRunner(up)
    await up_runner.setup()
    up_site = web.TCPSite(up_runner, "127.0.0.1", 0)
    await up_site.start()
    up_port = up_runner.addresses[0][1]

    monkeypatch.setattr(server.config, "tni_url", lambda: f"http://127.0.0.1:{up_port}")
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    monkeypatch.setattr(server.config, "TNI_TOTAL_TIMEOUT_S", 1.0)
    app = web.Application()
    app["state"] = object()
    app["tni_http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.0, sock_connect=1.0))
    app.router.add_get("/tni/{path:.*}", server.handle_tni)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    lags, seqs = [], []
    try:
        async with aiohttp.ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{port}/tni/world/stream",
                                  headers={"Accept": "text/event-stream", "Accept-Encoding": "gzip"},
                                  timeout=aiohttp.ClientTimeout(total=30)) as r:
                assert r.headers.get("Content-Encoding") is None
                async for line in r.content:
                    if line.startswith(b"data: "):
                        import json
                        d = json.loads(line[6:])
                        lags.append(time.monotonic() - d["sent"])
                        seqs.append(d["seq"])
    finally:
        await app["tni_http"].close()
        await runner.cleanup()
        await up_runner.cleanup()
    return seqs, lags


def test_events_spaced_past_the_total_timeout_each_arrive_at_once(monkeypatch):
    seqs, lags = asyncio.run(_run(monkeypatch))
    assert seqs == list(range(N)), f"every event, none cut at the 1 s total: {seqs}"
    assert max(lags) < LAG_MAX_S, f"each event within {LAG_MAX_S} s of being sent: {lags}"
