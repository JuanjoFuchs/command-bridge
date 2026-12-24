"""Which documents are in each agent's context window, and which agents have a given guide.

JJ (by voice from the car): *"it would be nice if we could somehow see which guides or which
documents from [my notes] in other repos are currently or have been read since the last compaction,
meaning are currently in the agent's context window. And in which agent's context window?"* View (2).

What counts: a main-chain Read of a .md document, or an @-file attachment of one, AFTER the lane's last
`compact_boundary` (what came before was summarised away). A Read with offset/limit is marked partial,
because a partial read reads as complete to the agent (vela, 2026-11-13 12:19). Sub-agent reads
(isSidechain) are not the agent's context. Per lane on the activity push (the card hover lists them), and
the cross view, doc -> lanes, as `command-bridge context docs`, which a lead draws as a frame when he asks.
"""
import json
import pathlib
import shutil
import subprocess
import types

import pytest

from command_bridge import cli, context_fill, server

INDEX = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
VAULT = "D:\\dev\\notes\\"


def _call(name, inp, ts, side=False):
    return json.dumps({"type": "assistant", "isSidechain": side, "timestamp": ts, "message": {"content": [
        {"type": "tool_use", "name": name, "id": "t-" + ts, "input": inp}]}})


def _ok(ts, side=False):
    """A plain successful tool result for the call made at `ts` (no file metadata)."""
    return json.dumps({"type": "user", "isSidechain": side, "timestamp": ts, "toolUseResult": {"stdout": "..."},
                       "message": {"content": [{"type": "tool_result", "tool_use_id": "t-" + ts,
                                                "is_error": False, "content": "..."}]}})


def _err(ts, text):
    return json.dumps({"type": "user", "timestamp": ts, "toolUseResult": "Error: " + text,
                       "message": {"content": [{"type": "tool_result", "tool_use_id": "t-" + ts,
                                                "is_error": True, "content": text}]}})


def _read(path, ts, side=False, result=True, **extra):
    """A Read call and, unless `result=False`, its plain successful result (two log lines)."""
    call = _call("Read", {"file_path": path, **extra}, ts, side)
    return call + ("\n" + _ok(ts, side) if result else "")


def _bash(cmd, ts, error=None, **result_flags):
    call = _call("Bash", {"command": cmd, "description": "x"}, ts)
    if error:
        return call + "\n" + _err(ts, error)
    res = json.loads(_ok(ts))
    res["toolUseResult"].update(result_flags)
    return call + "\n" + json.dumps(res)


def _attach(path, ts):
    return json.dumps({"type": "attachment", "timestamp": ts,
                       "attachment": {"type": "file", "filename": path, "displayPath": path}})


BOUNDARY = json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-11-13T12:00:00Z",
                       "compactMetadata": {"preTokens": 780000, "postTokens": 12000}})


# --------------------------------------------------------------------------- the reader

def test_reads_after_the_last_compaction_are_the_context():
    lines = [_read(VAULT + "Old Guide.md", "2026-11-13T11:00:00Z"),
             BOUNDARY,
             _read(VAULT + "Tool Guide.md", "2026-11-13T12:01:00Z"),
             _attach(VAULT + "Style Rules.md", "2026-11-13T12:02:00Z"),
             _read("D:\\dev\\command-bridge\\AGENTS.md", "2026-11-13T12:03:00Z"),
             _read("D:\\dev\\command-bridge\\command_bridge\\cli.py", "2026-11-13T12:04:00Z"),
             _read(VAULT + "Sub Agent Only.md", "2026-11-13T12:05:00Z", side=True)]
    docs = context_fill.docs_from_lines(lines)
    names = [d["name"] for d in docs]
    assert names == ["AGENTS.md", "Style Rules.md", "Tool Guide.md"]  # newest first
    assert all(not d["partial"] for d in docs)
    assert docs[1]["via"] == "attachment" and docs[0]["via"] == "read"


def test_a_partial_read_is_marked_and_a_later_full_read_clears_it():
    p = VAULT + "Project.md"
    only_part = context_fill.docs_from_lines([_read(p, "2026-11-13T12:01:00Z", offset=215, limit=200)])
    assert only_part[0]["partial"] is True
    both = context_fill.docs_from_lines([_read(p, "2026-11-13T12:01:00Z", limit=200),
                                         _read(p, "2026-11-13T12:05:00Z")])
    assert len(both) == 1 and both[0]["partial"] is False and both[0]["at"] == "2026-11-13T12:05:00Z"


