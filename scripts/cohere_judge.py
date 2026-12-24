"""Judge where Cohere Transcribe Nano and parakeet heard his turns differently, from the shadow log already kept.

The live shadow (sessions/cohere-shadow.jsonl) decoded each of his turns with Cohere beside parakeet and kept every
pair that differs. Nothing here records, downloads or loads a model, and no part of a turn leaves this machine: the
script gathers each differing turn's evidence into a worksheet, a person or the local agent writes a verdict per turn
into a verdicts file, and the script scores them.

    python scripts/cohere_judge.py worksheet [--sessions <dir>] [--out <worksheet.jsonl>]
    python scripts/cohere_judge.py score <worksheet.jsonl> <verdicts.json> [--frame <file.html>]

THE SPLIT. A test of a new recognizer is scored on what the one in use gets wrong today, and his rule for speech is
the everyday words he has to say again, apart from names. So each differing turn is put in one class:
  no_meaning_change  every difference is a filler (um, hmm) or a spelling of the same word (recognised, recognized)
  name               a difference touches a name: an agent, a tool, a project (hotwords-names.txt, the lanes, --names)
  everyday           any other word
A no_meaning_change turn is counted but never scored: neither side is wrong.

THE EVIDENCE for a verdict, per turn: his turn before and after on the same lane, whether he said it again within 30 s
(his repeat: the strongest sign the first reading was wrong), what the agent answered, and the kept clip when it is
still on disk. A verdict is parakeet, cohere, both_wrong or cannot_tell; cannot_tell is a verdict, not a gap, so a
turn the evidence does not settle is never guessed.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

FILLERS = frozenset({"um", "uh", "huh", "mm", "hm", "hmm", "mhm", "mm-hmm", "uh-huh", "ah", "er", "oh"})
SPELLINGS = (("ise", "ize"), ("ised", "ized"), ("ising", "izing"), ("our", "or"), ("tre", "ter"), ("lled", "led"),
             ("lling", "ling"))
"""British and American spellings of one word: a difference between them changes no meaning."""
SPELLING_STEM = 3
"""Letters an ending pair needs before it: 'colour'/'color' is one word, 'our'/'or' and 'four'/'for' are two."""
COMPOUNDS = frozenset("""changelog teamwork readme cicd codebase database filename username setup login logout checkout
timestamp frontend backend screenshot keyboard website online offline standup sidebar dropdown worktree hotkey
playlist voiceprint notebook workflow homepage""".split())
"""Words that are the same written joined or apart. Only these: 'a part'/'apart', 'may be'/'maybe' and 'in to'/'into'
are different words, so two words joined are one form only when the joined word is on this list."""
STOP = frozenset("""a an the and or but so if then to of in on at for with from by as is are was were be been it its
this that these those i you we he she they me my your our do does did not no yes can could will would should just
us am
""".split())
REPEAT_GAP_S = 30.0
REPEAT_SHARE = 0.5
"""His next turn is a repeat of this one when it starts within REPEAT_GAP_S and holds at least this share of this
turn's content words."""
ANSWER_WITHIN_S = 120.0
VERDICTS = ("parakeet", "cohere", "both_wrong", "cannot_tell")
CLASSES = ("everyday", "name", "no_meaning_change")
COLUMNS = ("cohere", "parakeet", "both_wrong", "cut_at_edge", "cannot_tell", "not_scored", "unjudged")
"""Every turn lands in exactly one: a turn cut at the clip's edge is its own column, taken out of its verdict, and a
no_meaning_change turn is not_scored."""


def words(text: str | None) -> list[str]:
    out = []
    for w in (text or "").split():
        n = w.strip(".,!?;:\"()[]{}…-—'").lower()
        if n:
            out.append(n)
    return out


def same_word(a: str, b: str) -> bool:
    """Two spellings of one word: equal letters, or a British/American ending pair."""
    a, b = re.sub(r"[^a-z0-9]", "", a.lower()), re.sub(r"[^a-z0-9]", "", b.lower())
    if a == b:
        return True
    for x, y in SPELLINGS:
        for p, q in ((x, y), (y, x)):
            if (a.endswith(p) and b.endswith(q) and a[:-len(p)] == b[:-len(q)]
                    and len(a) - len(p) >= SPELLING_STEM):
                return True
    return False


