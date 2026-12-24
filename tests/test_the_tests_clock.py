"""The clock conftest gives every test: two readings are never the same."""
from __future__ import annotations

from tests.conftest import _never_the_same


def test_a_clock_that_stands_still_still_tells_first_from_second():
    read = _never_the_same(lambda: 1000.0)
    assert read() < read() < read() < 1000.01


def test_a_clock_that_moves_is_left_as_it_is():
    times = iter([1000.0, 1000.5, 2000.0])
    read = _never_the_same(lambda: next(times))
    assert [read(), read(), read()] == [1000.0, 1000.5, 2000.0]


def test_a_clock_set_back_is_followed():
    times = iter([1000.0, 400.0])
    read = _never_the_same(lambda: next(times))
    assert [read(), read()] == [1000.0, 400.0]
