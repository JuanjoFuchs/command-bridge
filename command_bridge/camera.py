"""Vision slice 2: one still from his phone's camera, asked of a page over its own socket (vela 2026-11-18 14:04).

The camera is on the PHONE, so the server cannot grab it as it grabs the laptop screen: it asks a page that said in its
`hello` that it has a camera (the app's WebView first) for one still, and waits for the answer on the SAME socket. The
photo travels over the page socket (8 MB message limit), not a POST (1 MB). An answer from any other socket is ignored:
only the page that was asked can answer.

Pure bookkeeping and decoding here; the consent check, the page pick and the file live in the server.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import itertools
import os
import time
from typing import Any

STILL_TIMEOUT_S = 15.0           # his phone may need a moment to wake the camera and settle exposure
MAX_JPEG_BYTES = 6 * 1024 * 1024
_JPEG_PREFIX = "data:image/jpeg;base64,"

_ids = itertools.count(1)
_pending: dict[str, tuple[Any, asyncio.Future]] = {}


def pending_count() -> int:
    return len(_pending)


def ask(ws: Any) -> tuple[str, asyncio.Future]:
    """Open a request to `ws`: (id, a future its answer resolves)."""
    rid = f"cam-{int(time.time())}-{next(_ids)}"
    fut = asyncio.get_running_loop().create_future()
    _pending[rid] = (ws, fut)
    return rid, fut


def done(rid: str) -> None:
    _pending.pop(rid, None)


def answer(ws: Any, msg: dict) -> bool:
    """A page's `camera_still` message. Resolves its request only when it came from the socket that was asked."""
    entry = _pending.get(str(msg.get("id") or ""))
    if entry is None or entry[0] is not ws:
        return False
    _ws, fut = entry
    if not fut.done():
        fut.set_result(msg)
    return True


def decode(msg: dict) -> dict[str, Any]:
    """The page's answer → {jpeg, width, height} or {error, code}. Only a JPEG data URL with JPEG bytes is a photo."""
    if msg.get("error"):
        code = "camera_denied" if str(msg.get("error")) == "camera_denied" else "camera_failed"
        return {"error": f"the phone page could not take the photo: {str(msg.get('message') or msg['error'])[:200]}",
                "code": code,
                "remedy": "ask him to allow the camera for Command Bridge on his phone" if code == "camera_denied"
                else "ask him to check the phone, then try again"}
    img = msg.get("image")
    if not isinstance(img, str) or not img.startswith(_JPEG_PREFIX):
        return {"error": "the phone page answered with something that is not a JPEG", "code": "bad_image"}
    try:
        data = base64.b64decode(img[len(_JPEG_PREFIX):], validate=True)
    except (binascii.Error, ValueError):
        return {"error": "the phone page's JPEG is not valid base64", "code": "bad_image"}
    if not data.startswith(b"\xff\xd8\xff") or len(data) > MAX_JPEG_BYTES:
        return {"error": "the phone page's image is not a JPEG of a sane size", "code": "bad_image"}
    w, h = msg.get("width"), msg.get("height")
    ok = all(isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 10000 for v in (w, h))
    return {"jpeg": data, "width": w if ok else None, "height": h if ok else None}


def write(folder: str, jpeg: bytes) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, time.strftime("camera-%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}.jpg")
    with open(path, "wb") as fh:
        fh.write(jpeg)
    return path