def _result(path, start, num, total, ts, capped=False):
    """The result of the Read made at `ts`, with the file metadata the harness logs."""
    f = {"filePath": path, "startLine": start, "numLines": num, "totalLines": total}
    if capped:
        f["truncatedByTokenCap"] = True
    return json.dumps({"type": "user", "timestamp": ts, "toolUseResult": {"type": "text", "file": f},
                       "message": {"content": [{"type": "tool_result", "tool_use_id": "t-" + ts}]}})


def test_a_read_the_harness_cut_short_is_partial_and_the_rest_completes_it():
    # 2026-11-13: procyon read Project.md with no offset or limit; the harness capped it at
    # lines 1-214 of 744 ("PARTIAL view"), so offset/limit alone called it whole. The result says.
    p, t1, t2 = VAULT + "Project.md", "2026-11-13T11:15:00Z", "2026-11-13T11:16:00Z"
    capped = [_read(p, t1, result=False), _result(p, 1, 214, 744, t1, capped=True)]
    assert context_fill.docs_from_lines(capped)[0]["partial"] is True
    rest = capped + [_read(p, t2, result=False, offset=215), _result(p, 215, 530, 744, t2)]
    assert context_fill.docs_from_lines(rest)[0]["partial"] is False      # 1-214 + 215-744 = all of it
    gap = capped + [_read(p, t2, result=False, offset=400), _result(p, 400, 345, 744, t2)]
    assert context_fill.docs_from_lines(gap)[0]["partial"] is True        # 215-399 never read


def test_a_read_that_errored_puts_nothing_in_the_window():
    # mizar FAIL on bacf4f8 (vela, 2026-11-13 12:30): "File content exceeds maximum allowed tokens" showed as
    # read whole — a big guide never received, reported as in the window. The dangerous case.
    p, t1, t2 = VAULT + "Big Guide.md", "2026-11-13T12:01:00Z", "2026-11-13T12:02:00Z"
    err = [_read(p, t1, result=False), _err(t1, "File content (31000 tokens) exceeds maximum allowed tokens")]
    assert context_fill.docs_from_lines(err) == []
    then_part = err + [_read(p, t2, result=False, limit=300), _result(p, 1, 300, 2000, t2)]
    assert context_fill.docs_from_lines(then_part)[0]["partial"] is True
    assert context_fill.docs_from_lines([_read(p, t1, result=False)]) == []   # no result yet: not received


def test_a_md_read_through_the_shell_counts_and_a_slice_is_partial():
    # mizar's gap (b): a guide read in `sed -n` fragments must not look whole.
    g = "D:/dev/notes/Style Guide.md"
    docs = context_fill.docs_from_lines([
        _bash(f'cat "{g}"', "2026-11-13T12:01:00Z"),
        _bash("sed -n 1,80p 'D:/dev/notes/Debugging Guide.md'", "2026-11-13T12:02:00Z"),
        _bash("head -40 D:/dev/command-bridge/AGENTS.md | grep x", "2026-11-13T12:03:00Z"),
        _bash("cat D:/x/Missing.md", "2026-11-13T12:04:00Z", error="No such file"),
        _bash("git -C D:/dev/command-bridge log --oneline -- README.md", "2026-11-13T12:05:00Z")])
    got = {d["name"]: (d["partial"], d["via"]) for d in docs}
    assert got == {"Style Guide.md": (False, "shell"), "Debugging Guide.md": (True, "shell"),
                   "AGENTS.md": (True, "shell")}


