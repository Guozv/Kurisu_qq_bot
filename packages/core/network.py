"""Public destinations plus an explicitly configured transparent-proxy DNS space."""
import ipaddress

PROXY_SPACES = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("fdfe:dcba:9876::/48"))


def destination_allowed(address, settings=None):
    try:
        ip = ipaddress.ip_address(address)
    except (ValueError, TypeError):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_global and not ip.is_multicast and not ip.is_unspecified:
        return True
    configured = getattr(settings, "network_fake_ip_ranges", "")
    if not isinstance(configured, str) or len(configured) > 256:
        return False
    for value in configured.split(","):
        try:
            network = ipaddress.ip_network(value.strip(), strict=False)
        except ValueError:
            continue
        # This setting cannot authorize ordinary private networks or loopback.
        approved = any(network.version == space.version and network.subnet_of(space) for space in PROXY_SPACES)
        if approved and network.version == ip.version and ip in network:
            return True
    return False
