"""Canvas frames sit in reading order: creation order, left to right, then down.

JJ, 2026-11-13 17:17:05-44 (via magnus): *"I think the way we put frames in the canvas should follow an
order like it should go top to bottom left to right"* · *"and the frames should stack that way. So that if
I want to find a specific frame, I know roughly where it should be in the canvas if I follow this logic."*
JJ, 2026-11-14 11:39:14, on creation vs last-edited order: *"it should be by created. I agree."*

Design: sessions/main.canvas/regulus/reading-order-design.md. The seam is the page's own packer,
`packFrames` in canvas/page.py, run under node: frames in (creation order, sizes, pinned spots), spots
out. The browser side (`layout()` feeding it the measured cards) is the skyline harness's job.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import canvas

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
pytestmark = needs_node

GAP = 48
LAPTOP = 1360 / 760     # a computer's canvas
PHONE = 390 / 700       # a phone's, portrait


def _block(src: str, marker: str) -> str:
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def pack(items, aspect=LAPTOP):
    """items: (w, h) or (w, h, at) or (w, h, at, "ink"), in creation order -> [(x, y), ...]."""
    js_items = []
    for it in items:
        w, h = it[0], it[1]
        at = it[2] if len(it) > 2 else None
        js_items.append({"w": w, "h": h, "at": at, "ink": len(it) > 3 and it[3] == "ink"})
    js = (_block(PAGE, "function packFrames(") +
          f"\nconsole.log(JSON.stringify(packFrames({json.dumps(js_items)}, {aspect}, {GAP})));")
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    return [tuple(s["at"]) for s in json.loads(out)]


def reading_order(spots, sizes):
    """Indices sorted the way he reads: by row (top edge), then left to right."""
    return sorted(range(len(spots)), key=lambda i: (spots[i][1], spots[i][0]))


def overlaps(spots, sizes):
    for i in range(len(spots)):
        for j in range(i + 1, len(spots)):
            (x1, y1), (w1, h1) = spots[i], sizes[i][:2]
            (x2, y2), (w2, h2) = spots[j], sizes[j][:2]
            if x1 < x2 + w2 and x2 < x1 + w1 and y1 < y2 + h2 and y2 < y1 + h1:
                return (i, j)
    return None


MIXED = [(900, 300), (500, 700), (700, 400), (400, 900), (900, 500), (600, 300), (500, 600), (800, 400)]


def test_a_fresh_pack_reads_in_creation_order_even_when_heights_differ():
    # The skyline placed the tallest first at the top left, so a lane's newest tall frame came before
    # its oldest short one. In reading order the first frame made is always the first one read.
    spots = pack(MIXED)
    assert reading_order(spots, MIXED) == list(range(len(MIXED)))
    assert spots[0] == (0, 0)
    assert overlaps(spots, MIXED) is None


def test_rows_fill_left_to_right_and_top_align():
    sizes = [(400, 300)] * 6
    spots = pack(sizes)
    rows = sorted({y for _, y in spots})
    assert len(rows) >= 2, spots                     # it wraps, not one endless row
    first = [s for s in spots if s[1] == rows[0]]
    assert [x for x, _ in first] == [i * (400 + GAP) for i in range(len(first))]


def test_an_append_moves_nothing_and_lands_after_the_last_frame():
    spots = pack(MIXED[:6])
    pinned = [(w, h, list(at)) for (w, h), at in zip(MIXED[:6], spots, strict=True)]
    after = pack(pinned + [MIXED[6]])
    assert after[:6] == spots
    order = reading_order(after, MIXED[:7])
    assert order[-1] == 6, after                     # the newest is the last one read


def test_a_deleted_frame_leaves_its_gap_until_the_repack():
    sizes = [(400, 300)] * 6
    spots = pack(sizes)
    kept = [(w, h, list(at)) for i, ((w, h), at) in enumerate(zip(sizes, spots, strict=True)) if i != 1]
    after = pack(kept + [(400, 300)])
    assert after[-1] != spots[1]                     # never into the hole: it would read before older frames
    assert reading_order(after, kept + [(400, 300)])[-1] == len(kept)
    # the re-pack (every position cleared) closes the gap, still in creation order
    repacked = pack([(w, h) for w, h, _ in kept] + [(400, 300)])
    assert repacked[1] == spots[1]
    assert reading_order(repacked, sizes) == list(range(6))


def test_the_board_takes_the_screens_shape():
    # As the skyline did (JJ, 2026-10-22, against a column of frames): wide on a computer, tall on a phone.
    def extent(spots, sizes):
        return (max(x + w for (x, _), (w, _) in zip(spots, sizes, strict=True)),
                max(y + h for (_, y), (_, h) in zip(spots, sizes, strict=True)))
    desktop = [(1360, 500), (500, 500), (1360, 700), (700, 400), (1360, 400), (1360, 600)]
    w, h = extent(pack(desktop, LAPTOP), desktop)
    assert w > h, (w, h)
    phone = [(320, 500), (280, 300), (340, 700), (300, 420), (260, 260), (330, 560)]
    w, h = extent(pack(phone, PHONE), phone)
    assert h > w, (w, h)


def test_frames_added_one_at_a_time_match_a_fresh_pack_of_the_same_frames():
    # Each append sees a slightly bigger W, so this is about order and no overlap, not identical spots.
    pinned, sizes = [], []
    for wh in MIXED:
        sizes.append(wh)
        spots = pack(pinned + [wh])
        pinned.append((wh[0], wh[1], list(spots[-1])))
    final = [tuple(p[2]) for p in pinned]
    assert reading_order(final, sizes) == list(range(len(sizes)))
    assert overlaps(final, sizes) is None


def test_the_browser_mix_added_one_at_a_time_still_packs_wider_than_tall():
    # mizar's away run, 2026-11-14: test_canvas_skyline's six DESKTOP frames, added one by one on a
    # 1440x900 laptop, came out 2138x2536, a column: JJ's 10-22 "it follows like a vertical pattern".
    desktop = [(1360, 500), (500, 500), (1360, 700), (700, 400), (1360, 400), (1360, 600)]
    board = pinned_board(desktop, 1440 / 900)
    spots = [tuple(b[2]) for b in board]
    w = max(x + bw for (x, _), (bw, _) in zip(spots, desktop, strict=True))
    h = max(y + bh for (_, y), (_, bh) in zip(spots, desktop, strict=True))
    assert w >= h, (w, h, spots)
    assert reading_order(spots, desktop) == list(range(6))
    assert overlaps(spots, desktop) is None
    # ...and the same rule still gives a phone a tall board, one frame at a time.
    phone = [(320, 500), (280, 300), (340, 700), (300, 420), (260, 260), (330, 560)]
    board = pinned_board(phone, 390 / 844)
    spots = [tuple(b[2]) for b in board]
    w = max(x + bw for (x, _), (bw, _) in zip(spots, phone, strict=True))
    h = max(y + bh for (_, y), (_, bh) in zip(spots, phone, strict=True))
    assert h >= w, (w, h, spots)


def test_a_grown_older_frame_keeps_its_spot_and_the_newer_one_moves():
    # f0 was 400 wide and f1 sat beside it; f0 grew to 700 and now covers f1's spot.
    spots = pack([(700, 300, [0, 0]), (400, 300, [448, 0])])
    assert spots[0] == (0, 0)
    assert overlaps(spots, [(700, 300), (400, 300)]) is None


def pinned_board(sizes, aspect=LAPTOP):
    """Pack `sizes` one at a time, as frames arrive, and return them pinned: [(w, h, [x, y])]."""
    board = []
    for wh in sizes:
        spots = pack(board + [wh], aspect)
        board.append((wh[0], wh[1], list(spots[-1])))
    return board


def test_a_grown_frame_reflows_the_frames_after_it_in_order_not_its_neighbour_to_the_end():
    # mizar, 2026-11-14 F1: f0 grew over f1 and f1 went to the END (order 0,2,3,4,5,1).
    sizes = [(400, 300)] * 6
    board = pinned_board(sizes)
    grown = [(900, 300, board[0][2])] + board[1:]
    spots = pack(grown)
    assert spots[0] == tuple(board[0][2])                 # the grown frame keeps its spot
    assert reading_order(spots, grown) == list(range(6))
    assert overlaps(spots, grown) is None


def test_a_frame_that_moves_to_a_new_row_takes_every_later_frame_with_it():
    # A frame that grew TALLER pushes the one under it to a new row at the bottom; the next one, beside
    # that, overlaps nothing, but left where it was it would read before the frame that moved.
    sizes = [(400, 300)] * 9
    board = pinned_board(sizes)
    tall = next(i for i, b in enumerate(board) if b[2][0] == 0 and b[2][1] > 0)   # first frame of row 2
    below = next(i for i, b in enumerate(board) if i > tall and b[2][0] == 0)     # first frame of row 3
    assert below + 1 < len(board) and board[below + 1][2][1] == board[below][2][1]
    grown = list(board)
    grown[tall] = (400, 1000, board[tall][2])
    # Laid out on the phone, whose own fit is one frame wide, so the rows stop at the board's edge and the
    # moved frame can't take the end of its row: it has to start a new one.
    spots = pack(grown, PHONE)
    assert spots[below][1] > max(b[2][1] for b in board), spots
    assert spots[tall] == tuple(board[tall][2])
    assert reading_order(spots, grown) == list(range(len(grown)))
    assert overlaps(spots, grown) is None


def test_a_frame_still_rendering_keeps_its_place_when_it_measures():
    # mizar F2: a 0x0 mermaid frame, then another frame placed beside it, then the first measures.
    # It used to swap with the next one (order 0,1,3,2).
    board = pinned_board([(400, 300), (400, 300)])
    spots = pack(board + [(0, 0)])                        # still rendering: placed, not pinned
    board.append((0, 0, None))
    spots = pack(board + [(400, 300)])
    board.append((400, 300, list(spots[-1])))
    measured = board[:2] + [(500, 300, None)] + board[3:]
    final = pack(measured)
    assert reading_order(final, measured) == [0, 1, 2, 3]
    assert overlaps(final, measured) is None


def test_an_append_beside_the_last_frame_clears_an_older_frame_in_the_way():
    # mizar gap (a). Legacy spots: A tall at the right, B under-left of it. Right of B is inside A.
    board = [(400, 600, [448, 0]), (400, 300, [0, 348])]
    spots = pack(board + [(400, 300)])
    assert overlaps(spots, [(400, 600), (400, 300), (400, 300)]) is None


def test_a_row_can_run_as_wide_as_the_board_already_is():
    # mizar gap (b): pinned on a laptop (two in row 1, one in row 2), opened on a phone, whose own fit
    # would wrap at one frame. The append continues row 2 rather than starting row 3.
    board = [(400, 300, [0, 0]), (400, 300, [448, 0]), (400, 300, [0, 348])]
    spots = pack(board + [(400, 300)], PHONE)
    assert spots[-1] == (448, 348)


def test_a_new_row_starts_under_the_tallest_frame_not_the_last_one():
    # mizar gap (c): the last frame is short, an older one in its row is tall.
    board = [(400, 900, [0, 0]), (400, 300, [448, 0])]
    spots = pack(board + [(3000, 300)])
    assert spots[-1] == (0, 948)


def out_of_order(items, aspect=LAPTOP):
    js_items = [{"w": w, "h": h, "at": at, "ink": False} for w, h, at in items]
    js = (_block(PAGE, "function packFrames(") + "\n" + _block(PAGE, "function outOfReadingOrder(") +
          f"\nconst it = {json.dumps(js_items)};"
          f"\nconsole.log(JSON.stringify(outOfReadingOrder(it, packFrames(it, {aspect}, {GAP}))));")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)


def test_a_lane_on_the_skylines_spots_is_found_out_of_order():
    # mizar F3: magnus's 107 frames kept their skyline spots and an append landed in the top row.
    assert out_of_order([(400, 300, [448, 0]), (400, 300, [0, 0])]) is True       # newer to the left
    assert out_of_order([(400, 300, [0, 348]), (400, 300, [0, 0])]) is True       # newer above


def test_a_board_in_reading_order_with_a_gap_is_not_re_packed():
    board = pinned_board([(400, 300)] * 6)
    assert out_of_order(board) is False
    assert board[2][2][1] == board[4][2][1], board                                # 2, 3, 4 share a row
    assert out_of_order(board[:3] + board[4:]) is False                           # a delete's gap in it


def test_the_page_re_packs_an_out_of_order_lane_once_when_he_cant_see_it():
    layout = _block(PAGE, "function layout() {")
    assert "outOfReadingOrder(items, spots)" in layout
    assert "repackLater.add(live)" in layout and "repackNow(live)" in layout
    assert "!migrating" in layout


def test_ink_keeps_its_spot_and_blocks_nothing():
    spots = pack([(400, 300, [0, 0]), (200, 200, [50, 50], "ink"), (400, 300)])
    assert spots[1] == (50, 50)
    assert spots[2] == (448, 0)                      # placed as if the sketch were not there


def test_a_frame_wider_than_the_row_still_gets_its_own_row():
    spots = pack([(400, 300), (3000, 300)])
    assert spots[1] == (0, 348)


def test_the_page_lays_out_through_the_packer_in_lane_order():
    layout = _block(PAGE, "function layout() {")
    assert "packFrames(items, aspect, GAP)" in layout
    assert "for (const id of order)" in layout
    assert "sort(" not in layout                     # creation order goes in as it is
