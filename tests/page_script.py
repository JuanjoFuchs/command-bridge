"""The page's own script, found by its mark (`<script data-page-script>`), never by position.

The UI page (web/index.html) and the shell (web/shell.html) each mark the script that is the page itself. Tests that read
it used to take the first `<script>` in the file, so a script loaded before it (the page's CPU counter, put in the head
so it wraps requestAnimationFrame before d3 binds it) made 33 of them read the counter instead and go red together.
"""
import re

MARK = re.compile(r"<script\s+data-page-script\s*>", re.IGNORECASE)


def page_script(raw: str) -> str:
    """The body of the one script marked `data-page-script` in `raw`. Raises when there is none, or more than one: a
    reader that silently took some other script is what this replaces."""
    found = list(MARK.finditer(raw))
    if len(found) != 1:
        raise AssertionError(f"expected exactly one <script data-page-script>, found {len(found)}")
    start = found[0].end()
    return raw[start:raw.index("</script>", start)]
