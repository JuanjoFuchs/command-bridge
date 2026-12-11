"""`say` never speaks an ID number: it refuses before anything is synthesized and points at a frame.

JJ, on an EIN read out digit by digit: "Put it on the frame, don't don't speak it out loud." A rule alone was already
there and was broken, so the say path checks the text itself. ID-shaped digit runs (9 or more digits, one separator
between groups), spelled-out runs of 7 or more digit words, and, as their own switchable rule, phone-shaped runs.
Dates, clock times, counts with commas, money, versions and hashes still speak.
"""
import types

import pytest

from command_bridge import cli, config, spoken_ids

REFUSED = [
    ("the EIN is 84-1234567", "id_number"),
    ("her EIN, 841234567, is on file", "id_number"),
    ("8 4 1 2 3 4 5 6 7", "id_number"),
    ("SSN 123-45-6789", "id_number"),
    ("social 123 45 6789", "id_number"),
    ("card 4111 1111 1111 1111 ends there", "id_number"),
    ("account 0012345678901", "id_number"),
    ("routing 021000021", "id_number"),
    ("eight four one two three four five six seven", "spelled_digits"),
    ("use the EIN: twenty-one, two three four five six seven eight", "spelled_digits"),
    ("the link is example dot com slash listing slash one two three four five six seven", "spelled_digits"),
    ("it is eight four dash one two three four five six seven", "spelled_digits"),
    ("it is eight four dash one two three four five", "spelled_digits"),
    ("call (201) 555-0123 tomorrow", "phone_number"),
    ("call 201-555-0123", "phone_number"),
    ("call +1 201 555 0123", "phone_number"),
    ("call 201 555 0123 tomorrow", "phone_number"),
    ("EIN 84 1234567", "id_number"),
    ("amex 3782 822463 10005", "id_number"),
    ("pids 49556 841234567", "id_number"),
    ("the routing is 021000021/2", "id_number"),
    # A number word just before a spaced or slashed run makes it one number, whatever its grouping.
    ("routing 021 000 021", "id_number"),
    ("account 12 3456 7890", "id_number"),
    ("card 1234 5678 9012 3456", "id_number"),
    ("account 123456/789", "id_number"),
    ("the routing number is 021 000 021", "id_number"),
    ("Tax ID: 84 123 4567", "id_number"),
    # An IBAN: letters and digits, so no digit run sees it. Its mod-97 check, or the word IBAN before it.
    ("the IBAN is GB82 WEST 1234 5698 7654 32, sort code on the frame", "id_number"),
    ("send it to DE89370400440532013000 today", "id_number"),
    ("IBAN GB00 WEST 1234 5698 7654 32", "id_number"),
    # Digits read in pairs or tens after a number word: two digits a word.
    ("the EIN is eighty-four, twelve, thirty-four, fifty-six, seven", "spelled_digits"),
    ("the EIN is eighty-four, one two three, forty-five, sixty-seven", "spelled_digits"),
    ("routing eighty four twelve thirty four five", "spelled_digits"),
    # Digits mixed with words, after a number word.
    ("EIN 84 one two three 4567", "spelled_digits"),
    ("the account is twelve 34 fifty-six 78 nine", "spelled_digits"),
]

# Number LISTS: a slash or a space between short numbers does not join them into one number.
LISTS = [
    "Ports 8777/8779/8790.",
    "pids 49556 3256 and 37728",
    "Steps 20 60 250 600 1200.",
    "Ports 8777 8779 8790 8810.",
    "Ports 8765 8810 8819 8790 are up.",
    "Sizes 100 200 300 400",
    "Runs 12/34/56/78/90 passed",
]

SPOKEN = [
    # A listed country's code at the wrong length is no IBAN, even when its mod-97 passes: DE IBANs are 22 long, this
    # is 21 and passes the check.
    "The code DE5137040044053201300 is a build stamp.",
    "It is 2026-12-07 at 13:47:05.",
    "On 2026-12-07 12 agents ran.",
    "The build tag is release-2026-12-07-3.",
    "The gatherer read 5,502 logs and 1,209,434 bytes.",
    "That costs $1,234.56 a year, 12.5 percent more.",
    "Version 0.9.3 is live on 47f3adf, merged in 17fe0df.",
    "git status ran 35.8 times a minute, down to 12.2.",
    "In 2026 we had 12 agents and 4 leads.",
    "one two three, testing",
    "Port 8765 and 8810 to 8819.",
    "Set Primary DNS to 192.0.2.151 on the Switch.",
    "The job came from IP 203.0.113.207, twice.",
    "That same login came from 203.0.113.207.",
    # Number words in ordinary speech, numbers mixed with words, and letter-digit codes that are no IBAN.
    "eighty-four, twelve, thirty-four",
    "twenty, thirty, forty minutes, then sixty.",
    "In twenty twenty-six we had 12 agents and four leads.",
    "nineteen eighty-four, twice",
    "one or two agents, three at most, 5 on a busy day",
    "page 2 of 10, then 3 of 10",
    "It ran 5 agents, twelve tasks and 30 minutes.",
    "The ESP32 board, the B2B deal and PR 1234 are open.",
    "Commit AB12CD34EF56 and GB82 are not account numbers.",
    "one hundred twenty three thousand four hundred",
    # Pairs, tens and numerals with no number word before them: in his history every one was a list.
    "eighty-four, twelve, thirty-four, fifty-six, seventy",
    "it is 84 one two three 4567",
    "Timings from stop to reply: sixteen, sixteen, thirty-three, thirty-seven, fifty-three seconds.",
    "the three runs from section four, four eighty seven, four eighty one and four eighty three.",
    "reached through the firewall at ten-twelve-one-thirty-four-one-fifty-six.",
    "one canvas tote, order 12345678, fifteen ninety-nine total",
    # Boundaries after a number word: "eighty-four" is two digits, so six in pairs is under the seven a spelled run
    # needs; numerals alone keep the nine-digit rule however they are spaced.
    "the EIN is eighty-four, twelve, thirty-four",
    "account 1234 5678 is the old one",
    # IBAN-shaped but no IBAN: too short for its country, a hex hash, an unlisted country.
    "the build tag GB82WEST1234 shipped",
    "commit de12ab34ef56cd78 is the one",
    "ZZ12 ABCD 1234 5678 9012 34 is a test string",
]


