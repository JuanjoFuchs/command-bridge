"""Spec 039 — say acronyms, money, dates, times and temperatures the way a person would.

Measured 2026-10-09 on the engine he listens to (kokoro, bm_daniel), with Parakeet as the judge and
the tokenizer's own phonemes as the second witness:

    "AWS"      -> phonemes ˈɔːz            (a word, "awz"); "CLI" -> klˈaɪ; "ASR" -> ˈasə; "CI" -> sˈaɪ
    "$225"     -> heard "dollar 225" at 1.2x, and "still two hundred..." at 2.0x (the dollar gone)
    "10/24"    -> heard "ten slash twenty four"
    "72°F"     -> heard "72 degrees F"

STRING LOGIC ONLY (no model, no audio): the audible half is `scripts/speechcheck.py`. Every rule has
a counter-case where it must NOT fire, because an over-firing rule is silent (spec 008 TC2).
"""
import pytest

from command_bridge import speech

N = speech.normalize_for_speech


# ------------------------------------------------------------------------------------ acronyms

@pytest.mark.parametrize("text,want", [
    ("The AWS bill.", "The A-W-S bill."),
    ("Run the CLI now.", "Run the C-L-I now."),
    ("CG and ZT are blocked.", "C-G and Z-T are blocked."),
    ("The ASR model.", "The A-S-R model."),
    ("Check CI first.", "Check C-I first."),
    ("Build the APK.", "Build the A-P-K."),
    ("An API call.", "An A-P-I call."),
    ("Four HTTP calls.", "Four H-T-T-P calls."),        # 4+ letters with no vowel: an acronym
    ("Two PRs merged.", "Two P-R's merged."),          # P-Rs reads the s as the letter "ess"
])
def test_runs_of_capitals_are_spelled_out(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text", [
    "Do NOT push.",          # emphasis, not an acronym
    "It is DONE now.",       # a 4+ letter word in capitals is read as the word
    "OK, go ahead.",         # said as a word
    "I think so.",           # a single capital
    "Read the JSON file.",   # said as a word ("jason")
    "The LAN is up.",        # said as a word
    "NASA launched.",
    "Ask JJ.",               # a name said as letters is fine either way; JJ is two letters...
])
def test_capitalised_words_that_are_words_are_left_alone(text):
    if text == "Ask JJ.":
        assert N(text) == "Ask J-J."     # ...and spelling it is what a person does
        return
    assert N(text) == text


def test_mixed_case_and_identifiers_are_not_acronyms():
    assert N("Use iOS and macOS.") == "Use iOS and macOS."
    assert N("Set COMMAND_BRIDGE_TTS now.") == "Set COMMAND_BRIDGE_TTS now."   # an identifier


# ---------------------------------------------------------------------------------------- money

@pytest.mark.parametrize("text,want", [
    ("It costs $225.", "It costs two hundred twenty five dollars."),
    ("It costs $3.50 today.", "It costs three dollars and fifty cents today."),
    ("Only $1.", "Only one dollar."),
    ("Just $0.99.", "Just ninety nine cents."),
    ("About $1,200 a month.", "About one thousand two hundred dollars a month."),
    ("Spent $3k.", "Spent three thousand dollars."),
    ("Raised $2.5M.", "Raised two point five million dollars."),
])
def test_money_is_read_as_money(text, want):
    assert N(text) == want


# ---------------------------------------------------------------------------------------- dates

@pytest.mark.parametrize("text,want", [
    ("On 10/24 we ship.", "On October twenty fourth we ship."),
    ("Due 3/15.", "Due March fifteenth."),
    ("Since 10/9/2026.", "Since October ninth, twenty twenty six."),
    ("Since 1/2/26.", "Since January second, twenty twenty six."),
])
def test_dates_are_read_as_dates(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text", [
    "Three of them, 3/4 done.",      # a fraction, not March fourth
    "Half is 1/2.",
    "Path src/app.",
])
def test_a_slash_that_is_not_clearly_a_date_is_left_alone(text):
    out = N(text)
    assert "March" not in out and "January" not in out


# ---------------------------------------------------------------------------------------- times

