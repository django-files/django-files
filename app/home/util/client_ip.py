import ipaddress
import logging

from django.conf import settings

log = logging.getLogger("app")


def _parse_trusted_proxies():
    networks = []
    for cidr in getattr(settings, "TRUSTED_PROXIES", []):
        try:
            networks.append(ipaddress.ip_network(cidr.strip(), strict=False))
        except ValueError:
            log.warning("TRUSTED_PROXIES: invalid entry ignored: %r", cidr)
    return networks


TRUSTED_PROXY_NETWORKS = _parse_trusted_proxies()


def _is_trusted(addr) -> bool:
    return any(addr in net for net in TRUSTED_PROXY_NETWORKS)


def trusted_client_ip(remote: str, forwarded_for: str = "") -> str:
    """
    Return the client IP for a connection from ``remote``. X-Forwarded-For is
    only honored when ``remote`` is a configured trusted proxy; it is walked
    right-to-left, skipping trusted hops, and the first untrusted address wins.
    """
    if not TRUSTED_PROXY_NETWORKS:
        return remote
    try:
        remote_addr = ipaddress.ip_address(remote)
    except ValueError:
        return remote
    if not _is_trusted(remote_addr):
        return remote
    candidates = [h.strip() for h in (forwarded_for or "").split(",") if h.strip()]
    for candidate in reversed(candidates):
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not _is_trusted(addr):
            return candidate
    return remote
