"""scripts/cohere_judge.py: the split of each differing turn (everyday, name, no meaning change), the evidence a verdict
rests on, and the scoring. No model, no audio decoded: plain data."""
import importlib.util
import json
import pathlib

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "cohere_judge.py"
spec = importlib.util.spec_from_file_location("cohere_judge", SCRIPT)
assert spec and spec.loader
cj = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cj)

NAMES = {"forgetmenot", "parakeet", "magnus", "procyon"}


def op(p, c):
    return {"op": "replace", "parakeet": p, "cohere": c}


@pytest.mark.parametrize("diff,want", [
    ([op("hm", "hmm")], "no_meaning_change"),
    ([{"op": "insert", "parakeet": "", "cohere": "um"}], "no_meaning_change"),
    ([op("recognised", "recognized")], "no_meaning_change"),
    ([op("colour", "color")], "no_meaning_change"),
    ([op("for get me nut", "forgetmenot")], "name"),
    ([op("parakeet", "barrow key")], "name"),
    ([op("gravel", "travel")], "everyday"),
    ([op("the tide is", "tidy")], "everyday"),
    ([op("hm", "hmm"), op("gravel", "travel")], "everyday"),
    ([op("gravel", "travel"), op("Magnus", "mug nose")], "name"),
])
def test_each_differing_turn_goes_in_one_class(diff, want):
    assert cj.classify(diff, NAMES) == want


@pytest.mark.parametrize("p,c", [
    ("changelog", "change log"), ("teamwork", "team work"), ("read me", "readme"), ("ci cd", "cicd"),
    ("wanna", "want to"), ("i'd", "i would"), ("how's", "how is"), ("alright", "all right"),
    ("ten", "10"), ("twenty five", "25"), ("mm twenty four", "24"), ("fourteen", "14"),
    ("mm teamwork", "um team work"),
])
def test_a_difference_of_spelling_or_form_only_changes_no_meaning(p, c):
    """Fillers off, the same words however they are joined, contracted or written as a number: neither side is
    wrong, so the turn is never scored."""
    assert cj.classify([op(p, c)], NAMES) == "no_meaning_change"


@pytest.mark.parametrize("p,c", [("gravel", "travel"), ("oar", "jar"), ("ten", "11"), ("i'd", "i should"),
                                 ("w", "would"), ("mean", "mean mean")])
def test_a_different_word_or_a_stutter_is_not_a_spelling(p, c):
    assert cj.classify([op(p, c)], NAMES) != "no_meaning_change"


@pytest.mark.parametrize("p,c", [("our", "or"), ("four", "for"), ("a part", "apart"), ("a way", "away"),
                                 ("may be", "maybe"), ("in to", "into"), ("every day", "everyday"),
                                 ("any way", "anyway"), ("some time", "sometime"), ("all", "al"),
                                 ("a m", "am"), ("i t", "it"), ("u s", "us"), ("a i", "ai")])
def test_different_words_that_differ_by_an_ending_or_a_space_are_not_one_form(p, c):
    """An ending pair is a spelling only on a stem of three letters or more ('our'/'or' and 'four'/'for' are two
    words), and two words joined are one only when the joined word is a known compound ('a part' and 'apart' mean
    different things). Neither may be filed as no meaning change."""
    assert cj.classify([op(p, c)], NAMES) != "no_meaning_change"


@pytest.mark.parametrize("p,c", [("colour", "color"), ("recognised", "recognized"), ("centre", "center"),
                                 ("travelled", "traveled"), ("the change log", "the changelog"),
                                 ("t v", "tv"), ("text-to-speech", "text to speech"), ("a p i", "api")])
def test_a_spelling_on_a_real_stem_and_a_known_compound_still_change_nothing(p, c):
    assert cj.classify([op(p, c)], NAMES) == "no_meaning_change"


def test_a_name_heard_as_two_everyday_words_is_still_a_name():
    """'forget me not' holds no name word, but joined it is one."""
    assert cj.classify([op("for get me nut", "forget me not")], NAMES) == "name"


def turn(i, text, wall, lane="magnus"):
    return {"id": i, "text": text, "wall": wall, "lane": lane}


def test_his_repeat_is_a_restatement_soon_after():
    t = turn(1, "The anchor is caught under the rock.", "2026-01-05T10:00:00-05:00")
    again = turn(2, "It is the anchor, caught under a rock.", "2026-01-05T10:00:20-05:00")
    assert cj.his_repeat(t, [again]) == {"turn": 2, "text": again["text"], "gap_s": 20.0}


