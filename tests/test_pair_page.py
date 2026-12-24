"""Spec 035 — pairing is its own link, not a button on the bridge."""
import asyncio
import pathlib
from typing import Any

from command_bridge import cli, server

WEB = pathlib.Path(server.WEB_DIR)
PAIR = (WEB / "pair.html").read_text(encoding="utf-8")
PAGE = (WEB / "index.html").read_text(encoding="utf-8")


def test_pair_is_a_route_serving_its_own_page():                          # AC1
    app = server.build_app("t", token="tok")
    paths = {(r.method, r.resource.canonical) for r in app.router.routes() if r.resource}
    assert ("GET", "/pair") in paths
    resp: Any = asyncio.run(server.handle_pair_page(None))   # type: ignore[arg-type]
    assert resp.status == 200 and "Pair the phone app" in resp.text


def test_the_page_mints_with_its_token_and_opens_the_app_from_the_top():  # AC1
    assert "fetch(`/pair/new?token=${encodeURIComponent(token)}`" in PAIR
    assert 'id="open" href="#" target="_top"' in PAIR
    assert "$open.href = j.intent_link;" in PAIR
    assert "innerHTML" not in PAIR


def test_the_bridge_has_no_pair_button():                                  # AC2
    assert 'id="pairbtn"' not in PAGE
    assert "/pair/new" not in PAGE


RT = {"host": "127.0.0.1", "port": 8765, "token": "tok/+=", "pid": 1,
      "lan": {"ip": "192.0.2.42", "url": "https://192.0.2.42:8765", "pin": "ab" * 32}}


def test_status_gives_a_pairing_link_per_path():                           # AC3
    links = cli._pair_links(RT, "https://abc.ngrok-free.app/?token=x")
    # The home link opens on the laptop, never on the Wi-Fi address.
    assert links == {"lan": "http://127.0.0.1:8765/pair?token=tok%2F%2B%3D",
                     "tunnel": "https://abc.ngrok-free.app/pair?token=tok%2F%2B%3D"}
    assert "192.0.2.42" not in links["lan"]


def test_the_page_shows_a_qr_of_the_apps_link_for_the_home_wifi():
    assert '<script src="/vendor/qrcodegen-9a217d4/qrcodegen.js"></script>' in PAIR
    assert "if (j.lan && j.pin) $qr.hidden = !drawQr(j.link);" in PAIR
    assert "qrcodegen.QrCode.encodeText(text" in PAIR


def test_an_absent_path_has_no_link():                                     # AC3
    assert cli._pair_links({**RT, "lan": None}, None) == {}
    assert set(cli._pair_links(RT, None)) == {"lan"}
    assert set(cli._pair_links({k: v for k, v in RT.items() if k != "lan"}, "https://a.app")) == {"tunnel"}


def test_status_gives_the_app_install_link_per_path():
    # Opened on the phone, so on the paths a phone can reach: the home address and the tunnel, never loopback.
    links = cli._apk_links(RT, "https://abc.ngrok-free.app/?token=x")
    assert links == {"lan": "https://192.0.2.42:8765/android/command-bridge.apk?token=tok%2F%2B%3D",
                     "tunnel": "https://abc.ngrok-free.app/android/command-bridge.apk?token=tok%2F%2B%3D"}
    assert cli._apk_links({**RT, "lan": None}, None) == {}
    assert set(cli._apk_links({k: v for k, v in RT.items() if k != "lan"}, "https://a.app")) == {"tunnel"}


def test_status_carries_the_install_beside_the_pairing():
    out: dict = {}
    cli._add_phone_links(out, RT, "https://abc.ngrok-free.app")
    assert set(out) == {"pair", "apk"} and set(out["apk"]) == {"lan", "tunnel"}
    none: dict = {}
    cli._add_phone_links(none, {**RT, "lan": None}, None)
    assert none == {}


def test_the_install_link_is_on_the_route_that_serves_the_app():
    app = server.build_app("t", token="tok")
    paths = {(r.method, r.resource.canonical) for r in app.router.routes() if r.resource}
    assert ("GET", "/android/command-bridge.apk") in paths
    # describe names the new field where it names `pair`
    import json
    status = json.dumps(cli.DESCRIBE["commands"]["status"])
    assert '"apk": "{lan, tunnel}' in status and '"pair": "{lan, tunnel}' in status
