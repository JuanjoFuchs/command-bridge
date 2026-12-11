"""Searches and commits show on the fleet canvas, not only reads, writes and edits.

JJ (dev.jsonl turns 6332-6335): "we need to be able to understand and see commands. Right now, we
are only tracking [tool] uses for read, write, and edit ... figure out a way to chart or diagram, in this
canvas, the other ... tooled uses." Shell commands became boxes in 1965f90; searches and commits stayed
invisible: Grep/Glob only bumped a count, a shell `rg`/`grep`/`find` was dropped as trivial, and a commit was
the `git` box's sub only when git made the busiest six.

Plan agreed with vela (2026-11-13): ONE "search" box (sub grep / glob / rg / find) and ONE "web" box (sub
search / fetch) on the existing command-box path, so no box per pattern; a commit lands on the REPO it changed,
as a tick in that repo box's title row. Fleet parser only: the gatherer's /entities carries neither.
"""
import datetime as dt
import json
import os
import shutil
import subprocess

import pytest

from command_bridge import fleet, server

INDEX = open(os.path.join(server.WEB_DIR, "index.html"), encoding="utf-8").read()
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _line(tid, name, inp, ts, cwd=None):
    o = {"timestamp": ts, "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}
    if cwd:
        o["cwd"] = cwd
    return json.dumps(o)


def _ingest(*lines):
    st = {"files": {}, "counts": fleet._blank_counts(), "last": None, "since": None}
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    for ln in lines:
        fleet._ingest_line(ln, st, since)
    return st


NOW = dt.datetime.now(dt.timezone.utc).isoformat()


def test_search_tools_and_shell_searches_are_one_search_box():
    st = _ingest(_line("a", "Grep", {"pattern": "foo", "path": "D:/x"}, NOW),
                 _line("b", "Glob", {"pattern": "**/*.py"}, NOW),
                 _line("c", "Bash", {"command": "rg -n bar D:/x"}, NOW),
                 _line("d", "Bash", {"command": "cd D:/x && grep -rn baz . | head"}, NOW),
                 _line("e", "PowerShell", {"command": "find . -name '*.md'"}, NOW))
    cmds = st["cmds"]
    assert set(cmds) == {"search grep", "search glob", "search rg", "search find"}, cmds
    assert all(r["cmd"] == "search" for r in cmds.values())
    assert cmds["search grep"]["n"] == 2 and cmds["search grep"]["in_chars"] > 0
    assert st["counts"]["search"] == 5


def test_a_grep_used_as_a_filter_is_not_a_search():
    st = _ingest(_line("a", "Bash", {"command": "git log --oneline | grep fix"}, NOW))
    assert not any(k.startswith("search") for k in st.get("cmds", {})), st.get("cmds")


@pytest.mark.parametrize("cmd, want", [
    # mizar on 7a8d775
    ("gci -r | sls foo", ["select-string"]),
    ("Get-Content x.md | Select-String y", ["select-string"]),
    ("sls -Path *.md -Pattern foo", ["select-string"]),
    ("findstr /s foo *.txt", ["findstr"]),
    ("rg.exe -n foo", ["rg"]),
    ('& "C:\\Program Files\\rg\\rg.exe" -n foo .', ["rg"]),
    ('"C:/tools/rg.exe" foo', ["rg"]),
    ("git log --oneline | grep fix", []),            # a grep filtering another command's output
    ("echo 'rg foo'", []),
])
def test_shell_search_heads(cmd, want):
    assert fleet.shell_searches(cmd) == want


@pytest.mark.parametrize("cmd, cwd, want", [
    # mizar on 7a8d775: options before `commit`, commit-tree, a quoted mention, and a `cd` first
    ("git -c user.name=x commit -m y", "D:/r", ["D:/r"]),
    ("git --no-pager commit -m y", "D:/r", ["D:/r"]),
    ("git -C D:/a -c core.x=1 commit -m y", "D:/r", ["D:/a"]),
    ('git -C "D:/a b" commit -m y', "D:/r", ["D:/a b"]),
    ("git commit-tree abc -m x", "D:/r", []),
    ('echo "git commit -m x"', "D:/r", []),
    ("cd D:/a && git commit -m x", "D:/r", ["D:/a"]),
    ("Set-Location D:/a; git commit -m x", "D:/r", ["D:/a"]),
    ("git -C sub commit -m x", "D:/r", ["D:/r/sub"]),
    ("git add -A && git commit -m x && git push", "D:/r", ["D:/r"]),
    # mizar on 2e15280: separators inside quotes or a commit message are text, not commands
    ('echo "a; git commit -m x"', "D:/r", []),
    ('git commit -m "fix a; git commit b"', "D:/r", ["D:/r"]),
    ("git commit -m \"$(cat <<'EOF'\nTitle\n\ngit commit counts now\nEOF\n)\"", "D:/r", ["D:/r"]),
    ("git commit -m \"$(cat <<'EOF'\nTitle\ncd D:/elsewhere first\nEOF\n)\" && git -C sub commit --amend",
     "D:/r", ["D:/r", "D:/r/sub"]),
    ("git commit -F - <<'EOF'\nTitle\n\ncd D:/a; git commit -m x\nEOF", "D:/r", ["D:/r"]),   # a bare heredoc body
    ("git -C D:/r commit -m @'\nTitle\ngit -C D:/a commit; cd D:/b\n'@", "D:/x", ["D:/r"]),  # a here-string
    ('git commit -m @"\nTitle; git commit\n"@ ; git -C D:/b commit -m y', "D:/r", ["D:/r", "D:/b"]),
    # quotes INSIDE a message: a $( ) body and a here-string body hold quotes of their own
    ("git commit -m \"$(cat <<'EOF'\nSay \"hi\"; it's fine; git -C D:/a commit\nEOF\n)\"", "D:/r", ["D:/r"]),
    ("git commit -m \"$(cat <<'EOF'\n3\" screens (a); git -C D:/a commit\nEOF\n)\"", "D:/r", ["D:/r"]),
    ("git commit -m @'\nit's done; git -C D:/a commit\n'@", "D:/r", ["D:/r"]),
    ("git commit --amend --no-edit", "D:/r", ["D:/r"]),
    ("GIT_AUTHOR_DATE=x git commit -m y", "D:/r", ["D:/r"]),       # an env prefix
    ("git -C $repo commit -m y", "D:/r", ["$repo"]),                # a variable stays as written
    ("pushd D:/a; git commit -m x; popd; git commit -m y", "D:/r", ["D:/a", "D:/r"]),
    ("git -C D:/a commit -m x && git -C D:/b commit -m y", "D:/r", ["D:/a", "D:/b"]),
    ("git log --grep commit", "D:/r", []),
    ("git config commit.gpgsign false", "D:/r", []),
])
def test_commits_in_a_command_line(cmd, cwd, want):
    assert [(d or "").replace("\\", "/") for d in fleet.commits_in(cmd, cwd)] == want


@pytest.mark.parametrize("cmd, want", [
    # mizar on 2e15280: a pipe or separator inside quotes is text
    ('echo "x | sls y"', []),
    ('echo "a; rg foo"', []),
    ("git commit -m 'use rg; grep is slow'", []),
    ("git commit -m \"$(cat <<'EOF'\nTitle\nrg foo | sls x\nEOF\n)\"", []),
    ("grep -rn foo . | head -5", ["grep"]),
    ("find . -name '*.py' | xargs grep foo", ["find"]),
    ("Get-ChildItem -Recurse | Select-String foo | Select-Object -First 3", ["select-string"]),
    ("rg foo && rg bar", ["rg", "rg"]),
    ("rg 'a|b' src", ["rg"]),
])
def test_shell_searches_read_quotes(cmd, want):
    assert fleet.shell_searches(cmd) == want


def test_web_search_and_fetch_are_one_web_box():
    st = _ingest(_line("a", "WebSearch", {"query": "q"}, NOW), _line("b", "WebFetch", {"url": "https://e.x"}, NOW))
    assert set(st["cmds"]) == {"web search", "web fetch"}


def test_a_sub_agent_spawn_is_one_agent_box_by_its_type():
    # The Agent tool drew nothing (procyon, 2026-11-13); now one box per type, never one per description.
    st = _ingest(_line("a", "Agent", {"description": "find x", "prompt": "p" * 300, "subagent_type": "Explore"}, NOW),
                 _line("b", "Agent", {"description": "find y", "prompt": "q", "subagent_type": "Explore"}, NOW),
                 _line("c", "Task", {"description": "old name", "prompt": "r"}, NOW),
                 json.dumps({"timestamp": NOW, "message": {"content": [
                     {"type": "tool_result", "tool_use_id": "a", "content": "z" * 500}]}}))
    assert set(st["cmds"]) == {"agent Explore", "agent"}
    box = st["cmds"]["agent Explore"]
    assert box["n"] == 2 and box["in_chars"] > 300 and box["out_chars"] == 500


@pytest.mark.parametrize("junk", [["Explore"], 7, {"x": 1}, "", "   "])
def test_only_a_real_type_name_labels_the_agent_box(junk):
    """mizar on 1af73ca: a malformed log's list, number or dict subagent_type must not become a box label."""
    st = _ingest(_line("a", "Agent", {"prompt": "p", "subagent_type": junk}, NOW))
    assert set(st["cmds"]) == {"agent"} and st["cmds"]["agent"]["sub"] is None


def test_a_search_result_feeds_the_box_its_tokens_out():
    st = _ingest(_line("a", "Grep", {"pattern": "foo"}, NOW),
                 json.dumps({"timestamp": NOW, "message": {"content": [
                     {"type": "tool_result", "tool_use_id": "a", "content": "x" * 400}]}}))
    assert st["cmds"]["search grep"]["out_chars"] == 400


def test_a_commit_lands_on_the_repo_it_changed(tmp_path):
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    st = _ingest(_line("a", "Bash", {"command": f"git -C {repo.as_posix()} commit -q -m x"}, NOW, cwd=str(other)),
                 _line("b", "Bash", {"command": "git commit -m y"}, NOW, cwd=str(repo / "sub")),
                 _line("c", "Bash", {"command": "git commit -m z"}, NOW, cwd=str(other)),
                 _line("d", "Bash", {"command": "git log -1"}, NOW, cwd=str(repo)))
    by_repo = fleet.commits_by_repo(st["commit_dirs"])
    assert by_repo["myrepo"]["n"] == 2 and by_repo["other"]["n"] == 1
    assert st["counts"]["commits"] == 3, "`git -C <dir> commit` is a commit too (the text 'git commit' missed it)"
    assert by_repo["myrepo"]["t"] == pytest.approx(dt.datetime.fromisoformat(NOW).timestamp())


def test_the_board_carries_commits_per_repo(tmp_path, monkeypatch):
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    log = tmp_path / "s.jsonl"
    log.write_text(_line("a", "Bash", {"command": "git commit -m x"}, NOW, cwd=str(repo)) + "\n", encoding="utf-8")
    act = fleet._read_claude_log(str(log), dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1), store={})
    assert act["commit_dirs"]
    merged = fleet._merge_activity(act, act)
    assert fleet.commits_by_repo(merged["commit_dirs"])["myrepo"]["n"] == 2, "a sub-agent's commits add up"


def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@needs_node
def test_the_repo_box_commit_tick():
    js = _block(INDEX, "function commitTick(") + "\nconsole.log(JSON.stringify([" \
        "commitTick(null, 1000), commitTick({n: 3, t: 1000 - 240}, 1000), commitTick({n: 1, t: 995}, 1000)," \
        "commitTick({n: 2, t: 1000 - 7200}, 1000)]));"
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    none, older, fresh, hours = out
    assert none is None
    assert older == {"text": "\u27133 \u00b7 4m", "lit": False}
    assert fresh == {"text": "\u27131 \u00b7 5s", "lit": True}
    assert hours["text"] == "\u27132 \u00b7 2h"


def test_the_page_draws_the_tick_from_the_lanes_commits():
    assert "repo_commits" in INDEX and "commitTick(" in INDEX
