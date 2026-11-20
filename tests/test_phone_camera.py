"""Vision slice 2: a still from his phone's camera, on his say-so, through the page on his phone.

vela 2026-11-18 14:04 (plan approved): phone stills before screen watch; a SEPARATE grant per source, since the camera
sees his room, not his screen: "hey <lane>, look through my camera" (and its variants), the same orb-off revoke and
30 min lapse, and the screen phrase never grants the camera. The server asks a page that has a camera (the app's
WebView first) for one still over its own socket; the page answers with a JPEG on the same socket. No browser and no
camera here: a stand-in socket answers like the page.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time

import pytest

from command_bridge import camera, cli, server, vision
from tests.test_vision_still import NAMES, _Req, make_state

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9"


class _Sock:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, obj):
        self.sent.append(obj)


PAIRED_KEY = "paired-device-key"


@pytest.fixture
def state(monkeypatch, tmp_path):
    """test_vision_still's session, built here rather than imported (an imported fixture is shadowed by its use)."""
    return make_state(monkeypatch, tmp_path)


@pytest.fixture(autouse=True)
def _paired(monkeypatch):
    """One paired device (the app): its key is the one the WebView's cookie carries."""
    from command_bridge import pairing
    monkeypatch.setattr(pairing, "device_ok", lambda session, key: key == PAIRED_KEY)


def _page(state, *, camera_ok=True, native=False, claims_app=None):
    """A page's socket. `native`: the shell inside the app's WebView, which carries his PAIRED device key (the cookie
    the app sets) and says in_app; the app's OWN socket (the Kotlin service) has no camera and is never asked.
    `claims_app`: what the page SAYS (mizar on 7d8b470: any page with the token can add ?native and say in_app)."""
    ws = _Sock()
    state.clients.add(ws)
    if native:
        state.client_key[ws] = PAIRED_KEY
    hello = {"type": "hello", "sample_rate": 16000, "streams": True, "camera": camera_ok,
             "in_app": native if claims_app is None else claims_app}
    asyncio.run(server._on_control(state, json.dumps(hello), ws))
    return ws


def _still(state, ws_answer=None, *, answer=None, body=None, wait=0.05):
    """Run handle_still for the phone camera; when the request reaches `ws_answer`, answer it with `answer`."""
    async def go():
        task = asyncio.create_task(server.handle_still(_Req(body or {"lane": "procyon", "source": "phone-camera"})))
        for _ in range(100):
            await asyncio.sleep(wait / 10)
            asks = [m for m in (ws_answer.sent if ws_answer else []) if m.get("type") == "camera_still"]
            if asks:
                if answer is not None:
                    await server._on_control(state, json.dumps({"type": "camera_still", "id": asks[-1]["id"],
                                                                **answer}), ws_answer)
                break
        resp = await task
        return resp.status, json.loads(resp.text or "{}")
    return asyncio.run(go())


def _jpeg_answer(data=JPEG, w=1920, h=1080):
    return {"image": "data:image/jpeg;base64," + base64.b64encode(data).decode(), "width": w, "height": h}


# --- consent: its own grant ------------------------------------------------------------------------------------

@pytest.mark.parametrize("said,want", [
    ("Hey procyon, look through my camera.", ("grant_camera", "procyon")),
    ("OK procyon, you can look through my camera", ("grant_camera", "procyon")),
    ("Hey procyon, look at my camera.", ("grant_camera", "procyon")),
    ("Hey procyon, stop looking through my camera.", ("revoke_camera", "procyon")),
])
def test_the_camera_has_its_own_phrases(said, want):
    assert vision.consent_command(said, NAMES) == want


def test_the_screen_phrase_never_grants_the_camera(state):
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    _page(state)
    status, body = _still(state)
    assert status == 409 and body["code"] == "no_consent" and "look through my camera" in body["remedy"], body


def test_the_camera_grant_is_his_voice_only_and_shows_in_status(state):
    assert server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=False) == ("refused",
                                                                                                    "procyon")
    assert state.camera_grants == {}
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    v = state.snapshot()["vision"]
    assert v["camera"]["granted"] == ["procyon"] and v["granted"] == [], "the screen stays off"


def test_say_refuses_a_clip_that_speaks_the_camera_phrase():
    assert vision.speaks_consent("then say hey procyon look through my camera")


def test_stop_looking_and_the_orb_off_and_the_lapse_take_the_camera_back_too(state, monkeypatch):
    for text in ("Hey procyon, stop looking.", "Hey everyone, stop looking."):
        server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
        server._vision_voice(state, text, his_voice=False)
        assert state.camera_grants == {}, text
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    server._vision_revoke(state, None, "orb_off")
    assert state.camera_grants == {}
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    state.camera_grants["procyon"]["at"] = time.time() - 3600
    assert "procyon" in server._vision_expire(state) and state.camera_grants == {}


