"""The JS blanker the page tests share (tests/js_blank.py): comments, string bodies and regex literals become spaces.

mizar's triage of the main reds (vela 2026-11-18 10:26, items 1+2): test_audio_route's and test_device_pills's
extractor tripwire went red because the page gained a regex literal with a quote in it, which the blanker read as the
start of a string and blanked code behind it. A regex is a literal like a string: its body goes too.
"""
from tests.js_blank import blanked


def _balanced(js: str) -> bool:
    b = blanked(js)
    return b.count("{") == b.count("}") and b.count("(") == b.count(")")


def test_a_regex_literal_with_a_quote_does_not_eat_the_code_after_it():
    js = 'const r = /["{]/g;\nfunction f() { return "x"; }\n'
    assert _balanced(js), blanked(js)
    assert "function f()" in blanked(js)


def test_a_regex_after_each_kind_of_token_is_a_regex():
    for lead in ("x = ", "f(", "f(a, ", "return ", "a && ", "!", "[", "{ k: ", "? ", ": "):
        js = lead + "/'}/.test(s)" + ("" if not lead.endswith(("(", ", ")) else ")") + ";\nfunction g() {}\n"
        b = blanked(js)
        assert "'" not in b and "function g() {}" in b, (lead, b)


def test_a_division_is_not_a_regex():
    js = "const half = total / 2; const q = (a) / b; const r = x[1] / y;\nfunction h() { return '{'; }\n"
    b = blanked(js)
    assert "total / 2" in b and "(a) / b" in b and "x[1] / y" in b, b
    assert _balanced(js), b


def test_a_slash_inside_a_character_class_does_not_end_the_regex():
    js = "const r = /[/'\"]+/;\nfunction k() { return 1; }\n"
    b = blanked(js)
    assert _balanced(js) and "function k()" in b, b


def test_comments_strings_and_templates_still_blank():
    js = "// a { comment\n/* another } */ const s = `ws://${host}/x {`; const t = 'it\\'s {';\n"
    b = blanked(js)
    assert "{" not in b.replace("${", "") or b.count("{") == b.count("}"), b
    assert "comment" not in b and "another" not in b and "ws:" not in b and "it" not in b.split("const t")[1], b