FORMS = {"wanna": "want to", "gonna": "going to", "gotta": "got to", "i'd": "i would", "i'm": "i am",
         "it's": "it is", "how's": "how is", "what's": "what is", "that's": "that is", "you're": "you are",
         "we're": "we are", "they're": "they are", "don't": "do not", "can't": "cannot", "won't": "will not",
         "alright": "all right", "ok": "okay"}
"""Contractions and run-together forms, written out: the same words, so a difference between them changes nothing."""
ONES = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                   "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if i > 1}


def _numbers(ws: list[str]) -> list[str]:
    """Number words as digits ('twenty five' -> '25'), so 'ten' and '10' read the same."""
    out: list[str] = []
    i = 0
    while i < len(ws):
        if ws[i] in TENS:
            n = TENS[ws[i]]
            if i + 1 < len(ws) and ws[i + 1] in ONES and ONES[ws[i + 1]] < 10:
                n, i = n + ONES[ws[i + 1]], i + 1
            out.append(str(n))
        elif ws[i] in ONES:
            out.append(str(ONES[ws[i]]))
        else:
            out.append(ws[i])
        i += 1
    return out


def form(text: str | None) -> list[str]:
    """The words in one form: fillers off, contractions written out, numbers as digits, letters and digits only, and
    two neighbouring words joined when the joined word is a known compound (COMPOUNDS), so 'change log' and
    'changelog' are one form while 'a part' and 'apart' stay two. A hyphen is a word break ('text-to-speech' is
    'text to speech'), and letters spelled one by one are one word ('t v' is 'tv')."""
    ws = [x for w in words(text) if w not in FILLERS for x in FORMS.get(w, w).split()]
    ws = [t for t in (re.sub(r"[^a-z0-9]", "", p) for w in _numbers(ws) for p in w.split("-")) if t]
    out: list[str] = []
    for w in ws:
        if out and out[-1] + w in COMPOUNDS:
            out[-1] += w
        else:
            out.append(w)
    return _spelled(out)


def _spelled(ws: list[str]) -> list[str]:
    """Letters spelled one by one are one word: a run of three or more always ('a p i' is 'api'); a pair only when
    neither letter is 'a' or 'i', which are words of their own, and the pair joined is no stop word ('t v' is 'tv',
    while 'a m', 'i t', 'u s' and 'a i' stay two words)."""
    out: list[str] = []
    i = 0
    while i < len(ws):
        j = i
        while j < len(ws) and len(ws[j]) == 1 and ws[j].isalpha():
            j += 1
        run = ws[i:j]
        if len(run) >= 3 or (len(run) == 2 and not set(run) & {"a", "i"} and "".join(run) not in STOP):
            out.append("".join(run))
            i = j
        else:
            out.append(ws[i])
            i += 1
    return out


def meaning_free(op: dict[str, Any]) -> bool:
    """A difference that changes no meaning: only fillers on both sides, the same words in another form (joined or
    split, contracted, a number in words or digits), or the same words spelled differently."""
    p, c = words(op.get("parakeet")), words(op.get("cohere"))
    if form(op.get("parakeet")) == form(op.get("cohere")):
        return True
    return len(p) == len(c) and all(same_word(a, b) for a, b in zip(p, c, strict=True))


def classify(diff: list[dict[str, Any]], names: set[str]) -> str:
    """PURE. no_meaning_change when every difference is meaning-free; else name when any differing word, on either
    side, is a name (or a name's spoken parts, joined: 'forget me not' is Forgetmenot); else everyday."""
    live = [op for op in diff if not meaning_free(op)]
    if not live:
        return "no_meaning_change"
    for op in live:
        for side in ("parakeet", "cohere"):
            ws = words(op.get(side))
            if any(w in names for w in ws) or "".join(ws) in names:
                return "name"
    return "everyday"


def content(text: str | None) -> list[str]:
    return [w for w in words(text) if w not in STOP and w not in FILLERS]