def test_a_whole_cat_cut_down_later_in_the_pipeline_or_by_the_harness_is_partial():
    # mizar on 893e587: (1) a slicer after the cat; (2) the harness truncating the cat's output, which it
    # logs as `persistedOutputPath` (the agent saw a preview), or an interrupted / backgrounded command.
    g = "D:/dev/notes/{}.md"
    docs = context_fill.docs_from_lines([
        _bash(f"cat {g.format('Piped')} | head -50", "2026-11-13T12:01:00Z"),
        _bash(f"cat {g.format('Cut')} | cut -c1-80", "2026-11-13T12:02:00Z"),
        _bash(f"cat {g.format('Grepped')} | grep -n rule", "2026-11-13T12:03:00Z"),
        _bash(f"cat {g.format('Huge')}", "2026-11-13T12:04:00Z",
              persistedOutputPath="C:/tmp/out.txt", persistedOutputSize=120000),
        _bash(f"cat {g.format('Stopped')}", "2026-11-13T12:05:00Z", interrupted=True),
        _bash(f"cat {g.format('Whole')} | tr -d x", "2026-11-13T12:06:00Z")])
    got = {d["name"]: d["partial"] for d in docs}
    assert got == {"Piped.md": True, "Cut.md": True, "Grepped.md": True, "Huge.md": True,
                   "Stopped.md": True, "Whole.md": False}


def test_a_pipeline_ending_in_a_counter_puts_no_text_in_the_window():
    # mizar on 5825dba: `cat G.md | wc -l` showed G whole, but wc shows none of G's text.
    g = "D:/dev/notes/{}.md"
    assert context_fill.docs_from_lines([
        _bash(f"cat {g.format('Counted')} | wc -l", "2026-11-13T12:01:00Z"),
        _bash(f"cat {g.format('Matched')} | grep -c rule", "2026-11-13T12:02:00Z"),
        _bash(f"cat {g.format('Tallied')} | sort | uniq -c", "2026-11-13T12:03:00Z"),
        _bash(f"grep -c x {g.format('Direct')}", "2026-11-13T12:04:00Z")]) == []
    backgrounded = context_fill.docs_from_lines([
        _bash(f"cat {g.format('Later')}", "2026-11-13T12:07:00Z", backgroundTaskId="b1")])
    assert backgrounded == []          # its output went to a task file, not into the window


def test_an_in_place_sed_is_an_edit_not_a_read():
    assert context_fill.docs_from_lines([
        _bash("sed -i 's/a/b/' D:/dev/notes/Note.md", "2026-11-13T12:01:00Z"),
        _bash("sed --in-place=.bak 's/a/b/' D:/x/Other.md", "2026-11-13T12:02:00Z")]) == []


def test_the_same_document_by_two_spellings_is_one():
    docs = context_fill.docs_from_lines([_read("D:\\dev\\notes\\A.md", "2026-11-13T12:01:00Z"),
                                         _read("D:/dev/notes/A.md", "2026-11-13T12:02:00Z")])
    assert len(docs) == 1


def test_the_reader_is_incremental_and_resets_on_compaction(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(_read(VAULT + "A.md", "2026-11-13T12:01:00Z") + "\n", encoding="utf-8")
    assert [d["name"] for d in context_fill.read_docs(str(p))] == ["A.md"]
    with open(p, "a", encoding="utf-8") as f:
        f.write(_read(VAULT + "B.md", "2026-11-13T12:02:00Z") + "\n")
    assert [d["name"] for d in context_fill.read_docs(str(p))] == ["B.md", "A.md"]
    with open(p, "a", encoding="utf-8") as f:
        f.write(BOUNDARY + "\n" + _read(VAULT + "C.md", "2026-11-13T12:03:00Z") + "\n")
    assert [d["name"] for d in context_fill.read_docs(str(p))] == ["C.md"]
    assert context_fill.read_docs(str(tmp_path / "missing.jsonl")) == []


# --------------------------------------------------------------------------- what a compaction keeps

G = VAULT + "G.md"


def _row(lines, *uuids):
    """The log lines of `_read` and friends, each with a uuid of its own: the call's row, then its result's."""
    return [json.dumps({**json.loads(ln), "uuid": u}) for ln, u in zip(lines.split("\n"), uuids, strict=True)]


def _boundary(*kept):
    return json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-11-13T12:00:00Z",
                       "compactMetadata": {"preservedMessages": {"uuids": list(kept)}}})


def _held(*lines):
    return [(d["name"], d["partial"]) for d in context_fill.docs_from_lines(lines)]


def test_a_document_stays_while_a_row_carrying_it_is_kept():
    once = _row(_read(G, "2026-11-13T11:00:00Z"), "c1", "r1")
    again = _row(_read(G, "2026-11-13T11:30:00Z"), "c2", "r2")
    assert _held(*once, _boundary("c1", "r1")) == [("G.md", False)]
    assert _held(*once, *again, _boundary("c2", "r2")) == [("G.md", False)], "the second read is kept"
    assert _held(*once, *again, _boundary("other")) == []
    assert _held(*once, _boundary("c1")) == [], "the call alone holds no text: the result does"
    assert _held(*once, _boundary("r1"), _boundary("other")) == [], "and the next compaction may drop it"


