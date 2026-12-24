"""`serve --lan` on Linux: the Wi-Fi address is picked from `ip -j -4 addr`, and nothing else ever is."""
from command_bridge import lan


def link(name, ip, prefix=24, state="UP"):
    return {"ifname": name, "operstate": state,
            "addr_info": [{"family": "inet", "local": ip, "prefixlen": prefix}]}


def pick(*links):
    return lan.choose(lan.linux_rows(list(links), lambda name: name.startswith("wl")))


def test_the_wifi_is_picked_among_loopback_ethernet_and_tailscale():
    got = pick(link("lo", "127.0.0.1", 8, "UNKNOWN"), link("eth0", "10.0.0.4"), link("wlan0", "192.168.1.50"),
               link("tailscale0", "100.64.0.7", 32, "UNKNOWN"))
    assert got == {"ip": "192.168.1.50", "prefix": 24, "subnet": "192.168.1.0/24", "alias": "wlan0"}


def test_no_wifi_means_no_address_even_with_private_ethernet():
    assert pick(link("eth0", "192.168.1.5")) is None


def test_a_wifi_that_is_down_or_on_a_public_address_is_refused():
    assert pick(link("wlan0", "192.168.1.50", state="DOWN")) is None
    assert pick(link("wlan0", "8.8.8.8")) is None
