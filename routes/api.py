import time
import threading
from collections import OrderedDict
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

import requests
from flask import Blueprint, Response, current_app, jsonify, request
from lxml import html as lxml_html

from config import headers
import safeurl
from tokens import clear_tokens, create_token

api_bp = Blueprint('api', __name__)

# Reuse the global _session from proxy.py for favicon fetches.
# This avoids duplicate Session/Adapter initialization.
from routes.proxy import _session

FAVICON_TTL = 86400
FAVICON_MAX_ENTRIES = 512
FAVICON_TIMEOUT = (3, 5)
FAVICON_MAX_BYTES = 256 * 1024
FAVICON_REDIRECTS = 3
_favicon_cache = OrderedDict()
_favicon_lock = threading.Lock()

# Simple token-bucket rate limiter for /api/token: 10 requests per minute.
_TOKEN_RATE_LIMIT = 10
_TOKEN_RATE_WINDOW = 60
_token_times = []
_token_lock = threading.Lock()

_UNSAFE_SCHEMES = ('javascript:', 'data:', 'vbscript:', 'file:', 'ftp:',
                   'mailto:', 'tel:', 'about:', 'blob:')
_REDIRECT_CODES = (301, 302, 303, 307, 308)

# Precomputed request headers per fetch kind: _fetch used to copy the
# shared dict and override Accept on every redirect hop.
_PAGE_HEADERS = dict(headers, Accept='text/html,application/xhtml+xml,'
                                   'application/xml;q=0.9,*/*;q=0.8')
_ICON_HEADERS = dict(headers, Accept='image/*,*/*;q=0.8')


@api_bp.route('/api/token', methods=['POST'])
def api_token():
    now = time.time()
    with _token_lock:
        # Filter expired timestamps in-place to avoid allocating a new list.
        write_idx = 0
        for read_idx in range(len(_token_times)):
            if now - _token_times[read_idx] < _TOKEN_RATE_WINDOW:
                _token_times[write_idx] = _token_times[read_idx]
                write_idx += 1
        del _token_times[write_idx:]
        if len(_token_times) >= _TOKEN_RATE_LIMIT:
            return jsonify({'error': 'rate limit exceeded, try again later'}), 429
        _token_times.append(now)

    data = request.get_json(silent=True)
    url = data.get('url') if isinstance(data, dict) else None
    if not isinstance(url, str) or not url.strip():
        return jsonify({'error': 'url must be a non-empty string'}), 400
    return jsonify({'token': create_token(url)}), 200


@api_bp.route('/api/tokens/clear', methods=['POST'])
def api_clear_tokens():
    """Drop every token, e.g. triggered by the navigation page's clear button."""
    return jsonify(cleared=clear_tokens()), 200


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


# Cache urljoin results for redirect hops to avoid re-parsing.
# Redirect destinations are bounded (FAVICON_REDIRECTS per request) but the
# cache keys include arbitrary URLs, so clear it once it grows past a cap.
_urljoin_cache = {}
_URLJOIN_CACHE_MAX = 1000

def _fetch(url, request_headers):
    """Fetch with manual redirects so every hop is validated again."""
    current = url
    # Cache urlsplit result for current URL to avoid re-parsing.
    current_parts = urlsplit(current)
    for _ in range(FAVICON_REDIRECTS + 1):
        safeurl.assert_safe_url(current)
        res = _session.get(current, headers=request_headers,
                           timeout=FAVICON_TIMEOUT,
                           allow_redirects=False, stream=True)
        location = res.headers.get('Location')
        if res.status_code in _REDIRECT_CODES and location:
            res.close()
            # Use cached urljoin result if available.
            joined = _urljoin_cache.get((current, location))
            if joined is None:
                joined = _normalize_url(urljoin(current, location))
                _urljoin_cache[(current, location)] = joined
                if len(_urljoin_cache) > _URLJOIN_CACHE_MAX:
                    _urljoin_cache.clear()
            if not joined:
                raise ValueError('unsafe redirect')
            current = joined
            # Update cached urlsplit result for the new current URL.
            current_parts = urlsplit(current)
            continue
        return res, current
    raise ValueError('too many redirects')


