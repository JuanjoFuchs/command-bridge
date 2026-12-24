"""The second pass kept as an edit: the words he saw (the last preview) are the turn's text, as he saw them,
punctuation included; where the final decode heard other words its reading follows in "[or: ...]" right after them;
the final's own words appear only in a bracket, past where the preview stopped, or where the preview cut a word. His ruling, after seeing three of his
own turns in this shape: "Nice, I like it, perfect."

Pure: brackets.bracket(preview, final) -> (text, count). The server side (the readings kept on the turn, a stamp
per bracketed turn, wake and mute still reading the final) is tested at the end.
"""
import ast
import inspect

from command_bridge import brackets, server, store


def b(preview, final):
    return brackets.bracket(preview, final)


# ---- three made-up turns, in the shape he approved -----------------------------------------------------------------

def test_three_turns_read_as_he_saw_them():
    assert b("Oars go under the bench.", "The doors go under the bench.") == ("Oars [or: The doors] go under the bench.", 1)
    assert b("Salt the water, then add rice slowly.", "Salt the water then add ice slowly.") == \
        ("Salt the water, then add rice [or: ice] slowly.", 1)
    assert b("The soup is thin. More flour would help, or leave the lid off tonight.",
             "The soup is thin. More flour would help, or leave the lead off tonight.") == \
        ("The soup is thin. More flour would help, or leave the lid [or: lead] off tonight.", 1)


def test_an_identical_turn_is_plain():
    assert b("How deep is the pond?", "How deep is the pond?") == \
        ("How deep is the pond?", 0)


def test_words_the_final_adds_past_the_last_preview_are_plain():
    assert b("The boat leaks near the back.",
             "The boat leaks near the back. Bring a bucket and two towels.") == \
        ("The boat leaks near the back. Bring a bucket and two towels.", 0)


# ---- what is never bracketed --------------------------------------------------------------------------------------

def test_punctuation_and_case_are_not_brackets_and_the_words_he_saw_stay():
    """The base is what he saw, its punctuation included ("then add rice [or: ice]")."""
    assert b("ok so ship it", "OK, so ship it.") == ("ok so ship it", 0)


def test_fillers_are_not_brackets():
    assert b("Huh.", "Mm.") == ("Huh.", 0)
    assert b("Uh before reading the board", "Before reading the board.") == ("Uh before reading the board", 0)


def test_a_doubled_word_keeps_the_single():
    assert b("Um help me confirm that", "Um help help me confirm that.") == ("Um help me confirm that", 0)
    assert b("we we ship it", "we ship it") == ("we ship it", 0)


def test_number_forms_are_not_brackets():
    assert b("on number five and two", "On number 5 and 2.") == ("on number five and two", 0)


def test_a_number_beside_a_change_stays_out_of_its_bracket():
    """A word and its digits line up as one word, so the bracket holds only the word that changed."""
    assert b("peel five potatoes", "Feel 5 potatoes.") == ("peel [or: feel] five potatoes", 1)


def test_a_preview_cut_mid_word_takes_the_finals_word_plain():
    assert b("I want to buil", "I want to build it.") == ("I want to build it.", 0)


# ---- the edits that are brackets ----------------------------------------------------------------------------------

def test_a_word_the_final_dropped_is_bracketed_with_its_neighbour():
    assert b("Tie the rope up round the post.", "Tie the rope round the post.") == \
        ("Tie the rope up [or: rope] round the post.", 1)


def test_a_word_the_final_added_mid_turn_is_bracketed_with_its_neighbour():
    assert b("we ship it today", "We will ship it today.") == ("we [or: we will] ship it today", 1)


# ---- the case inside a bracket is the case the preview has there ---------------------------------------------------

def test_a_word_both_heard_reads_inside_the_bracket_as_he_saw_it():
    """The lead's ruling: "we [or: we will] ship", no capital mid-sentence."""
    assert b("and they ship it", "And. They will ship it.") == ("and they [or: they will] ship it", 1)


def test_a_capital_the_final_gave_only_for_starting_a_sentence_is_dropped_mid_sentence():
    assert b("we ship it", "Wii ship it.") == ("we [or: wii] ship it", 1)
    assert b("so we ship it", "So. Wii ship it.") == ("so we [or: wii] ship it", 1)


def test_a_capital_the_preview_had_at_a_sentence_start_is_kept():
    assert b("Oars go under the bench.", "the doors go under the bench.") == ("Oars [or: The doors] go under the bench.", 1)


def test_a_capital_that_is_not_about_a_sentence_start_stays():
    assert b("and you go", "And I go.") == ("and you [or: I] go", 1)
    assert b("so you go", "So. I go.") == ("so you [or: I] go", 1)
    assert b("so you will go", "So. I'll go.") == ("so you will [or: I'll] go", 1)
    assert b("we use git hub today", "We use GitHub today.") == ("we use git hub [or: GitHub] today", 1)
    assert b("we ship it", "NASA ship it.") == ("we [or: NASA] ship it", 1)
    assert b("we met paris today", "We met Harris today.") == ("we met paris [or: Harris] today", 1)
    assert b("we met Paris today", "We met harris today.") == ("we met Paris [or: harris] today", 1)


def test_a_dropped_word_borrows_the_next_word_as_he_saw_it():
    assert b("Ship it", "so ship it") == ("Ship [or: So Ship] it", 1)


# ---- a number said in several words ---------------------------------------------------------------------------------

