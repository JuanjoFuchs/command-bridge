"""Shell commands as fleet activity (JJ): "git would be the box, and inside of git we
would have status, commit." `normalize_command` turns a free-text command line into the
(command, subcommand) pairs the fleet charts, dropping noise rather than inventing commands."""
import datetime as dt
import json
import os
import time

from command_bridge import fleet
from command_bridge.fleet import normalize_command as nc


def test_a_tool_with_subcommands_keeps_the_subcommand():
    assert nc("git status") == [("git", "status")]
    assert nc("git -C /d/x commit -F msg.txt") == [("git", "commit")]
    assert nc("COMMAND_BRIDGE_TOKEN=abc /d/x/bin/command-bridge watch --lane magnus --since 7") == \
        [("command-bridge", "watch")]


def test_a_chain_counts_each_invocation_and_drops_trivial_utilities():
    assert nc("cd /x && git add a.py && git commit -m hi") == [("git", "add"), ("git", "commit")]
    assert nc("ls -la /tmp; cat foo | grep bar") == []


def test_a_script_is_charted_as_the_script():
    # (its word is a subcommand only when the script declares it; this one isn't on disk: tests/test_fleet_script_subs.py)
    assert nc("python D:/v/scripts/fleet.py register") == [("fleet.py", None)]
    assert nc("pwsh -NoProfile -File scripts/herdr-grid.ps1 -Relaunch") == [("herdr-grid.ps1", None)]
    assert nc("python scripts/herdr.py pane list --repo x") == [("herdr", "pane")]   # a script named for a listed tool


def test_inline_code_is_one_python_call_not_its_statements():
    assert nc('python -c "import json; print(1)\nfor x in y: pass"') == [("python", "-c (inline)")]


def test_what_runs_after_a_typed_text_counts_and_the_text_never_does():
    assert nc("cat > a.py <<'EOF'\nnpm test\nEOF\npython a.py; git push") == [("a.py", None), ("git", "push")]
    assert nc("cat > a.py <<-EOF\n  EOF\nnpm test\n\tEOF\npython a.py") == [("a.py", None)]
    assert nc("cat <<'A' <<'B'\nB\nnpm test\nA\ncargo run\nB\ngit push") == [("git", "push")]
    # a marker behind a space, or never there: nothing after the `<<` is a command
    assert nc("git status; cat > a.py <<'EOF'\nnpm test\n EOF\npython a.py") == [("git", "status")]
    assert nc("cat <<'EOF' | npm test") == []


def test_a_quoted_path_beside_a_typed_text_is_the_program_it_names():
    """...and no word after it, nor any word of a quoted message, is a command."""
    after = "cat > a.md <<'EOF'\nx\nEOF\n"
    assert nc(after + r'& "C:\Program Files\Git\bin\git.exe" push') == [("git", "push")]
    assert nc(r'& "C:\Program Files\Git\bin\git.exe" push; ' + after) == [("git", "push")]
    assert nc(after + r'python "E:\garden shed\seeds\water.py" turnip') == [("water.py", None)]
    # (bash reads on past a `\"`, PowerShell ends the folder there: cut)
    assert nc(after + r'cd "E:\garden shed\"; python water.py; echo "wet; turnip"') == []
    assert nc(after + r"""python "E:\Ada's kitchen\stir.py" turnip""") == [("stir.py", None)]
    assert nc(after + r'git commit -m "a \"warm\" kettle; turnip"; git push') == [("git", "commit")]


def test_no_word_of_a_quoted_text_or_a_comment_is_a_command():
    """The cases every reader of a command line shares: the same file as TNI's tests/fixtures/quoted-text.json. A word that
    starts with `priv` is text. A line is read as far as its quotes are sure, and what stands before the cut is kept."""
    with open(os.path.join(os.path.dirname(__file__), "fixtures", "quoted-text.json"), encoding="utf-8") as f:
        cases = json.load(f)
    assert [(name, nc(line)) for name, line in cases["texts"] if "priv" in str(nc(line))] == []
    # (one named difference: this parser counts the shell or the wrapper itself, not the commands it is given)
    shell = {"a shell given its commands": [["bash", None]], "a program by its quoted path, given to cmd": [["cmd", None]],
             "a wrapper's folder with a space in it": [["env", None]]}
    for name, line, runs in cases["read"]:
        assert [list(r) for r in nc(line)] == shell.get(name, runs), name


def test_a_long_line_is_read_in_one_pass():
    """200 KB of short quotes: reading back over the whole line at each one took over ten seconds."""
    started = time.perf_counter()
    assert nc("echo " + "'a' \"b/c\" " * 20_000 + "; git push") == [("git", "push")]
    assert time.perf_counter() - started < 5


def test_a_quoted_word_is_never_a_subcommand():
    assert nc('claude -p "privone"; claude -p "privone two"; codex exec "privone"') == [("claude", None), ("claude", None), ("codex", "exec")]
    assert nc('gh -R "o" pr list; npm --prefix "a b" test; docker "privone"') == [("gh", "pr"), ("npm", "test"), ("docker", None)]
    assert nc('git push; "fix it" privone') == [("git", "push")]          # (a text is no command, and what follows it is no other)
    assert nc('M="x y" git push; python "a.py" privone') == [("git", "push"), ("a.py", None)]
    assert nc("git commit -m \"$(cat <<'EOF'\nsay \"x; privone\nEOF\n)\" && git push") == [("git", "commit"), ("git", "push")]


def test_a_function_the_line_defines_is_no_command():
    assert nc("t(){ npm test; }; t; git push") == [("git", "push")]


def test_the_reader_records_commands_per_subcommand(tmp_path):
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    def use(cmd, tid):
        return json.dumps({"timestamp": ts, "message": {"content": [
            {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd}}]}})

    def result(tid, text):
        return json.dumps({"timestamp": ts, "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "content": text}]}})
    log = tmp_path / "s.jsonl"
    log.write_text("\n".join([use("git status", "t1"), result("t1", "x" * 400),
                              use("git status", "t2"), use("git diff", "t3")]) + "\n",
                   encoding="utf-8")
    fleet._LOG_STATE.pop(str(log), None)
    act = fleet._read_claude_log(str(log), dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1))
    cmds = act["commands"]
    assert cmds["git status"]["n"] == 2 and cmds["git status"]["sub"] == "status"
    assert cmds["git diff"]["n"] == 1
    assert act["last_activity_epoch"] is not None
    # tokens IN = the invocation text; tokens OUT = the tool result, credited to the command it answers
    assert cmds["git status"]["in_chars"] == 2 * len("git status")
    assert cmds["git status"]["out_chars"] == 400
    assert cmds["git diff"]["out_chars"] == 0
    # the LATEST run of git status had no result yet, so its last_out resets while totals keep the first
    assert cmds["git status"]["last_in_chars"] == len("git status")
    assert cmds["git status"]["last_out_chars"] == 0
