"""A canvas stream that takes camera moves and never answers them is named, and is not counted as having got one.

A look was sent to three streams and only one page ever answered: the other two were open streams with nobody behind
them (a phone asleep, a frozen tab), and they counted as delivered. Now a stream that took a move and said nothing for
SILENT_AFTER_S shows in `status.canvas_silent`, and a move's `delivered_to` counts only the streams that answer. Stand-in
stream queues on a real canvas state; the clock is set by hand."""
import types

import pytest

from command_bridge.canvas import server as canvas

T0 = 1_800_000_000.0


class Q:
    def __init__(self):
        self.got = []

    def put(self, item):
        self.got.append(item)


@pytest.fixture
def st(monkeypatch):
    clock = types.SimpleNamespace(now=T0)
    monkeypatch.setattr(canvas.time, "time", lambda: clock.now)
    s = canvas.state("silent-test")
    s.subscribers.clear()
    s.clock = clock
    yield s
    s.subscribers.clear()


def _stream(st, view, peer="127.0.0.1", agent="Mozilla/5.0 (Linux; Android 14) wv"):
    q = Q()
    canvas.tag_stream(q, view, peer, agent)
    st.subscribers.append(q)
    return q


def _look(st, fid="f"):
    return canvas._publish_look(st, "look", {"id": fid, "lane": "magnus"})


def test_a_stream_that_never_answers_is_silent_and_not_counted(st):
    _stream(st, "laptop1", agent="Mozilla/5.0 (Windows NT 10.0)")
    phone = _stream(st, "phone1")
    assert _look(st) == 2, "nothing is known yet: both count"
    canvas.look_answered(st, T0, "laptop1", outcome="framed", visible=True)
    st.clock.now = T0 + canvas.SILENT_AFTER_S + 1
    assert _look(st, "g") == 1, "the phone took a move and never answered: it is not counted"
    assert phone.got and phone.got[-1][1]["id"] == "g", "it is still sent the move, in case it wakes"
    (row,) = canvas.silent_streams("silent-test", now=st.clock.now)
    assert row["view"] == "phone1" and row["client"] == "android" and row["unanswered"] >= 1
    assert row["oldest_unanswered_s"] >= canvas.SILENT_AFTER_S


def test_inside_the_grace_a_page_is_not_silent_yet(st):
    _stream(st, "phone1")
    _look(st)
    st.clock.now = T0 + canvas.SILENT_AFTER_S - 1
    assert canvas.silent_streams("silent-test", now=st.clock.now) == []
    assert _look(st, "g") == 1


def test_a_page_that_answers_again_is_counted_again(st):
    _stream(st, "phone1")
    _look(st)
    st.clock.now = T0 + canvas.SILENT_AFTER_S + 1
    assert canvas.silent_streams("silent-test", now=st.clock.now)
    canvas.look_answered(st, T0, "phone1", outcome="replay_skipped", visible=True)   # it woke and answered
    assert canvas.silent_streams("silent-test", now=st.clock.now) == []
    assert _look(st, "g") == 1


def test_a_stream_sent_no_move_is_never_silent(st):
    _stream(st, "laptop1")
    st.clock.now = T0 + 600
    assert canvas.silent_streams("silent-test", now=st.clock.now) == []


def test_a_page_with_no_view_is_answered_for_by_where_it_posts_from(st):
    _stream(st, None, peer="192.0.2.5")
    _look(st)
    canvas.look_answered(st, T0, None, outcome="framed", visible=True, peer="192.0.2.5")
    st.clock.now = T0 + canvas.SILENT_AFTER_S + 1
    assert canvas.silent_streams("silent-test", now=st.clock.now) == []


def test_one_answer_clears_both_streams_of_a_page(st):
    """Every UI page opens two streams: the shell's and its canvas frame's, both carrying the page's view. Its one
    answer clears both, or every live page of his reads as silent."""
    shell, frame = _stream(st, "laptop1"), _stream(st, "laptop1")
    _look(st)
    canvas.look_answered(st, T0, "laptop1", outcome="framed", visible=True, peer="127.0.0.1")
    st.clock.now = T0 + canvas.SILENT_AFTER_S + 1
    assert canvas.silent_streams("silent-test", now=st.clock.now) == []
    assert _look(st, "g") == 2 and shell.got and frame.got


def test_with_no_stream_of_its_view_left_its_answer_clears_by_where_it_posts_from(st):
    """A canvas frame from before streams carried the view: its stream has none, and its page answers with one."""
    _stream(st, None, peer="192.0.2.5")
    _look(st)
    canvas.look_answered(st, T0, "laptop1", outcome="framed", visible=True, peer="192.0.2.5")
    st.clock.now = T0 + canvas.SILENT_AFTER_S + 1
    assert canvas.silent_streams("silent-test", now=st.clock.now) == []


def test_status_lists_them_and_describe_says_what_they_are():
    from command_bridge import cli
    assert "canvas_silent" in cli.STATUS_SUMMARY_KEYS
    assert "never counted" in cli.DESCRIBE["commands"]["status"]["returns"]["canvas_silent"]
