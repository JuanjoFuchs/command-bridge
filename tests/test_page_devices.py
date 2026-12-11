"""`client_info.devices`: what a page can choose from, kept to counts and yes-or-no.

A missing mic picker was reported with nothing on the server to read the page's shape from. The page now sends
its device shape and the server stamps it as `page_devices`. A label or an id names his devices, so neither may
reach the log, whatever the page sends.
"""
from command_bridge import server


def test_counts_and_flags_pass():
    raw = {"inputs": 4, "outputs": 3, "labelled": True, "picker_inputs": 3, "picker_shown": True}
    assert server._page_devices(raw) == raw


def test_labels_and_ids_never_pass():
    raw = {"inputs": 2, "labels": ["Headset (Example BT)"], "ids": ["abc"], "picker_why": "Headset"}
    assert server._page_devices(raw) == {"inputs": 2}


def test_wrong_types_and_ranges_are_dropped():
    raw = {"inputs": "4", "outputs": -1, "picker_inputs": 65, "labelled": 1, "picker_shown": "yes"}
    assert server._page_devices(raw) is None
    assert server._page_devices({"inputs": True}) is None   # a bool is not a count


def test_nothing_usable_is_none():
    assert server._page_devices(None) is None
    assert server._page_devices([]) is None
    assert server._page_devices({}) is None