@pytest.mark.parametrize("text,want", [
    ("The kettle goes on at 4:40 PM.", "The kettle goes on at four forty P-M."),
    ("At 9:05 am.", "At nine oh five A-M."),
    ("At 6:00 PM.", "At six P-M."),
    ("Meet at 9 AM.", "Meet at nine A-M."),            # no colon: "AM" alone would read "am"
    ("Before 5pm.", "Before five P-M."),
])
def test_times_are_read_as_times(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text,want", [
    # An hour the agent already spelled out gets the same A-M / P-M as a written one: "seven a.m." was
    # left as letters for the engine to guess.
    ("The oven is on from five a.m.", "The oven is on from five A-M."),                       # a sentence end keeps its stop
    ("The oven is on from five a.m. onwards.", "The oven is on from five A-M onwards."),   # mid-sentence: no stop, no pause
    ("Oats soak until eleven a.m., roughly.", "Oats soak until eleven A-M, roughly."),
    ("At four twenty p.m.", "At four twenty P-M."),
    ("The tide turned at two oh eight am.", "The tide turned at two oh eight A-M."),
    ("At ten fifty-two PM.", "At ten fifty-two P-M."),
    ("The ten-forty a.m. ferry.", "The ten-forty A-M ferry."),
    ("Fog from one to two a.m. again.", "Fog from one to two A-M again."),
    ("At twelve pm today.", "At twelve P-M today."),
    # The written ones lose a mid-sentence stop the same way.
    ("Low tide, 11 a.m. sharp.", "Low tide, eleven A-M sharp."),
    ("At 6:00 p.m. sharp.", "At six P-M sharp."),
    # A capital after it is a name more often than a new sentence: a weekday, a month, a zone, a person.
    ("At 11 a.m. Thursday.", "At eleven A-M Thursday."),
    ("At ten p.m. Sunday.", "At ten P-M Sunday."),
    ("At 10 p.m. ET.", "At ten P-M E-T."),
    ("At 11 a.m. Eastern.", "At eleven A-M Eastern."),
    ("At 8:10 p.m. March third.", "At eight ten P-M March third."),
    ("At 8 p.m. Quentin cooks.", "At eight P-M Quentin cooks."),
    # A word that only opens a sentence there keeps the stop.
    ("Low tide is 11 a.m. The boats sit on mud.", "Low tide is eleven A-M. The boats sit on mud."),
    ("The stove goes off by 8:10 p.m. Then it cools.", "The stove goes off by eight ten P-M. Then it cools."),
    ("The dough rests until five a.m. It doubles.", "The dough rests until five A-M. It doubles."),
    ("From 11 a.m. Itzel steers the boat.", "From eleven A-M Itzel steers the boat."),   # a name that begins like one
    # A bare "am" after an hour is the time, whatever follows it, unless it is "am I".
    ("Frost came by five am again.", "Frost came by five A-M again."),
    ("Since four am the pond is frozen.", "Since four A-M the pond is frozen."),
    ("At one am Igor calls.", "At one A-M Igor calls."),
])
def test_a_spelled_out_hour_takes_a_m_and_p_m_too(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text", [
    "Which one am I?",          # "am" the verb after a number word
    "I am here.",
    "Two of them am I.",
])
def test_am_the_verb_is_not_a_time(text):
    assert N(text) == text


@pytest.mark.parametrize("text,want", [
    # A 24-hour time is said the way he says it, on the 12-hour clock: "four P-M", never
    # "sixteen hundred", which is how the engine reads a military time.
    ("At 16:00 ET.", "At four P-M E-T."),
    ("At 13:15.", "At one fifteen P-M."),               # the first hour past 12
    ("At 21:40.", "At nine forty P-M."),
    ("At 23:05.", "At eleven oh five P-M."),
    ("At 00:15.", "At twelve fifteen A-M."),
    ("At 08:20.", "At eight twenty A-M."),              # a leading zero marks the 24-hour clock
    ("Lunch at 12:30.", "Lunch at twelve thirty."),     # no clock is marked: left as it is written
    ("At 6:00.", "At six o'clock."),                    # never "six hundred"
])
def test_a_24_hour_time_is_said_on_the_12_hour_clock(text, want):
    assert N(text) == want


# ------------------------------------------------------------- dates written with hyphens or names