def test_what_is_left_of_it_is_what_the_kept_rows_hold():
    whole = _row(_read(G, "2026-11-13T11:00:00Z"), "c1", "r1")
    part = _row(_read(G, "2026-11-13T11:30:00Z", limit=20), "c2", "r2")
    assert _held(*whole, *part) == [("G.md", False)]
    assert _held(*whole, *part, _boundary("c2", "r2")) == [("G.md", True)]


def test_a_document_attached_again_after_the_boundary_is_held_whatever_its_stamp_says():
    attached = _attach(G, "2026-11-13T09:00:00Z")           # stamped before the boundary, written after it
    assert _held(_boundary(), attached) == [("G.md", False)]
    name_only = json.loads(attached)
    name_only["attachment"]["type"] = "compact_file_reference"
    assert _held(_boundary(), json.dumps(name_only)) == []


def test_the_changed_part_of_a_document_the_harness_showed_is_held_as_a_part():
    shown = {**json.loads(_attach(G, "2026-11-13T09:00:00Z")), "uuid": "a1"}
    shown["attachment"]["type"] = "edited_text_file"
    assert _held(json.dumps(shown), _boundary("a1")) == [("G.md", True)]
    assert _held(json.dumps(shown), _boundary("other")) == []


def test_an_edit_or_a_write_is_held_by_the_call_that_carries_its_text():
    for tool, partial in (("Edit", True), ("Write", False)):
        ts = "2026-11-13T11:00:00Z"
        did = _row(_call(tool, {"file_path": G}, ts) + "\n" + _ok(ts), "c1", "r1")
        assert _held(*did) == [("G.md", partial)]
        assert _held(*did, _boundary("c1")) == [("G.md", partial)] and _held(*did, _boundary("r1")) == []
        failed = _row(_call(tool, {"file_path": G}, ts) + "\n" + _err(ts, "not found"), "c1", "r1")
        assert _held(*failed) == []


@pytest.mark.parametrize("whole", [_call("Write", {"file_path": G}, "2026-11-13T11:30:00Z") + "\n" + _ok("2026-11-13T11:30:00Z"),
                                   _bash(f'cat "{G}"', "2026-11-13T11:30:00Z")], ids=["written", "cat"])
def test_a_document_held_whole_is_not_partial_for_a_part_read_before_or_after(whole):
    part = _read(G, "2026-11-13T11:00:00Z", result=False) + "\n" + _result(G, 1, 20, 90, "2026-11-13T11:00:00Z")
    assert _held(part) == [("G.md", True)]
    assert _held(part, whole) == [("G.md", False)] and _held(whole, part) == [("G.md", False)]


def test_the_instructions_of_the_folders_above_are_loaded_too(tmp_path):
    work = tmp_path / "repo" / "scripts"
    work.mkdir(parents=True)
    (tmp_path / "repo" / "AGENTS.md").write_text("# rules", encoding="utf-8")
    log = tmp_path / "s.jsonl"
    log.write_text(_read(VAULT + "A.md", "2026-11-13T12:01:00Z") + "\n", encoding="utf-8")
    per = context_fill.docs_for_lanes([{"lane": "vela", "harness": "claude-code", "log_path": str(log), "cwd": str(work)}])
    assert (tmp_path / "repo" / "AGENTS.md").as_posix() in [d["path"] for d in per["vela"]]


# --------------------------------------------------------------------------- per lane, and the cross view