def test_numbers_after_an_iban_are_their_own_and_still_speak():
    """An IBAN is one number: the digits after it never join it into a longer run."""
    text = "IBAN GB82 WEST 1234 5698 7654 32-1234567 is the reference"
    assert spoken_ids.find(text)["kind"] == "id_number"
    assert spoken_ids.mask(text).endswith("-1234567 is the reference"), spoken_ids.mask(text)


def test_random_iban_shaped_tokens_and_hex_hashes_rarely_read_as_an_iban():
    """Only a listed country at exactly its length gets the check, so about 1 in 97 of the tokens that reach it pass,
    and almost none reach it: measured over 20,000 random tokens of each kind."""
    import random
    rng = random.Random(7)
    alnum, hexd = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", "0123456789abcdef"
    shaped = ["".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(2)) + f"{rng.randrange(100):02d}"
              + "".join(rng.choice(alnum) for _ in range(rng.randrange(11, 31))) for _ in range(20000)]
    hashes = ["".join(rng.choice(hexd) for _ in range(16)) for _ in range(20000)]
    # A hash made only of digits (about 0.05% of random ones) is a 16-digit number, and refused like one.
    for tokens, cap in ((shaped, 0.002), (hashes, 0.002)):
        rate = sum(1 for t in tokens if spoken_ids.find(f"see {t} now")) / len(tokens)
        assert rate <= cap, rate


@pytest.mark.parametrize("text,kind", REFUSED)
def test_an_id_number_is_found(text, kind):
    hit = spoken_ids.find(text)
    assert hit and hit["kind"] == kind, (text, hit)


@pytest.mark.parametrize("text", SPOKEN)
def test_ordinary_numbers_still_speak(text):
    assert spoken_ids.find(text) is None, text


@pytest.mark.parametrize("text", LISTS)
def test_a_list_of_numbers_still_speaks(text):
    assert spoken_ids.find(text) is None, (text, spoken_ids.find(text))
    assert spoken_ids.mask(text) == text


def test_a_card_shape_must_pass_the_card_check():
    """Four groups of four is a card only when its digits pass the Luhn check every card number carries."""
    assert spoken_ids.find("card 4111 1111 1111 1111")["kind"] == "id_number"
    assert spoken_ids.find("ports 8777 8779 8790 8810") is None


def test_the_refusal_never_echoes_the_number_whole():
    hit = spoken_ids.find("the EIN is 84-1234567")
    assert "1234567" not in hit["masked"] and hit["masked"].endswith("67"), hit


def test_phone_numbers_are_their_own_switch(monkeypatch):
    monkeypatch.setattr(config, "SAY_REFUSE_PHONE_NUMBERS", False)
    assert spoken_ids.find("call (201) 555-0123 tomorrow") is None
    assert spoken_ids.find("SSN 123-45-6789")["kind"] == "id_number"


def test_say_refuses_it_before_anything_is_synthesized(monkeypatch):
    def no(*a, **k):
        raise AssertionError("reached the server: nothing may be synthesized")
    monkeypatch.setattr(cli, "_request", no)
    args = types.SimpleNamespace(text="Sam's EIN is 84-1234567.", text_parts=["Sam's EIN is 84-1234567."],
                                 lane="magnus", session="main", intent=False)
    got = cli._say(args)
    assert got["spoke"] is False and got["code"] == "speaks_id_number", got
    assert "1234567" not in str(got), got
    assert "frame" in got["remedy"], got


@pytest.mark.parametrize("text,words", [
    ("EIN 84-1234567", "would speak an ID number (••-•••••67)"),
    ("call 201-555-0123", "would speak a phone number (•••-•••-••23)"),
    ("eight four one two three four five six seven", "would speak a number spelled out (9 digits spoken as words)"),
])
def test_the_refusal_names_the_kind_in_plain_words(text, words):
    assert words in spoken_ids.refusal(spoken_ids.find(text))["error"]


def test_the_code_is_registered():
    assert "speaks_id_number" in cli.ERROR_CODES