@pytest.mark.parametrize("text,want", [
    ("Planted 2026-04-19.", "Planted April nineteenth, twenty twenty six."),
    ("From 2026-01-02 on.", "From January second, twenty twenty six on."),
    ("Since 06-07 the tap drips.", "Since June seventh the tap drips."),
    ("On 1-31 the pond froze.", "On January thirty first the pond froze."),     # a cue word before it
    ("Ripe 08-02.", "Ripe August second."),                       # a zero-padded month
    # An unpadded pair followed by a word that names a dated thing: note, URL, point,
    # update or row.
    ("The seeds go in the 2-19 row.", "The seeds go in the February nineteenth row."),
    ("Someone wet the 4-17 note.", "Someone wet the April seventeenth note."),
    ("No 7-18 update came.", "No July eighteenth update came."),
    ("Planted 2026-11.", "Planted November twenty twenty six."),     # a year and a month
    ("In 2026-01 we began.", "In January twenty twenty six we began."),
    ("Ripe Sep 4.", "Ripe September fourth."),
    ("Ripe Sept 4, 2026.", "Ripe September fourth, twenty twenty six."),
    ("Ripe September 4.", "Ripe September fourth."),
])
def test_dates_written_with_hyphens_or_month_names_are_read_as_dates(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text", [
    "Wait 10-20 seconds.",      # a range, not October twentieth
    "It grew by 10-20 GB.",     # "by" introduces an amount as often as a date
    "Shelves 2-5 and 9-11.",     # ranges, not dates
    "Even the 9-11 GB jar leaks.",   # "the", but a unit follows: an amount
    "Water dripped on 2-5 GB.",       # a cue word, but a unit follows: still an amount
    "Wait the 10-20 seconds.",
    "Add 3-5 rows.",            # a plural noun after it: a count, not a date
    "Write 2-3 notes.",
    "Open 2-3 URLs.",
    "Read the 1-2 updates.",
    "Two forks have 2-5 points.",
    "Bake it in a 2-5 point star.",  # singular, but "a" before it: a count
    "Plant the 2-5 range.",      # "the" alone does not make a date
    "Paint the 9-11 shelves.",
    "It was the 3-2 win.",
    "Run spec-039 now.",        # part of an identifier
    "Call 555-123-4567.",       # three groups: not a date
    "The Dec branch.",          # a month name with no day
    "In May we ship.",
])
def test_a_hyphen_or_month_name_that_is_not_a_date_is_left_as_a_date(text):
    out = N(text)
    assert not any(m in out for m in ("January", "February", "March", "June", "October", "December twentieth",
                                      "May fifth")), out


# ----------------------------------------------------------------------------------------- ranges

@pytest.mark.parametrize("text,want", [
    ("Maps of the pond take 2-5 GB.", "Maps of the pond take 2 to 5 gigabytes."),
    ("Wait 10-20 seconds.", "Wait 10 to 20 seconds."),
    ("Pages 3–7.", "Pages 3 to 7."),                  # an en dash too
    ("Between 1-2pm.", "Between 1 to two P-M."),
])
def test_a_range_is_read_with_to(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text,want", [
    ("Rows R1-R5 pass.", "Rows R1 through R5 pass."),
    ("Q1-Q4 numbers.", "Q1 through Q4 numbers."),
])
def test_a_run_of_named_rows_is_read_with_through(text, want):
    """"R1 to R5" came back from the recognizer as "R12 R5": after a digit, "to" is heard as "two". "Through" is no
    number, so the gap between the two names survives being spoken."""
    assert N(text) == want


@pytest.mark.parametrize("text", [
    "Built for x86-64.",        # an identifier
    "Run spec-039 now.",
    "Call 555-123-4567.",
    "A low of -5 today.",
    "Use gpt4-o1 here.",        # different prefixes: not a range of rows
])
def test_a_hyphen_that_is_not_a_range_is_left_alone(text):
    assert " to " not in N(text)


# ------------------------------------------------------------------------------------------ units

