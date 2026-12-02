"""Shared SSRF guard for URLs the service fetches on behalf of users.

Used by both the favicon fetcher and the page proxy so every outbound
request passes the same checks: http(s) only, and the hostname must not
resolve to a local, private or cloud-metadata address.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

# Cloud metadata endpoint; built once instead of per-request.
_METADATA_IP = ipaddress.ip_address('169.254.169.254')


def _flag(ip, name):
    value = getattr(ip, name)
    return value() if callable(value) else value


def _is_blocked_ip(ip):
    return (any(_flag(ip, name) for name in
                ('is_loopback', 'is_private', 'is_link_local',
                 'is_multicast', 'is_unspecified', 'is_reserved'))
            or ip == _METADATA_IP)


def assert_safe_url(url):
    """Reject any host that resolves to a local/private/metadata address."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ('http', 'https'):
        raise ValueError('only http/https allowed')
    host = parts.hostname
    if not host:
        raise ValueError('missing hostname')
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked_ip(literal):
            raise ValueError('blocked address')
        return
    port = parts.port or (443 if scheme == 'https' else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError) as exc:
        raise ValueError('dns lookup failed') from exc
    if not infos:
        raise ValueError('no resolved address')
    for info in infos:
        address = info[4][0].split('%', 1)[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise ValueError('invalid address') from exc
        if _is_blocked_ip(ip):
            raise ValueError('blocked address')