def _t(wall: str | None) -> float | None:
    try:
        return datetime.fromisoformat(str(wall)).timestamp()
    except ValueError:
        return None


def his_repeat(turn: dict[str, Any], after: list[dict[str, Any]], *readings: str | None) -> dict[str, Any] | None:
    """PURE. The first of his following turns (in order) that starts within REPEAT_GAP_S and restates this one, by
    the turn's own text or any other reading of it: a repeat of a misheard turn shares few words with the mishearing,
    so it is matched against the other recognizer's reading too."""
    t0 = _t(turn.get("wall"))
    versions = [c for c in (content(x) for x in (turn.get("text"), *readings)) if c]
    if not versions or t0 is None:
        return None
    for nxt in after:
        t1 = _t(nxt.get("wall"))
        if t1 is None or t1 - t0 > REPEAT_GAP_S:
            return None
        theirs = set(content(nxt.get("text")))
        if any(sum(w in theirs for w in mine) / len(mine) >= REPEAT_SHARE for mine in versions):
            return {"turn": nxt.get("id"), "text": nxt.get("text"), "gap_s": round(t1 - t0, 1)}
    return None


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def read_names(root: Path, lanes: list[str], extra: list[str]) -> set[str]:
    names = {w.lower() for w in lanes} | {w.lower() for w in extra}
    f = root / "hotwords-names.txt"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                names |= {w.lower() for w in words(line)} | {"".join(words(line))}
    return names


def worksheet(shadow: list[dict[str, Any]], turns: list[dict[str, Any]], said: list[dict[str, Any]],
              names: set[str], audio_dir: Path) -> list[dict[str, Any]]:
    """PURE but for checking a clip is on disk. One row per differing shadow turn, with its class and evidence."""
    by_id = {t.get("id"): i for i, t in enumerate(turns)}
    out = []
    for s in shadow:
        if "turn" not in s or not s.get("diff"):
            continue
        i = by_id.get(s["turn"])
        turn = turns[i] if i is not None else {"id": s["turn"], "text": s.get("parakeet"), "wall": s.get("wall")}
        lane = turn.get("lane")
        same = [t for t in turns if t.get("lane") == lane] if i is not None else []
        j = next((k for k, t in enumerate(same) if t.get("id") == s["turn"]), None)
        before = same[j - 1].get("text") if j else None
        after = same[j + 1:j + 6] if j is not None else []
        t0 = _t(turn.get("wall"))
        answer = next((c.get("text") for c in said if c.get("lane") == lane and t0 is not None
                       and (_t(c.get("wall")) or 0) >= t0 and (_t(c.get("wall")) or 0) - t0 <= ANSWER_WITHIN_S),
                      None)
        wav = audio_dir / f"{s['turn']}.wav"
        out.append({"turn": s["turn"], "wall": s.get("wall"), "lane": lane,
                    "class": classify(s["diff"], names), "parakeet": s.get("parakeet"), "cohere": s.get("cohere"),
                    "diff": s["diff"], "before": before, "after": after[0].get("text") if after else None,
                    "repeat": his_repeat(turn, after, s.get("cohere")), "answer": answer,
                    "clip": str(wav) if wav.exists() else None})
    return out