def _read_limited(res):
    """Read at most FAVICON_MAX_BYTES, with a fallback for simple responses."""
    # iter_content is always present on requests.Response, so skip the callable check.
    buffer = bytearray()
    total = 0
    for chunk in res.iter_content(65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > FAVICON_MAX_BYTES:
            break
        buffer += chunk
    return bytes(buffer[:FAVICON_MAX_BYTES])


@lru_cache(maxsize=32)
def _parse_icon_page(body):
    """Parse *body* into an lxml tree, caching at most 32 trees.

    The outer favicon cache already avoids repeat fetches; a cache here only
    helps concurrent first-time lookups of the same page.  ``lru_cache`` keeps
    that benefit while bounding memory (each entry holds up to 256 KB of
    source plus its parse tree) instead of growing without limit.
    """
    return lxml_html.fromstring(body)


def _find_icon_url(page_url, body):
    """Return the first safe absolute icon URL declared by the page."""
    try:
        doc = _parse_icon_page(body)
    except ValueError:
        return urljoin(page_url, '/favicon.ico')
    for link in doc.iter('link'):
        rel = (link.get('rel') or '').lower().split()
        href = (link.get('href') or '').strip()
        if not href or 'icon' not in rel:
            continue
        absolute = urljoin(page_url, href)
        if not _normalize_url(absolute):
            continue
        try:
            safeurl.assert_safe_url(absolute)
        except ValueError:
            continue
        return absolute
    return urljoin(page_url, '/favicon.ico')


def _cache_get(key):
    with _favicon_lock:
        entry = _favicon_cache.get(key)
        if not entry:
            return None
        expires, body, mime = entry
        now = time.time()
        if expires <= now:
            _favicon_cache.pop(key, None)
            return None
        _favicon_cache.move_to_end(key)
        return body, mime


def _cache_set(key, body, mime):
    with _favicon_lock:
        # OrderedDict.__setitem__ already appends at the end, so no
        # move_to_end is needed here (unlike _cache_get's LRU touch).
        _favicon_cache[key] = (time.time() + FAVICON_TTL, body, mime)
        while len(_favicon_cache) > FAVICON_MAX_ENTRIES:
            _favicon_cache.popitem(last=False)

# Pre-normalize URL for favicon cache key to avoid duplicate entries.
def _normalize_favicon_key(url):
    """Normalize URL for favicon cache key: strip query params that don't affect the icon."""
    if not url:
        return url
    parts = urlsplit(url)
    # Keep only scheme, netloc, and path for the cache key.
    return f'{parts.scheme}://{parts.netloc}{parts.path}'


def _image_response(body, mime):
    return Response(body, mimetype=mime or 'image/x-icon', headers={
        'Cache-Control': 'public, max-age=86400',
        'X-Content-Type-Options': 'nosniff',
    })


_FALLBACK_SVG_CACHE = {}


# Precompute the fallback SVG template to avoid string concatenation on each call.
_FALLBACK_SVG_TEMPLATE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" '
    'viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#2f6fed"/>'
    '<text x="32" y="43" text-anchor="middle" font-family="sans-serif" '
    'font-size="32" fill="#fff">{glyph}</text></svg>'
)

def _fallback_response(url):
    hostname = urlsplit(url).hostname or ''
    glyph = (hostname[0] if hostname else '?').upper()
    glyph = {'&': '&amp;', '<': '&lt;', '>': '&gt;',
             '"': '&quot;', "'": '&apos;'}.get(glyph, glyph)
    svg = _FALLBACK_SVG_CACHE.get(glyph)
    if svg is None:
        # The glyph set is tiny and the SVG is a pure function of it,
        # so cache the encoded bytes per glyph instead of rebuilding.
        svg = (_FALLBACK_SVG_TEMPLATE.format(glyph=glyph)).encode('utf-8')
        _FALLBACK_SVG_CACHE[glyph] = svg
    return _image_response(svg, 'image/svg+xml')


@api_bp.route('/api/favicon')
def api_favicon():
    target = _normalize_url(request.args.get('url', ''))
    if not target:
        return _fallback_response('')

    # Use normalized URL (scheme+netloc+path) as cache key.
    cache_key = _normalize_favicon_key(target)
    cached = _cache_get(cache_key)
    if cached:
        return _image_response(*cached)

    try:
        page_res, page_url = _fetch(target, _PAGE_HEADERS)
        try:
            page_body = _read_limited(page_res)
        finally:
            page_res.close()
        icon_url = _find_icon_url(page_url, page_body)

        icon_res, _ = _fetch(icon_url, _ICON_HEADERS)
        try:
            icon_body = _read_limited(icon_res)
        finally:
            icon_res.close()
        ctype = (icon_res.headers or {}).get('Content-Type', '')
        ctype = ctype.split(';', 1)[0].strip().lower()
        if not icon_body or not ctype.startswith('image/'):
            raise ValueError('not an image')
        # Store under the same normalized key used by _cache_get above;
        # otherwise query-bearing URLs never hit the cache.
        _cache_set(cache_key, icon_body, ctype)
        return _image_response(icon_body, ctype)
    except Exception as exc:
        current_app.logger.debug('favicon lookup failed for %s: %s', target, exc)
        return _fallback_response(target)