def test_a_repeat_of_a_misheard_turn_is_found_by_the_other_reading():
    """A made-up mishearing: the repeat shares almost nothing with it, only with what was meant, which is Cohere's
    reading here."""
    t = turn(1, "Leave the cattle on the stow.", "2026-01-05T10:00:00-05:00")
    again = turn(2, "Kettle stays on the stove.", "2026-01-05T10:00:07-05:00")
    assert cj.his_repeat(t, [again]) is None
    assert cj.his_repeat(t, [again], "Leave the kettle on the stove.")["turn"] == 2


def test_a_late_or_unrelated_turn_is_not_a_repeat():
    t = turn(1, "The anchor is caught under the rock.", "2026-01-05T10:00:00-05:00")
    assert cj.his_repeat(t, [turn(2, "The anchor, under the rock.", "2026-01-05T10:00:45-05:00")]) is None
    assert cj.his_repeat(t, [turn(2, "How deep is the pond?", "2026-01-05T10:00:05-05:00")]) is None


def test_the_worksheet_carries_the_evidence_from_his_lane_only(tmp_path):
    (tmp_path / "7.wav").write_bytes(b"")
    turns = [turn(5, "Before on magnus.", "2026-01-05T09:58:00-05:00"),
             turn(6, "Something to atlas.", "2026-01-05T09:59:00-05:00", lane="atlas"),
             turn(7, "Leave the cattle on the stow.", "2026-01-05T10:00:00-05:00"),
             turn(8, "Kettle stays on the stove.", "2026-01-05T10:00:07-05:00"),
             turn(9, "Now fill the jug.", "2026-01-05T10:01:00-05:00")]
    shadow = [{"turn": 7, "wall": turns[2]["wall"], "parakeet": turns[2]["text"],
               "cohere": "Leave the kettle on the stove.",
               "diff": [op("cattle", "kettle"), op("stow", "stove")]},
              {"turn": 9, "parakeet": "x", "cohere": "x", "diff": []}]
    said = [{"lane": "atlas", "text": "not this lane", "wall": "2026-01-05T10:00:02-05:00"},
            {"lane": "magnus", "text": "The kettle is on.", "wall": "2026-01-05T10:00:05-05:00"}]
    sheet = cj.worksheet(shadow, turns, said, NAMES, tmp_path)
    assert len(sheet) == 1, "a shadow row with no difference is not a turn to judge"
    r = sheet[0]
    assert (r["class"], r["before"], r["after"], r["answer"]) == (
        "everyday", "Before on magnus.", "Kettle stays on the stove.", "The kettle is on.")
    assert r["repeat"]["turn"] == 8 and r["clip"] == str(tmp_path / "7.wav")


def test_a_clip_no_longer_on_disk_is_none(tmp_path):
    shadow = [{"turn": 3, "parakeet": "gravel", "cohere": "travel", "diff": [op("gravel", "travel")]}]
    sheet = cj.worksheet(shadow, [turn(3, "gravel", "2026-01-05T10:00:00-05:00")], [], NAMES, tmp_path)
    assert sheet[0]["clip"] is None


SHEET = [{"turn": 1, "class": "everyday"}, {"turn": 2, "class": "everyday"}, {"turn": 3, "class": "name"},
         {"turn": 4, "class": "no_meaning_change"}, {"turn": 5, "class": "name", "repeat": {"turn": 6}}]


def test_scoring_counts_each_class_and_leaves_the_meaning_free_unscored():
    v = {"1": {"verdict": "cohere"}, "2": {"verdict": "cannot_tell"}, "3": {"verdict": "parakeet"},
         "4": {"verdict": "cohere"}}
    got = cj.score(SHEET, v)
    assert got["table"]["everyday"]["cohere"] == 1 and got["table"]["everyday"]["cannot_tell"] == 1
    assert got["table"]["name"]["parakeet"] == 1 and got["table"]["name"]["unjudged"] == 1
    assert got["table"]["no_meaning_change"]["cohere"] == 0, "a meaning-free difference is never scored"
    assert got["table"]["no_meaning_change"]["not_scored"] == 1
    assert (got["cohere_better"], got["parakeet_better"], got["repeated"]) == (1, 1, 1)


def test_turns_cut_at_the_clip_edge_are_counted_apart():
    """The shadow cuts each turn from the session recording by aligned offsets, so a clip can take in the start of his
    next turn or miss the first word of this one: that difference is the cut, not either recognizer, and is counted
    so it is never read as a loss for one side."""
    v = {"1": {"verdict": "cannot_tell", "edge": True}, "2": {"verdict": "cannot_tell"}}
    got = cj.score(SHEET, v)
    assert got["cut_at_edge"] == 1
    assert (got["table"]["everyday"]["cut_at_edge"], got["table"]["everyday"]["cannot_tell"]) == (1, 1), \
        "an edge cut is its own cell, taken out of cannot tell"


