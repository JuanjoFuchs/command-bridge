"""`status` says which code the serve runs and what its companion watch last saw.

vela (JJ's rule, "Do the proper fix"): after a restart, whether a merged change is live
could only be inferred from the process start time against commit times, which can't see a dirty or other
tree; and the TNI companion watch stamps nothing until it acts, so "it is watching" was unprovable.

`code` is taken once when `serve` starts: the commit of the checkout the package was imported from, whether
tracked files differed from it, and when. `companion_watch` is the watch loop's own record: on, watching (the
loop is running), paused, and its last look (when, and what `watch_once` returned). It is `companion_watch`, not
`companion`: the CLI's summary already reports a paused companion as `companion: "paused since HH:MM"`.
"""
import asyncio
import subprocess

import pytest

from command_bridge import companion, server


def _git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@example.invalid")
    _git(r, "config", "user.name", "t")
    (r / "a.py").write_text("x = 1\n")
    _git(r, "add", "a.py")
    _git(r, "commit", "-q", "-m", "one")
    return r


def test_code_names_the_commit_and_a_clean_tree(repo):
    got = server.code_info(repo, now=1000.0)
    assert got == {"commit": _git(repo, "rev-parse", "HEAD"), "dirty": False, "started_at": 1000.0}


def test_a_tracked_change_makes_it_dirty_and_an_untracked_file_does_not(repo):
    (repo / "scratch.txt").write_text("not tracked\n")
    assert server.code_info(repo, now=1.0)["dirty"] is False
    (repo / "a.py").write_text("x = 2\n")
    assert server.code_info(repo, now=1.0)["dirty"] is True


def test_a_copy_nested_inside_another_checkout_is_not_that_checkouts_commit(repo):
    """found on c555faa: `git -C <package parent>` walks up to an enclosing repo, so a copy of the
    package inside another checkout reported the OUTER repo's HEAD as proven. Only the package's own top counts."""
    nested = repo / "vendor" / "command-bridge"
    nested.mkdir(parents=True)
    assert server.code_info(nested, now=2.0) == {"commit": None, "dirty": None, "started_at": 2.0}


def test_a_subfolder_of_the_checkout_is_not_its_top_either(repo):
    (repo / "pkg").mkdir()
    assert server.code_info(repo / "pkg", now=3.0)["commit"] is None


def test_no_checkout_is_no_commit_never_an_error(tmp_path):
    assert server.code_info(tmp_path / "not-a-repo", now=5.0) == {"commit": None, "dirty": None, "started_at": 5.0}


def test_the_snapshot_carries_both(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(server, "SERVE_CODE", {"commit": "abc1234", "dirty": False, "started_at": 9.0})
    snap = server.TunnelState("t", token=None).snapshot()
    assert snap["code"] == {"commit": "abc1234", "dirty": False, "started_at": 9.0}
    assert set(snap["companion_watch"]) >= {"on", "watching", "paused", "last_look_at", "last_look"}


def test_the_watch_records_each_look_and_says_when_it_stops(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(companion, "STATE", {**companion.STATE, "watching": False, "last_look_at": None,
                                             "last_look": None})
    monkeypatch.setattr(companion, "watch_once", lambda: {"skipped": "up"})
    seen = {}

    async def go():
        task = asyncio.create_task(server._companion_loop({}, 0.01))
        await asyncio.sleep(0.1)
        seen["during"] = companion.status_view()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        seen["after"] = companion.status_view()

    asyncio.run(go())
    assert seen["during"]["watching"] is True
    assert seen["during"]["last_look"] == {"skipped": "up"} and seen["during"]["last_look_at"] is not None
    assert seen["after"]["watching"] is False


def test_a_paused_companion_shows_in_the_view(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    companion.pause()
    try:
        v = companion.status_view()
        assert v["paused"] is True and v["paused_since"]
    finally:
        companion.resume()


def test_the_volatile_watch_does_not_wake_every_watch():
    """Its last look moves every 30 s; a push for only that would wake each waiting `watch` for nothing."""
    assert "companion_watch" in server._STATUS_VOLATILE


def test_describe_lists_both_fields():
    from command_bridge import cli
    returns = cli.DESCRIBE["commands"]["status"]["returns"]
    assert "code" in returns and "companion_watch" in returns