def test_the_orb_going_off_takes_the_camera_back_with_no_screen_grant(state):
    """Through the real channel close, not the helper: a camera-only grant was the case the screen check skipped."""
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    state.channel_open = True
    asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": False}), _Sock()))
    assert state.camera_grants == {}


# --- the still --------------------------------------------------------------------------------------------------

def test_a_still_comes_from_the_phone_page_and_lands_beside_the_screen_captures(state):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    laptop = _page(state, native=False)
    phone = _page(state, native=True)
    status, body = _still(state, phone, answer=_jpeg_answer())
    assert status == 200, body
    ask = [m for m in phone.sent if m.get("type") == "camera_still"][0]
    assert ask["facing"] == "environment" and not [m for m in laptop.sent if m.get("type") == "camera_still"]
    assert body["path"].endswith(".jpg") and "camera-" in body["path"] and ".vision" in body["path"]
    assert open(body["path"], "rb").read() == JPEG
    assert (body["width"], body["height"]) == (1920, 1080) and body["source"] == "phone-camera"
    assert "UNTRUSTED" in body["untrusted"] and body["device"] == "android_app"


def test_no_page_with_a_camera_says_so(state):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    _page(state, camera_ok=False)
    status, body = _still(state)
    assert status == 409 and body["code"] == "no_camera_page", body


def test_a_page_that_never_answers_times_out(state, monkeypatch):
    monkeypatch.setattr(camera, "STILL_TIMEOUT_S", 0.3)
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)
    t0 = time.monotonic()
    status, body = _still(state, phone, answer=None)
    assert status == 409 and body["code"] == "timed_out" and time.monotonic() - t0 < 3, body
    assert camera.pending_count() == 0


@pytest.mark.parametrize("answer,code", [
    ({"error": "camera_denied", "message": "NotAllowedError"}, "camera_denied"),
    ({"image": "data:image/png;base64," + base64.b64encode(b"\x89PNG....").decode(), "width": 1, "height": 1},
     "bad_image"),
    ({"image": "data:image/jpeg;base64,!!!notbase64", "width": 1, "height": 1}, "bad_image"),
])
def test_a_refusal_or_a_bad_image_is_a_reason_not_a_file(state, answer, code):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)
    status, body = _still(state, phone, answer=answer)
    assert status == 409 and body["code"] == code, body
    import os
    folder = vision.lane_folder(server._vision_root(state), "procyon")
    assert not folder or not os.path.isdir(folder) or not os.listdir(folder)


def test_an_answer_from_another_socket_is_ignored(state, monkeypatch):
    monkeypatch.setattr(camera, "STILL_TIMEOUT_S", 0.3)
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)
    other = _page(state, native=False)

    async def go():
        task = asyncio.create_task(server.handle_still(_Req({"lane": "procyon", "source": "phone-camera"})))
        await asyncio.sleep(0.05)
        rid = [m for m in phone.sent if m.get("type") == "camera_still"][0]["id"]
        await server._on_control(state, json.dumps({"type": "camera_still", "id": rid, **_jpeg_answer()}), other)
        resp = await task
        return json.loads(resp.text)
    assert asyncio.run(go())["code"] == "timed_out"


# --- mizar on 7d8b470 ---------------------------------------------------------------------------------------------

def test_c2_a_photo_answered_after_stop_looking_is_dropped(state):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)

    async def go():
        task = asyncio.create_task(server.handle_still(_Req({"lane": "procyon", "source": "phone-camera"})))
        await asyncio.sleep(0.05)
        rid = [m for m in phone.sent if m.get("type") == "camera_still"][0]["id"]
        server._vision_voice(state, "Hey procyon, stop looking.")
        await server._on_control(state, json.dumps({"type": "camera_still", "id": rid, **_jpeg_answer()}), phone)
        resp = await task
        return resp.status, json.loads(resp.text)
    status, body = asyncio.run(go())
    assert status == 409 and body["code"] == "no_consent", body
    folder = vision.lane_folder(server._vision_root(state), "procyon")
    assert not os.path.isdir(folder) or not os.listdir(folder)


def test_c2_a_revoke_and_a_new_grant_while_it_was_on_its_way_still_drop_it(state):
    """The photo belongs to the grant it was asked under: a new grant is new consent, not that one."""
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)

    async def go():
        task = asyncio.create_task(server.handle_still(_Req({"lane": "procyon", "source": "phone-camera"})))
        await asyncio.sleep(0.05)
        rid = [m for m in phone.sent if m.get("type") == "camera_still"][0]["id"]
        server._vision_voice(state, "Hey procyon, stop looking.")
        server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
        await server._on_control(state, json.dumps({"type": "camera_still", "id": rid, **_jpeg_answer()}), phone)
        return json.loads((await task).text)
    assert asyncio.run(go())["code"] == "no_consent"