def _registry(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text("\n".join([_read(VAULT + "Tool Guide.md", "2026-11-13T12:01:00Z"),
                            _read(VAULT + "Style Guide.md", "2026-11-13T12:02:00Z", limit=50)]) + "\n",
                 encoding="utf-8")
    b.write_text(_read(VAULT + "Tool Guide.md", "2026-11-13T12:03:00Z") + "\n", encoding="utf-8")
    return [{"lane": "procyon", "harness": "claude-code", "log_path": str(a), "pane": ""},
            {"lane": "vela", "harness": "claude-code", "log_path": str(b), "pane": ""}]


def test_the_harness_loaded_instructions_are_listed(tmp_path):
    # mizar's gap (a): the AGENTS.md / CLAUDE.md the harness loads from the lane's working folder never show
    # in its log (they ride the system prompt), yet they are always in the window, compaction or not.
    work = tmp_path / "repo"
    work.mkdir()
    (work / "AGENTS.md").write_text("# rules", encoding="utf-8")
    log = tmp_path / "s.jsonl"
    log.write_text(_read(VAULT + "A.md", "2026-11-13T12:01:00Z") + "\n", encoding="utf-8")
    per = context_fill.docs_for_lanes([{"lane": "vela", "harness": "claude-code", "log_path": str(log),
                                        "cwd": str(work)}])
    got = {d["name"]: (d["partial"], d["via"]) for d in per["vela"]}
    assert got == {"A.md": (False, "read"), "AGENTS.md": (False, "harness")}


def test_lane_docs_and_the_doc_to_lanes_view(tmp_path):
    reg = _registry(tmp_path)
    per = context_fill.docs_for_lanes(reg)
    assert [d["name"] for d in per["procyon"]] == ["Style Guide.md", "Tool Guide.md"]
    cross = context_fill.docs_by_document(per)
    assert cross[0]["name"] == "Tool Guide.md"                 # in the most windows first
    assert [x["lane"] for x in cross[0]["lanes"]] == ["vela", "procyon"]
    assert cross[1]["lanes"] == [{"lane": "procyon", "partial": True, "at": "2026-11-13T12:02:00Z"}]


def test_the_cli_answers_from_disk(tmp_path, monkeypatch):
    reg_dir = tmp_path / "panes"
    reg_dir.mkdir()
    for i, r in enumerate(_registry(tmp_path)):
        (reg_dir / f"p{i}.json").write_text(json.dumps(r), encoding="utf-8")
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_REGISTRY", str(reg_dir))
    out = cli.cmd_context(types.SimpleNamespace(what="docs", lane=None, doc=None))
    assert out["docs"][0]["name"] == "Tool Guide.md" and len(out["docs"][0]["lanes"]) == 2
    one = cli.cmd_context(types.SimpleNamespace(what="docs", lane="procyon", doc=None))
    assert [d["name"] for d in one["lanes"]["procyon"]] == ["Style Guide.md", "Tool Guide.md"]
    found = cli.cmd_context(types.SimpleNamespace(what="docs", lane=None, doc="style"))
    assert [d["name"] for d in found["docs"]] == ["Style Guide.md"]
    assert "context" in cli.DESCRIBE["commands"]


def test_the_activity_push_carries_the_docs(monkeypatch):
    from command_bridge import fleet
    monkeypatch.setattr(fleet, "cached_board", lambda wait=False: {
        "server_epoch": 1.0, "lanes": [{"lane": "vela", "activity": {"last_activity_epoch": 1}}]})
    monkeypatch.setattr(fleet, "retain_since", lambda *a, **k: 0.0)
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    monkeypatch.setattr(server, "_lane_context", lambda logs=None: {"vela": {"used": 5}})
    monkeypatch.setattr(server, "_lane_docs", lambda logs=None: {"vela": [{"name": "A.md", "path": "x/A.md",
                                                               "partial": False, "at": "t", "via": "read"}]})
    out = server._fleet_activity("main")
    assert out["lanes"]["vela"]["context"]["docs"][0]["name"] == "A.md"


# --------------------------------------------------------------------------- the card hover

def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@needs_node
def test_the_hover_lists_the_docs_and_marks_partial():
    js = _block(INDEX, "function contextDocsLines(") + "\nconsole.log(JSON.stringify(["
    js += "contextDocsLines([{name: 'A.md', partial: false}, {name: 'B.md', partial: true}], 5),"
    js += "contextDocsLines([{name: '1.md'}, {name: '2.md'}, {name: '3.md'}], 2), contextDocsLines([], 5)]));"
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert out[0] == ["in context:", "A.md", "B.md (partial)"]
    assert out[1] == ["in context:", "1.md", "2.md", "+1 more"]
    assert out[2] == []


def test_the_card_hover_uses_it():
    assert "contextDocsLines(" in INDEX[INDEX.index("function contextDocsLines(") + 30:]
