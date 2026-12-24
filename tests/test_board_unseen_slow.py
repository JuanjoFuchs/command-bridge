"""THE BOARD IS BUILT FOR A PAGE ON SCREEN. The fleet board push rebuilt the board every FLEET_REFRESH_S (2 s) for any
connected client, seen or not, so a phone with its screen off had it built again and again for nobody. Now it is every
2 s while a page reports itself on screen, every FLEET_UNSEEN_REFRESH_S while none does, and at once when a page comes
back on screen. Pure rules, the push loop with stand-ins, and the real page-view route in process."""
import asyncio

import pytest

from command_bridge import config, server

NOW = 1_800_000_000.0


def _view(visible=True, age=1.0, gone=False):
    return {"visible": visible, "at": NOW - age, **({"gone": True} if gone else {})}


@pytest.mark.parametrize("views,want", [
    ({}, server.FLEET_REFRESH_S),                                        # no report at all: as before
    ({"p": _view()}, server.FLEET_REFRESH_S),
    ({"p": _view(visible=False)}, server.FLEET_UNSEEN_REFRESH_S),        # his phone, locked
    ({"p": _view(age=config.PAGE_VIEW_STALE_S + 1)}, server.FLEET_UNSEEN_REFRESH_S),   # a page gone silent
    ({"p": _view(gone=True)}, server.FLEET_UNSEEN_REFRESH_S),
    ({"phone": _view(visible=False), "laptop": _view()}, server.FLEET_REFRESH_S),      # one on screen is enough
])
def test_the_push_is_fast_only_while_a_page_is_on_screen(views, want):
    assert server.board_period(views, NOW) == want


def _drive(monkeypatch, views, pages=1):
    """One turn of the push loop: the timeout it waited with and the period its build was asked for."""
    waited, built = [], []

    class St:
        clients = {object() for _ in range(pages)}
        session = "main"
        page_views = views
        board_wake = asyncio.Event()

    async def wait_for(aw, timeout):
        waited.append(timeout)
        aw.close()
        raise asyncio.TimeoutError

    def act(session, period_s=0.0):
        built.append(period_s)
        raise asyncio.CancelledError

    monkeypatch.setattr(server.asyncio, "wait_for", wait_for)
    monkeypatch.setattr(server, "_active", lambda s: St)
    monkeypatch.setattr(server, "_fleet_activity", act)
    monkeypatch.setattr(server.time, "time", lambda: NOW)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server._broadcast_fleet_activity({"state": None}))
    return waited, built


def test_with_his_phone_hidden_the_board_waits_the_unseen_period(monkeypatch):
    waited, built = _drive(monkeypatch, {"phone": _view(visible=False)})
    assert waited == [server.FLEET_UNSEEN_REFRESH_S] and built == [server.FLEET_UNSEEN_REFRESH_S]


def test_the_loop_itself_counts_a_page_that_never_reports(monkeypatch):
    """Through the push loop: his phone reports itself hidden, an old laptop page reports nothing: 2 s, both for the
    wait and for the build, not the 30 s the phone's report alone would give."""
    waited, built = _drive(monkeypatch, {"phone": _view(visible=False)}, pages=2)
    assert waited == [server.FLEET_REFRESH_S] and built == [server.FLEET_REFRESH_S]


def test_with_a_page_on_screen_it_is_every_two_seconds_as_before(monkeypatch):
    waited, built = _drive(monkeypatch, {"laptop": _view()})
    assert waited == [server.FLEET_REFRESH_S] and built == [server.FLEET_REFRESH_S]


