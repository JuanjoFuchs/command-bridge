"""The mic level is written on the live lane orb only, never on the page root.

A page profile (scripts/pageprofile.py, made-up canvas, level noise, 60 s) of the page that set `--level` on the root
every frame: 0.254 s a second of style recalculation and 0.319 s of main-thread work; with the level on its one reader:
0.009 and 0.059. An inherited custom property changed at the root restyles every element on the page.
"""
import pathlib
import re

HTML = (pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "index.html").read_text(
    encoding="utf-8")


def test_nothing_writes_the_level_on_the_root():
    assert not re.search(r"documentElement\.style\.setProperty\(\s*[\"']--level", HTML)
    assert not re.search(r"body\.style\.setProperty\(\s*[\"']--level", HTML)


def test_every_reader_of_the_level_is_under_the_live_orb():
    """The level is written on `.laneorb.live` alone, so a rule reading it anywhere else would silently stop moving."""
    css = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", HTML, re.S))
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    readers = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        if "var(--level)" in m.group(2):
            readers.append(" ".join(m.group(1).split()))
    assert readers, "no rule reads --level: the test no longer looks at the right thing"
    outside = [sel for sel in readers if not all(s.strip().startswith(".laneorb.live") for s in sel.split(","))]
    assert outside == [], outside
