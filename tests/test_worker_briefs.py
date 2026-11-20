"""In liaison mode a watch delivers briefs without `--context`.

vela, 2026-10-28, its first session: it armed a background `watch --lane vela` with no `--context`,
magnus briefed it twice (11:04, 11:15), and the watch never woke — magnus had to ask *"status? Did
you get my 11:04 brief?"*. In liaison mode the brief IS the channel between lead and workers, so a
watch that cannot receive one is a deaf lane. `say`'s own `liaison_mode` refusal tells the worker to
"keep your watch armed" and never mentioned the flag.

Driven through the real `cmd_watch` loop with the scripted fake from test_watch_idle.
"""
import pytest

import command_bridge.cli as cli
from tests.test_watch_idle import Fake, _args, _status


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
    monkeypatch.setattr(cli, "BRIEF_SETTLE_S", 0.0)


BRIEF = {"text": "[from magnus] your first task", "at": "11:04"}


def test_a_liaison_workers_watch_returns_the_brief_without_the_flag(monkeypatch):
    s = _status(lane="magnus", lanes=["magnus", "vela"], liaisons={"magnus": []},
                lane_briefs_pending={"vela": 1})
    Fake([s], briefs=[BRIEF]).install(monkeypatch)
    out = cli.cmd_watch(_args(lane="vela", idle=None))
    assert out["reason"] == "context"
    assert out["context"] == [BRIEF]
    assert "--context" in out["next"]


def test_without_liaison_mode_the_flag_is_still_opt_in(monkeypatch):
    """A voice agent fed by brains opted in with `--context` (2026-10-06); outside liaison mode
    nothing changes for a watch that did not ask."""
    s = _status(lanes=["magnus", "vela"], liaisons={}, lane_briefs_pending={"vela": 1})
    Fake([s], briefs=[BRIEF]).install(monkeypatch)
    out = cli.cmd_watch(_args(lane="vela", idle=None))
    assert out["reason"] != "context"