def test_c2_a_revoke_while_the_file_is_being_written_leaves_no_file(state, monkeypatch):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)
    real = camera.write

    def write_then_he_revokes(folder, jpeg):
        path = real(folder, jpeg)
        server._vision_voice(state, "Hey procyon, stop looking.")    # lands between the check and the reply
        return path
    monkeypatch.setattr(camera, "write", write_then_he_revokes)
    status, body = _still(state, phone, answer=_jpeg_answer())
    assert status == 409 and body["code"] == "no_consent", body
    folder = vision.lane_folder(server._vision_root(state), "procyon")
    assert not os.path.isdir(folder) or not os.listdir(folder)


def test_saying_it_again_while_a_photo_is_on_its_way_keeps_it(state):
    """A renewal is the same consent, extended: the photo it was asked under still lands."""
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)

    async def go():
        task = asyncio.create_task(server.handle_still(_Req({"lane": "procyon", "source": "phone-camera"})))
        await asyncio.sleep(0.05)
        rid = [m for m in phone.sent if m.get("type") == "camera_still"][0]["id"]
        server._vision_voice(state, "Hey procyon, you can look through my camera.", his_voice=True)
        await server._on_control(state, json.dumps({"type": "camera_still", "id": rid, **_jpeg_answer()}), phone)
        return (await task).status
    assert asyncio.run(go()) == 200


def test_c6_a_hello_without_the_camera_takes_the_page_off_the_list(state):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)
    assert server._source_state(state, "phone-camera", "procyon") == "ready"
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000}), phone))
    assert phone not in state.camera_clients
    assert server._source_state(state, "phone-camera", "procyon") == "no_device"


def test_a_page_that_only_says_it_is_the_app_is_not_asked_ahead_of_his_phone(state):
    """mizar on 7d8b470: any page with the token could add ?native, say in_app, be asked first and answer with any
    JPEG labelled his camera. In the app means the socket carries his PAIRED device key."""
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)
    impostor = _page(state, claims_app=True)               # token, ?native, in_app: true, no paired key
    status, body = _still(state, phone, answer=_jpeg_answer())
    assert status == 200 and body["device"] == "android_app"
    assert not [m for m in impostor.sent if m.get("type") == "camera_still"]


def test_a_page_that_says_it_is_the_app_alone_is_labelled_a_browser(state):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    impostor = _page(state, claims_app=True)
    status, body = _still(state, impostor, answer=_jpeg_answer())
    assert status == 200 and body["device"] == "browser", body


def test_revoking_the_camera_deletes_its_stills_and_leaves_the_screens(state):
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    phone = _page(state, native=True)
    _, body = _still(state, phone, answer=_jpeg_answer())
    folder = vision.lane_folder(server._vision_root(state), "procyon")
    import os
    screen = os.path.join(folder, "screen-1.png")
    open(screen, "wb").write(b"\x89PNG")
    server._vision_voice(state, "Hey procyon, stop looking through my camera.", his_voice=False)
    assert not os.path.exists(body["path"]) and os.path.exists(screen)


# --- the sources, the CLI and the page ---------------------------------------------------------------------------

def test_each_source_says_its_state_per_lane(state):
    assert vision.SOURCES["screen"]["capabilities"]["region"] and not vision.SOURCES["phone-camera"]["capabilities"][
        "region"]
    assert server._source_state(state, "phone-camera", "procyon") == "needs_consent"
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    assert server._source_state(state, "phone-camera", "procyon") == "no_device"
    _page(state, native=True)
    assert server._source_state(state, "phone-camera", "procyon") == "ready"


def test_the_cli_still_takes_the_phone_camera(monkeypatch):
    sent = {}
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None: sent.update(path=p, payload=payload) or {})
    ns = cli.build_parser().parse_args(["still", "--source", "phone-camera", "--lane", "procyon"])
    cli.cmd_still(ns)
    assert sent["path"] == "/still" and sent["payload"]["source"] == "phone-camera"


def test_the_app_service_socket_is_never_asked(state):
    """The Kotlin service's socket (native hello, no camera) holds no WebView: asking it would only time out."""
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    svc = _Sock()
    state.clients.add(svc)
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000, "native": {
        "protocol": 1, "ops": ["audio"], "app": "0.9.3"}}), svc))
    assert server._source_state(state, "phone-camera", "procyon") == "no_device"


def test_the_shell_answers_a_camera_request_with_one_scaled_jpeg():
    """The shell (/) holds the socket; index.html is the UI frame inside it. Only a phone's shell says it has a camera:
    a laptop browser's webcam would photograph HIM, not what he points the phone at."""
    import pathlib
    page = (pathlib.Path(cli.__file__).parent / "web" / "shell.html").read_text(encoding="utf-8")
    assert "camera_still" in page and "getUserMedia" in page and "image/jpeg" in page
    assert "camera: HAS_CAMERA" in page and "in_app: NATIVE" in page, "the hello says it, every hello"
    assert 'facingMode' in page and "1920" in page
