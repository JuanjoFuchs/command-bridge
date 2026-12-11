"""The page harnesses in scripts/ do not use retired CLI spellings.

Round 3 of the stale-harness work: orbstate.py, e2e.py and saymargin.py still passed
`watch --timeout`, retired in favour of the COMMAND_BRIDGE_WATCH_MAX_S ceiling. A watch given it returns at
once with reason `retired_flag`, before it opens /watching, so three orbstate checks failed for that reason
alone, and one read as a regression of the mute rule that never happened. The harnesses run only in a
browser slot, so nothing caught it until one ran. This reads their source instead.
"""
import pathlib
import re

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"


def _watch_calls_with_timeout(src: str) -> list[str]:
    """Each quoted `"watch"` argument followed, within the next 250 characters of code, by a quoted
    `"--timeout"`: an argument list often wraps onto the next line (orbstate.py's did). Comments are
    stripped first, so a comment explaining the retirement is not a hit."""
    code = "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())
    hits = []
    for m in re.finditer(r"""["']watch["']""", code):
        window = code[m.start():m.start() + 250]
        nxt = re.search(r"""["']watch["']""", window[1:])
        window = window[:nxt.start() + 1] if nxt else window
        if re.search(r"""["']--timeout["']""", window):
            hits.append(" ".join(window.split())[:120])
    return hits


def test_no_harness_passes_the_retired_watch_timeout():
    found = {p.name: hits for p in sorted(SCRIPTS.glob("*.py"))
             if (hits := _watch_calls_with_timeout(p.read_text(encoding="utf-8")))}
    assert not found, f"`watch --timeout` is retired; use COMMAND_BRIDGE_WATCH_MAX_S: {found}"


def test_the_check_sees_the_spelling_it_guards():
    assert _watch_calls_with_timeout('cli("watch", "--since", "-1", "--timeout", "5")')
    assert _watch_calls_with_timeout('run([py, "watch", "--session", S,\n     "--since", str(n), "--timeout", "2"])')
    assert not _watch_calls_with_timeout('cli("watch", "--since", "-1", wait_s=5)')
    assert not _watch_calls_with_timeout('# a comment about watch "--timeout"')