@pytest.mark.parametrize("text,want", [
    ("It took 250 ms.", "It took 250 milliseconds."),
    ("It took 250ms.", "It took 250 milliseconds."),
    ("Simmer 3,000 s more.", "Simmer 3,000 seconds more."),
    ("Just 1 s.", "Just 1 second."),
    ("It uses 6GB.", "It uses 6 gigabytes."),
    ("A 1 GB file.", "A 1 gigabyte file."),
    ("Then 1.5 GB.", "Then one point five gigabytes."),
    ("About 300 MB.", "About 300 megabytes."),
    ("Wait 5 min.", "Wait 5 minutes."),
    ("Every 24 h.", "Every 24 hours."),
])
def test_a_unit_after_a_number_is_said_in_full(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text", [
    "Back in the 90s.",         # a decade: "s" glued to the number is not seconds
    "Thank Ms Quill.",           # no number before it
    "The ms field.",
    "Two hosts.",
])
def test_unit_letters_without_a_number_are_left_alone(text):
    out = N(text)
    assert "second" not in out and "millisecond" not in out and "hour" not in out


# ------------------------------------------------------------- symbols and written abbreviations

@pytest.mark.parametrize("text,want", [
    ("It is ~40 of them.", "It is about 40 of them."),
    ("It took ~3 s.", "It took about 3 seconds."),
    ("Roughly ~$40.", "Roughly about forty dollars."),
    ("A 1/3 share.", "A one third share."),
    ("Done 2/3 of it.", "Done two thirds of it."),
    ("Half is 1/2.", "Half is one half."),
    ("Three of them, 3/4 done.", "Three of them, three quarters done."),
    ("Kokoro vs Piper.", "Kokoro versus Piper."),
    ("Kokoro vs. Piper.", "Kokoro versus Piper."),
    ("Units, e.g. seconds.", "Units, for example seconds."),
    ("E.g. seconds.", "For example seconds."),
])
def test_symbols_and_abbreviations_are_said_as_words(text, want):
    assert N(text) == want


@pytest.mark.parametrize("text", [
    "Open ~/.claude now.",      # a home path, not "about"
    "Open it in VS Code.",      # capitals: the editor's name, not versus
    "It runs 24/7.",            # not a fraction a person says
    "It scaled by 5/4.",        # an improper fraction: not one a person says aloud
    "All 4/4 done.",            # a whole: "four quarters" is not what anyone says
    "Path src/app.",
])
def test_symbols_that_are_not_these_terms_are_left_alone(text):
    out = N(text)
    assert not any(w in out for w in ("about", "versus", "third", "half", "quarter")), out


# ---------------------------------------------------------------------------------- temperatures

@pytest.mark.parametrize("text,want", [
    ("It is 72°F outside.", "It is seventy two degrees Fahrenheit outside."),
    ("About 22°C.", "About twenty two degrees Celsius."),
    ("A low of -5°C.", "A low of minus five degrees Celsius."),
    ("Bake at 350°F (177°C).", "Bake at three hundred fifty degrees Fahrenheit (one hundred seventy seven degrees Celsius)."),
])
def test_temperatures_are_read_with_their_scale(text, want):
    assert N(text) == want


# --------------------------------------------------------------------- spec 008 still holds

@pytest.mark.parametrize("text", [
    "jar-2026-04-19 is full", "2026-04-19-b is full", "2026-04-195 is full",      # an id, not a date
    "Jar 11-07-23 is full",
    "The x64MB build", "v2.5GB is a name",                                         # an id, not an amount
    "Open src/1/2 now", "The v1/3 tag", "Rule 1/3/4 holds", "1/3rd of it",
])
def test_a_term_inside_something_longer_is_left_alone(text):
    """Each of these holds a date, an amount or a fraction as a part of a longer name or number."""
    assert N(text) == text


@pytest.mark.parametrize("text,want", [
    ("Jar 2026-11.4 is full", "Jar 2026-eleven point four is full"),
    ("Jar 11-07.4 leaks", "Jar 11-zero seven point four leaks"),
    ("Salt Sep 4.4 twice", "Salt Sep four point four twice"),
    ("The 3 MB's worth it", "The 3 M-B's worth it"),
])
def test_a_decimal_or_a_possessive_is_not_a_date_or_an_amount(text, want):
    """The decimal and the letters are said by the older rules; what these pin is that no month or unit appears."""
    assert N(text) == want


def test_versions_and_identifiers_still_read_as_before():
    assert N("The version is 0.2.6 and it is ready.") == "The version is zero point two point six and it is ready."
    assert N("Open config.py.") == "Open config dot py."