def score(sheet: list[dict[str, Any]], verdicts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """PURE. Counts per class and verdict. A no_meaning_change turn is counted, never scored. A scored turn with no
    verdict is reported as unjudged, never folded into cannot_tell."""
    table: dict[str, dict[str, int]] = {c: dict.fromkeys(COLUMNS, 0) for c in CLASSES}
    for row in sheet:
        c = row["class"]
        if c == "no_meaning_change":
            table[c]["not_scored"] += 1
            continue
        got = verdicts.get(str(row["turn"])) or {}
        v = got.get("verdict")
        if v is not None and v not in VERDICTS:
            raise ValueError(f"turn {row['turn']}: verdict {v!r} is not one of {VERDICTS}")
        table[c]["cut_at_edge" if got.get("edge") else v or "unjudged"] += 1
    scored = {c: table[c] for c in ("everyday", "name")}
    return {"turns": len(sheet), "table": table,
            "cohere_better": sum(t["cohere"] for t in scored.values()),
            "parakeet_better": sum(t["parakeet"] for t in scored.values()),
            "cut_at_edge": sum(1 for r in sheet if (verdicts.get(str(r["turn"])) or {}).get("edge")),
            "repeated": sum(1 for r in sheet if r.get("repeat")),
            "clips_kept": sum(1 for r in sheet if r.get("clip"))}


CARD = ("<meta name=color-scheme content='dark light'><style>"
        "body{margin:0;background:#0f1115;color:#e8eaee;font-family:system-ui,sans-serif}"
        ".card{box-sizing:border-box;width:100%;max-width:1024px;margin:0 auto;padding:40px;background:#0f1115;"
        "color:#e8eaee;font-size:40px;line-height:1.3}"
        "h1{font-size:52px;margin:0 0 24px}table{border-collapse:collapse;margin:0 0 32px}"
        "th,td{font-size:38px;padding:8px 14px;border-bottom:2px solid #3a3f4a;text-align:right;vertical-align:bottom}"
        ".t{font-weight:700;color:#ffffff}"
        "th:first-child{text-align:left}ol{list-style:none;padding:0;margin:0}li{margin:0 0 28px}"
        ".why{color:#b8bdc8;font-size:38px}</style>")
"""A card to read on a phone: 38 px text or more, one column, full width up to a max, its own background and
text colour."""
SHORT = {"cohere": "Cohere", "parakeet": "parakeet", "both_wrong": "both wrong", "cannot_tell": "can't tell",
         "cut_at_edge": "cut at edge", "not_scored": "not scored", "unjudged": "unjudged",
         "everyday": "everyday", "name": "name", "no_meaning_change": "no meaning change"}


PHONE_EXAMPLES_PER_CARD = 2
"""Examples on one phone card. On a phone a frame is shrunk to fit the canvas's HEIGHT and the app's canvas is short
(360 x 410): a 1024 x 1450 card landed at 3 px. Until a frame fits the width and scrolls there, a phone card stays near
1024 x 1060, which at 38 px text holds the table alone, or two examples with their reasons."""


def phone_cards(result: dict[str, Any], sheet: list[dict[str, Any]], verdicts: dict[str, dict[str, Any]],
                examples: list[int], summary: list[int]) -> list[str]:
    """The phone's cards: the headline and table alone, then the summary examples PHONE_EXAMPLES_PER_CARD at a time,
    each keeping its number among `examples`."""
    n = PHONE_EXAMPLES_PER_CARD
    return ([render(result, sheet, verdicts, examples, show=[])]
            + [render(result, sheet, verdicts, examples, show=summary[i:i + n], table=False)
               for i in range(0, len(summary), n)])


def render(result: dict[str, Any], sheet: list[dict[str, Any]], verdicts: dict[str, dict[str, Any]],
           examples: list[int], show: list[int] | None = None, table: bool = True) -> str:
    """The frame: a one-line headline, the small table, then the numbered examples. `show` picks which of `examples`
    appear (none, for the table's own phone card); each keeps its number in `examples`, which is how the clips are
    numbered. `table=False` is an examples card: a short title, no table."""
    e = html.escape
    t = result["table"]
    cols = [k for k in COLUMNS if k != "unjudged" or any(t[c][k] for c in CLASSES)]
    order = ("name", "everyday", "no_meaning_change")
    head = "".join(f"<th>{SHORT[k]}</th>" for k in cols) + "<th>total</th>"
    rows = "".join(f"<tr><th>{SHORT[c]}</th>" + "".join(f"<td>{t[c][k]}</td>" for k in cols)
                   + f"<td class=t>{sum(t[c].values())}</td></tr>" for c in order)
    rows += ("<tr><th>total</th>" + "".join(f"<td class=t>{sum(t[c][k] for c in CLASSES)}</td>" for k in cols)
             + f"<td class=t>{sum(sum(t[c].values()) for c in CLASSES)}</td></tr>")
    by = {r["turn"]: r for r in sheet}
    ex = []
    for n, turn in enumerate(examples, 1):
        r, v = by.get(turn), verdicts.get(str(turn)) or {}
        if not r or (show is not None and turn not in show):
            continue
        label = "cut at edge" if v.get("edge") else SHORT.get(v.get("verdict", ""), "unjudged")
        ex.append(f"<li><b>{n}.</b> {e(label)}: parakeet “"
                  f"{e(r['parakeet'] or '')}” · Cohere “{e(r['cohere'] or '')}”"
                  f"<br><span class=why>{e(v.get('why', ''))}</span></li>")
    top = (f"<h1>Of {result['turns']} turns heard differently: Cohere right {sum(t[c]['cohere'] for c in CLASSES)}, "
           f"parakeet right {sum(t[c]['parakeet'] for c in CLASSES)}</h1>"
           f"<table><tr><th></th>{head}</tr>{rows}</table>" if table else "<h1>Cohere Nano vs parakeet: examples</h1>")
    return (f"<!doctype html><meta charset=utf-8>{CARD}<title>Cohere Nano vs parakeet</title><div class=card>"
            f"{top}{f'<ol>{chr(10).join(ex)}</ol>' if ex else ''}</div>")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("worksheet")
    w.add_argument("--sessions", default=str(Path(__file__).resolve().parents[1] / "sessions"))
    w.add_argument("--session", default="main")
    w.add_argument("--names", default="", help="extra names, comma separated")
    w.add_argument("--out", default=None)
    s = sub.add_parser("score")
    s.add_argument("sheet")
    s.add_argument("verdicts", help="JSON: {turn: {verdict, why}, ..., \"examples\": [turn, ...]}")
    s.add_argument("--frame", default=None, help="the phone card: the verdicts file's \"summary\" examples only")
    s.add_argument("--examples-frame", default=None, help="every example, for the laptop")
    a = ap.parse_args(argv)
    if a.cmd == "worksheet":
        d = Path(a.sessions)
        lanes = list(json.loads((d / f"{a.session}.lanes.json").read_text(encoding="utf-8")))
        names = read_names(Path(__file__).resolve().parents[1], lanes, [x for x in a.names.split(",") if x])
        sheet = worksheet(read_jsonl(d / "cohere-shadow.jsonl"), read_jsonl(d / f"{a.session}.jsonl"),
                          read_jsonl(d / f"{a.session}.said.jsonl"), names, d / f"{a.session}.turn-audio")
        out = Path(a.out or d / f"{a.session}.asr-ab" / "cohere-worksheet.jsonl")
        os.makedirs(out.parent, exist_ok=True)
        out.write_text("".join(json.dumps(r) + "\n" for r in sheet), encoding="utf-8")
        counts = {c: sum(r["class"] == c for r in sheet) for c in CLASSES}
        print(json.dumps({"out": str(out), "turns": len(sheet), **counts,
                          "repeated": sum(1 for r in sheet if r["repeat"]),
                          "clips_kept": sum(1 for r in sheet if r["clip"])}, indent=1))
        return 0
    sheet = read_jsonl(Path(a.sheet))
    verdicts = json.loads(Path(a.verdicts).read_text(encoding="utf-8"))
    examples = [int(t) for t in verdicts.pop("examples", [])]
    summary = [int(t) for t in verdicts.pop("summary", examples[:4])]
    result = score(sheet, verdicts)
    if a.frame:
        # The phone cards: <frame> holds the table, <frame stem>-2, -3 ... the summary examples, two a card.
        base = Path(a.frame)
        paths = [base] + [base.with_name(f"{base.stem}-{i}{base.suffix}") for i in range(2, 2 + len(summary))]
        cards = phone_cards(result, sheet, verdicts, examples, summary)
        for p, card in zip(paths, cards, strict=False):    # one card per path written, a missing card none
            p.write_text(card, encoding="utf-8")
        result["frames"] = [str(p) for p in paths[:len(cards)]]
    if a.examples_frame:
        Path(a.examples_frame).write_text(render(result, sheet, verdicts, examples), encoding="utf-8")
        result["examples_frame"] = a.examples_frame
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
