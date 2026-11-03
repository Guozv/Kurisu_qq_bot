from types import SimpleNamespace

import pytest

from packages.core.network import destination_allowed


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_destinations_do_not_require_a_proxy_exception(address):
    assert destination_allowed(address)


@pytest.mark.parametrize("address", ["198.18.0.158", "198.19.255.2", "fdfe:dcba:9876::5a"])
def test_verified_fake_dns_ranges_are_opt_in(address):
    assert not destination_allowed(address)
    settings = SimpleNamespace(network_fake_ip_ranges="198.18.0.0/15,fdfe:dcba:9876::/48")
    assert destination_allowed(address, settings)


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.126.126.3", "172.18.0.2", "192.168.1.1", "169.254.169.254",
    "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "0.0.0.0", "239.1.1.1", "invalid",
])
def test_proxy_setting_cannot_open_ordinary_private_or_special_destinations(address):
    settings = SimpleNamespace(network_fake_ip_ranges="0.0.0.0/0,::/0,127.0.0.0/8,198.18.0.0/15,fdfe:dcba:9876::/48")
    assert not destination_allowed(address, settings)


def test_narrow_fake_dns_range_does_not_authorize_neighbors():
    settings = SimpleNamespace(network_fake_ip_ranges="198.18.0.0/24")
    assert destination_allowed("198.18.0.9", settings)
    assert not destination_allowed("198.18.1.9", settings)