def test_a_number_said_in_several_words_is_not_a_bracket_when_it_is_the_same_number():
    assert b("on number twenty five today", "On number 25 today.") == ("on number twenty five today", 0)
    assert b("about one hundred files", "About 100 files.") == ("about one hundred files", 0)
    assert b("about a hundred files", "About 100 files.") == ("about a hundred files", 0)
    assert b("set it to twenty-five", "Set it to 25.") == ("set it to twenty-five", 0)
    assert b("in two thousand twenty six", "In 2026.") == ("in two thousand twenty six", 0)
    assert b("five hundred and twelve rows", "512 rows.") == ("five hundred and twelve rows", 0)
    assert b("about 1,000 files", "About one thousand files.") == ("about 1,000 files", 0)
    assert b("about twenty five hundred rows", "About 2500 rows.") == ("about twenty five hundred rows", 0)


def test_a_number_in_several_words_beside_a_changed_word_stays_out_of_its_bracket():
    """Each number said in several words is one word on both sides before the two readings are lined up, so it
    lines up with its digits and the bracket holds only the word that changed."""
    assert b("we need twenty five more", "we need 25 bore") == ("we need twenty five more [or: bore]", 1)
    assert b("I have twenty five dogs today", "I have 25 cats today") == \
        ("I have twenty five dogs [or: cats] today", 1)
    assert b("ring sixty small bells", "Wring 60 small bells.") == ("ring [or: wring] sixty small bells", 1)


def test_a_number_that_cannot_be_shown_the_same_is_a_bracket():
    assert b("at three thirty sharp", "At 330 sharp.") == ("at three thirty [or: 330] sharp", 1)
    assert b("on number twenty five today", "On number 26 today.") == \
        ("on number twenty five [or: 26] today", 1)
    assert b("in twenty twenty six we ship", "In 2026 we ship.") == ("in twenty twenty six [or: 2026] we ship", 1)


def test_words_that_are_not_one_number_by_its_grammar_are_a_bracket_even_when_they_add_up():
    """Adding the words up would make these equal; read as English they are not one number."""
    assert b("at three thirty sharp", "At 33 sharp.") == ("at three thirty [or: 33] sharp", 1)
    assert b("pick three five now", "Pick 8 now.") == ("pick three five [or: 8] now", 1)
    assert b("about one hundred hundred rows", "About 10000 rows.") == \
        ("about one hundred hundred [or: 10000] rows", 1)
    assert b("two thousand three thousand rows", "5000 rows.") == ("two thousand three thousand [or: 5000] rows", 1)
    # "five hundred" is 500 and lines up; the "and" after it is a word the final dropped, bracketed with its
    # neighbour as he saw it
    assert b("five hundred and rows", "500 rows.") == ("five hundred and [or: five hundred] rows", 1)


def test_each_change_is_its_own_bracket_and_counted():
    text, n = b("Oars go under the bench and the lid is loose", "The doors go under the bench and the lead is loose.")
    assert text == "Oars [or: The doors] go under the bench and the lid [or: lead] is loose" and n == 2


def test_no_preview_leaves_the_final_as_it_is():
    for preview in (None, "", "   "):
        assert b(preview, "Ship it.") == ("Ship it.", 0)


# ---- the server -----------------------------------------------------------------------------------------------------

def test_the_turn_keeps_both_readings_when_they_differ(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "log_path", lambda session, base=None: str(tmp_path / f"{session}.jsonl"))
    monkeypatch.setattr(store, "next_id", lambda session, base=None: 1)
    t = store.append_turn("main", "Oars [or: The doors] go under the bench.", 0, 1, True,
                          readings={"preview": "Oars go under the bench.", "final": "The doors go under the bench."})
    assert t["readings"] == {"preview": "Oars go under the bench.", "final": "The doors go under the bench."}
    assert "readings" not in store.append_turn("main", "Ship it.", 0, 1, True), "only when given"


def test_the_preview_is_taken_at_the_close_and_only_for_that_utterance():
    from types import SimpleNamespace
    state = SimpleNamespace(partial_text="Oars go under the bench.", partial_utt=7)
    assert server._closing_preview(state, 7) == "Oars go under the bench."
    assert server._closing_preview(state, 8) is None, "another utterance's preview is not this turn's words"
    assert server._closing_preview(SimpleNamespace(partial_text="", partial_utt=7), 7) is None


def test_describe_tells_an_agent_how_to_read_a_bracket_and_where_the_readings_are():
    import json

    from command_bridge import cli
    text = json.dumps(cli.DESCRIBE)
    assert "[or: ...]" in text and "THE WORDS HE SAW" in text and '"readings"' in text


def test_wake_mute_and_routing_read_the_final_and_the_bracket_comes_after_them():
    """The mute command, the wake gate and routing take the final text as today; the bracketed text is made after
    them and is only what the turn records."""
    src = inspect.getsource(server._emit_turn)
    tree = ast.parse(src.lstrip() if src.startswith(" ") else src)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]

    def line(name):
        hits = [n.lineno for n in calls if getattr(n.func, "attr", getattr(n.func, "id", "")) == name]
        assert hits, name
        return min(hits)
    assert line("mute_target") < line("bracket") and line("evaluate") < line("bracket")
    assert line("bracket") < line("_log_or_hold")
    (record,) = [n for n in ast.walk(tree) if isinstance(n, ast.Dict)
                 and "readings" in [getattr(k, "value", None) for k in n.keys] and "lane" in [getattr(k, "value", None) for k in n.keys]]
    kw = {getattr(k, "value", None): v for k, v in zip(record.keys, record.values, strict=True)}
    assert line("bracket") < record.lineno < line("_log_or_hold")
    assert getattr(kw["text"], "id", None) == "turn_text" and getattr(kw["readings"], "id", None) == "readings", \
        "the turn records the bracketed text and both readings"