def test_every_turn_is_in_exactly_one_cell_and_the_totals_read_the_turn_count():
    v = {"1": {"verdict": "cohere"}, "2": {"verdict": "cannot_tell", "edge": True}, "3": {"verdict": "parakeet"},
         "5": {"verdict": "both_wrong"}}
    got = cj.score(SHEET, v)
    assert sum(sum(row.values()) for row in got["table"].values()) == len(SHEET)
    assert got["table"]["no_meaning_change"]["not_scored"] == 1
    page = cj.render(got, SHEET and [{**r, "parakeet": "p", "cohere": "c"} for r in SHEET], v, [])
    assert f"<td class=t>{len(SHEET)}</td>" in page, "the grand total reads the turn count"
    assert page.count("<tr>") == 1 + 3 + 1, "header, one row per class, a totals row"


def test_an_unknown_verdict_is_refused_not_counted():
    with pytest.raises(ValueError):
        cj.score(SHEET, {"1": {"verdict": "probably cohere"}})


def test_the_frame_puts_the_numbers_before_the_numbered_examples():
    v = {"1": {"verdict": "cohere", "why": "he said it again as 'travel'"}}
    sheet = [{"turn": 1, "class": "everyday", "parakeet": "gravel <b>", "cohere": "travel"}]
    page = cj.render(cj.score(sheet, v), sheet, v, [1])
    assert page.index("<table>") < page.index("<ol>") and "<b>1.</b>" in page
    assert "gravel &lt;b&gt;" in page, "his words are escaped"


def test_the_summary_card_is_large_text_one_column_and_four_examples_numbered_as_the_ten():
    """On his phone a 16 px page lands near 4 px and is refused: the summary is a card of 38 px text or more, one column,
    full width up to a max, its own background and text colour, and at most four examples, each keeping its number
    in the ten (the clips are numbered that way)."""
    sheet = [{"turn": t, "class": "everyday", "parakeet": "p", "cohere": "c"} for t in range(1, 11)]
    v = {str(t): {"verdict": "cohere"} for t in range(1, 11)}
    examples = list(range(1, 11))
    page = cj.render(cj.score(sheet, v), sheet, v, examples, show=[2, 6, 9, 10])
    px = [int(x) for x in __import__("re").findall(r"font-size:(\d+)px", page)]
    assert px and min(px) >= 38
    assert "width:100%" in page and "max-width" in page and "background:" in page and "color:" in page
    assert page.count("<li>") == 4 and "<b>6.</b>" in page and "<b>1.</b>" not in page
    full = cj.render(cj.score(sheet, v), sheet, v, examples)
    assert full.count("<li>") == 10


def test_the_phone_cards_are_short_the_table_alone_then_two_examples_a_card():
    """On his phone a frame is shrunk to fit the canvas's HEIGHT, and the app's canvas is short: a tall card
    landed at 3 px. Until it fits the width and scrolls, a phone card stays near 1024 x 1060, so the table has its own
    card and the examples go two to a card, each 1024 wide at most."""
    sheet = [{"turn": t, "class": "everyday", "parakeet": "p", "cohere": "c"} for t in range(1, 11)]
    v = {str(t): {"verdict": "cohere"} for t in range(1, 11)}
    cards = cj.phone_cards(cj.score(sheet, v), sheet, v, list(range(1, 11)), [2, 6, 9, 10])
    assert len(cards) == 3
    assert "<table>" in cards[0] and "<li>" not in cards[0]
    assert all("<table>" not in c and c.count("<li>") == 2 for c in cards[1:])
    assert all("max-width:1024px" in c for c in cards)
    assert "<b>2.</b>" in cards[1] and "<b>10.</b>" in cards[2], "each example keeps its number among the ten"


def test_main_writes_the_worksheet_and_scores_it(tmp_path, capsys):
    s = tmp_path / "sessions"
    s.mkdir()
    (s / "main.lanes.json").write_text(json.dumps({"magnus": {}}), encoding="utf-8")
    (s / "main.jsonl").write_text(json.dumps(turn(3, "gravel", "2026-01-05T10:00:00-05:00")) + "\n", encoding="utf-8")
    (s / "cohere-shadow.jsonl").write_text(json.dumps(
        {"turn": 3, "parakeet": "gravel", "cohere": "travel", "diff": [op("gravel", "travel")]}) + "\n", encoding="utf-8")
    assert cj.main(["worksheet", "--sessions", str(s)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["turns"], out["everyday"]) == (1, 1)
    verdicts = tmp_path / "v.json"
    verdicts.write_text(json.dumps({"3": {"verdict": "cohere"}, "examples": [3]}), encoding="utf-8")
    assert cj.main(["score", out["out"], str(verdicts), "--frame", str(tmp_path / "f.html")]) == 0
    assert json.loads(capsys.readouterr().out)["cohere_better"] == 1
    assert (tmp_path / "f.html").exists()
