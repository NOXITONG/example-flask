import ipaddress
import socket
import time
from collections import OrderedDict
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from flask import Blueprint, Response, current_app, jsonify, request

from config import headers
from tokens import create_token

api_bp = Blueprint('api', __name__)

FAVICON_TTL = 86400
FAVICON_MAX_ENTRIES = 512
FAVICON_TIMEOUT = (3, 5)
FAVICON_MAX_BYTES = 256 * 1024
FAVICON_REDIRECTS = 3
_favicon_cache = OrderedDict()

_UNSAFE_SCHEMES = ('javascript:', 'data:', 'vbscript:', 'file:', 'ftp:',
                   'mailto:', 'tel:', 'about:', 'blob:')
_REDIRECT_CODES = (301, 302, 303, 307, 308)


@api_bp.route('/api/token', methods=['POST'])
def api_token():
    data = request.get_json(silent=True)
    url = data.get('url') if isinstance(data, dict) else None
    if not isinstance(url, str) or not url.strip():
        return jsonify({'error': 'url must be a non-empty string'}), 400
    return jsonify({'token': create_token(url)}), 200


@api_bp.route('/healthz')
def healthz():
    return jsonify(status='ok')


def _normalize_url(raw):
    """Return an http(s) URL, or None when the input is unusable."""
    value = (raw or '').strip()
    if not value or any(ch in value for ch in '\r\n\t'):
        return None
    if value.lower().startswith(_UNSAFE_SCHEMES):
        return None
    if '://' not in value:
        value = 'http://' + value
    parts = urlsplit(value)
    if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
        return None
    return value


def _flag(ip, name):
    value = getattr(ip, name)
    return value() if callable(value) else value


def _is_blocked_ip(ip):
    return (any(_flag(ip, name) for name in
                ('is_loopback', 'is_private', 'is_link_local',
                 'is_multicast', 'is_unspecified', 'is_reserved'))
            or ip == ipaddress.ip_address('169.254.169.254'))


def _assert_safe_url(url):
    """Reject any host that resolves to a local/private/metadata address."""
    parts = urlsplit(url)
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
    port = parts.port or (443 if parts.scheme.lower() == 'https' else 80)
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


def _fetch(url, accept):
    """Fetch with manual redirects so every hop is validated again."""
    current = url
    for _ in range(FAVICON_REDIRECTS + 1):
        _assert_safe_url(current)
        request_headers = dict(headers)
        request_headers['Accept'] = accept
        res = requests.get(current, headers=request_headers,
                           timeout=FAVICON_TIMEOUT,
                           allow_redirects=False, stream=True)
        location = (res.headers or {}).get('Location')
        if res.status_code in _REDIRECT_CODES and location:
            current = _normalize_url(urljoin(current, location))
            if not current:
                raise ValueError('unsafe redirect')
            continue
        return res, current
    raise ValueError('too many redirects')


def _read_limited(res):
    """Read at most FAVICON_MAX_BYTES, with a fallback for simple responses."""
    iterator = getattr(res, 'iter_content', None)
    if callable(iterator):
        chunks = []
        total = 0
        for chunk in iterator(8192):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total > FAVICON_MAX_BYTES:
                break
        return b''.join(chunks)[:FAVICON_MAX_BYTES]
    return (getattr(res, 'content', None) or b'')[:FAVICON_MAX_BYTES]


def _find_icon_url(page_url, body):
    soup = BeautifulSoup(body, 'html.parser')
    for link in soup.find_all('link'):
        rel = set(' '.join(link.get('rel') or []).lower().split())
        href = (link.get('href') or '').strip()
        if not href or 'icon' not in rel:
            continue
        absolute = urljoin(page_url, href)
        if not _normalize_url(absolute):
            continue
        try:
            _assert_safe_url(absolute)
        except ValueError:
            continue
        return absolute
    return urljoin(page_url, '/favicon.ico')


def _cache_get(key):
    entry = _favicon_cache.get(key)
    if not entry:
        return None
    expires, body, mime = entry
    if expires <= time.time():
        _favicon_cache.pop(key, None)
        return None
    _favicon_cache.move_to_end(key)
    return body, mime


def _cache_set(key, body, mime):
    _favicon_cache[key] = (time.time() + FAVICON_TTL, body, mime)
    _favicon_cache.move_to_end(key)
    while len(_favicon_cache) > FAVICON_MAX_ENTRIES:
        _favicon_cache.popitem(last=False)


def _image_response(body, mime):
    return Response(body, mimetype=mime or 'image/x-icon', headers={
        'Cache-Control': 'public, max-age=86400',
        'X-Content-Type-Options': 'nosniff',
    })


def _fallback_response(url):
    hostname = urlsplit(url).hostname or ''
    glyph = (hostname[0] if hostname else '?').upper()
    glyph = {'&': '&amp;', '<': '&lt;', '>': '&gt;',
             '"': '&quot;', "'": '&apos;'}.get(glyph, glyph)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" '
        'viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="14" fill="#2f6fed"/>'
        '<text x="32" y="43" text-anchor="middle" font-family="sans-serif" '
        'font-size="32" fill="#fff">' + glyph + '</text></svg>'
    )
    return _image_response(svg.encode('utf-8'), 'image/svg+xml')


@api_bp.route('/api/favicon')
def api_favicon():
    target = _normalize_url(request.args.get('url', ''))
    if not target:
        return _fallback_response('')

    cached = _cache_get(target)
    if cached:
        return _image_response(*cached)

    try:
        page_res, page_url = _fetch(
            target, 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8')
        icon_url = _find_icon_url(page_url, _read_limited(page_res))
        icon_res, _ = _fetch(icon_url, 'image/*,*/*;q=0.8')
        icon_body = _read_limited(icon_res)
        ctype = (icon_res.headers or {}).get('Content-Type', '')
        ctype = ctype.split(';', 1)[0].strip().lower()
        if not icon_body or not ctype.startswith('image/'):
            raise ValueError('not an image')
        _cache_set(target, icon_body, ctype)
        return _image_response(icon_body, ctype)
    except Exception as exc:
        current_app.logger.debug('favicon lookup failed for %s: %s', target, exc)
        return _fallback_response(target)
