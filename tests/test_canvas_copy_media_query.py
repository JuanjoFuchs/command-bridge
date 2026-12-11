"""A frame that names its picture with a query (`src="_shot.jpg?v=2"`, the usual way to make a browser fetch a
changed file) still brings the picture with it on `canvas copy`, and a re-copy after the picture changed under the
same name refreshes it. A stale mock nearly reached him because the copy left the old image in the lead's lane: the
reference with a query was never read as the frame's media, so the image was neither copied nor refreshed.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from command_bridge import cli, config
from command_bridge.canvas.server import canvas_root


@pytest.fixture()
def lanes() -> tuple[Path, Path]:
    root = canvas_root(config.DEFAULT_SESSION)
    worker, lead = root / "antares", root / "magnus"
    worker.mkdir(parents=True)
    (worker / "_shot.jpg").write_bytes(b"\xff\xd8 old picture")
    (worker / "mock.html").write_text('<img src="_shot.jpg?v=2" alt="after">\n', encoding="utf-8")
    return worker, lead


def copy(capsys) -> dict:
    assert cli.main(["canvas", "copy", "mock", "--from", "antares", "--lane", "magnus"]) == 0
    return json.loads(capsys.readouterr().out)


def test_a_picture_named_with_a_query_comes_with_the_frame(lanes, capsys):
    worker, lead = lanes
    out = copy(capsys)
    assert out.get("media") == ["_shot.jpg"]
    assert (lead / "_shot.jpg").read_bytes() == (worker / "_shot.jpg").read_bytes()


def test_a_recopy_after_the_picture_changed_under_the_same_name_refreshes_it(lanes, capsys):
    worker, lead = lanes
    copy(capsys)
    (worker / "_shot.jpg").write_bytes(b"\xff\xd8 new picture")
    (worker / "mock.html").write_text('<img src="_shot.jpg?v=3" alt="after">\n', encoding="utf-8")
    copy(capsys)
    assert (lead / "_shot.jpg").read_bytes() == b"\xff\xd8 new picture"


@pytest.mark.parametrize("ref", ['src="_shot.jpg#top"', "src='./_shot.jpg?v=2'", 'poster="_shot.jpg?t=1"',
                                 "![after](_shot.jpg?v=2)"])
def test_every_way_a_frame_names_a_picture_with_a_query_or_fragment_is_read(ref):
    from command_bridge.canvas import folder
    assert "_shot.jpg" in folder.media_refs(ref), ref
    if not ref.startswith("!"):
        assert "_shot.jpg" in folder.embedded_refs(ref), "a drawn picture with a query is the frame's own media"


def test_a_fragment_link_alone_names_no_file():
    from command_bridge.canvas import folder
    assert folder.media_refs('<a href="#top">top</a>') == set()