def test_a_page_that_never_reports_beside_a_hidden_one_is_taken_as_on_screen(monkeypatch):
    """His phone app and laptop page can run different versions: an old page sends no view report, and beside a newer
    hidden page it must not leave the board at 30 s."""
    monkeypatch.setattr(server.time, "time", lambda: NOW)                 # the reports' ages are on this clock
    old_page, new_page, app_socket = object(), object(), object()

    class St:
        clients = {old_page, new_page, app_socket}
        native_clients = {app_socket: None}                                 # the app's native socket is no page
        page_views = {"new": _view(visible=False)}

    assert server._pages_unreported(St) == 1
    assert server.board_period(St.page_views, NOW, server._pages_unreported(St)) == server.FLEET_REFRESH_S
    St.clients = {new_page, app_socket}                                     # the old page closed
    assert server._pages_unreported(St) == 0
    assert server.board_period(St.page_views, NOW, 0) == server.FLEET_UNSEEN_REFRESH_S
    St.page_views = {"new": _view(visible=False, age=config.PAGE_VIEW_STALE_S + 1)}   # a locked phone stops beating
    assert server._pages_unreported(St) == 0, "a stale report is still a page that reports"


def test_after_a_wake_the_next_push_waits_a_full_period(monkeypatch):
    """A wake pushes at once, once: the next turn waits its whole period, never back to back."""
    seen, built = [], []

    class St:
        clients = {object()}
        native_clients: dict = {}
        session = "main"
        page_views = {"phone": _view(visible=False)}
        board_wake = asyncio.Event()
        lane_activity = type("LA", (), {"stamp": staticmethod(lambda m: m)})()
        last_lane_activity = None

    St.board_wake.set()                                                     # he looked at his phone

    async def sent(st, msg):
        return None

    async def wait_for(aw, timeout):
        seen.append((timeout, St.board_wake.is_set()))
        aw.close()
        if St.board_wake.is_set():
            return True
        raise asyncio.TimeoutError

    def act(session, period_s=0.0):
        built.append(period_s)
        if len(built) == 2:
            raise asyncio.CancelledError
        return {}

    monkeypatch.setattr(server.asyncio, "wait_for", wait_for)
    monkeypatch.setattr(server, "_active", lambda s: St)
    monkeypatch.setattr(server, "_fleet_activity", act)
    monkeypatch.setattr(server, "_with_fleet_state", lambda st, p: p)
    monkeypatch.setattr(server.time, "time", lambda: NOW)
    monkeypatch.setattr(server, "_send_lane_activity", sent)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server._broadcast_fleet_activity({"state": None}))
    assert seen[0][1] is True, "the first turn was woken"
    assert seen[1] == (server.FLEET_UNSEEN_REFRESH_S, False), f"the next turn must wait a full period: {seen}"


@pytest.fixture
def view_client(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    st = server.TunnelState("s", token="t")
    monkeypatch.setattr(server, "_session_of", lambda request: st)
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    app = web.Application()
    app.router.add_post("/page/view", server.handle_page_view)

    async def go():
        client = TestClient(TestServer(app))
        await client.start_server()
        return client, st
    return go


BODY = {"id": "p1", "load": "l1", "visible": False, "open": False, "lane": "atlas", "frame": None}


def test_beside_a_page_that_never_reports_the_handler_knows_the_board_is_already_fast(view_client):
    """Through the view route: an old page that sends no reports is connected, so the push is already every 2 s,
    and the newer page coming on screen has nothing to wake."""
    async def go():
        c, st = await view_client()
        try:
            st.clients.update({object(), object()})                         # the old page and the newer one
            await c.post("/page/view", json=BODY)                          # the newer one: screen off
            await c.post("/page/view", json={**BODY, "visible": True})     # and on
            assert not st.board_wake.is_set(), "the board never left 2 s: the old page counts as on screen"
        finally:
            await c.close()
    asyncio.run(go())


def test_a_page_coming_back_on_screen_wakes_the_board_at_once(view_client):
    async def go():
        c, st = await view_client()
        try:
            await c.post("/page/view", json=BODY)                          # his phone, screen off
            assert not st.board_wake.is_set()
            await c.post("/page/view", json={**BODY, "visible": True})     # he looks at it
            assert st.board_wake.is_set(), "pushed now, not in 30 s"
            st.board_wake.clear()
            await c.post("/page/view", json={**BODY, "visible": True})     # still on screen: the 2 s push serves it
            assert not st.board_wake.is_set()
        finally:
            await c.close()
    asyncio.run(go())
