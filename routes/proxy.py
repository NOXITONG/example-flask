import re
import threading
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from flask import Blueprint, Response, current_app, request, stream_with_context
from lxml import html as lxml_html

from config import REQUEST_TIMEOUT, headers
from errors import render_error
import safeurl
from tokens import create_tokens, resolve_token

proxy_bp = Blueprint('proxy', __name__)

# One process-wide Session. The toolbox is single-user, so there is no
# cross-user cookie leak to guard against; keeping a single Session lets
# upstream Set-Cookie headers (login sessions) persist across requests.
# All requests still share one connection pool via the adapter.
_shared_adapter = requests.adapters.HTTPAdapter(
    pool_connections=20, pool_maxsize=20)
_shared_session = None
_session_lock = threading.Lock()


def _get_session():
    """Return the shared Session, creating it once on first use."""
    global _shared_session
    if _shared_session is None:
        with _session_lock:
            if _shared_session is None:
                session = requests.Session()
                session.mount('http://', _shared_adapter)
                session.mount('https://', _shared_adapter)
                _shared_session = session
    return _shared_session

CSS_RULE_RE = re.compile(
    r'@import\s+(?:url\()?["\'](?P<import_url>.*?)["\']\)?'
    r'|url\(\s*(?P<quote>["\']?)(?P<url_url>.*?)(?P=quote)\s*\)',
    re.IGNORECASE | re.DOTALL)
DOCTYPE_RE = re.compile(rb'<\s*!doctype\b', re.IGNORECASE)
NO_CACHE_RE = re.compile(r'\b(?:no-cache|no-store)\b', re.IGNORECASE)
META_REFRESH_RE = re.compile(
    r'^(\s*\d+\s*;\s*url\s*=\s*)(?P<quote>["\']?)(?P<url>.*?)(?P=quote)\s*$',
    re.IGNORECASE)
HTML_TYPES = ('text/html', 'application/xhtml+xml')
MAX_HTML_BYTES = 5 * 1024 * 1024  # 5 MB cap on proxied HTML pages
MAX_BINARY_BYTES = 10 * 1024 * 1024  # 10 MB cap on non-HTML responses
_PROXY_REDIRECTS = 5  # max redirect hops followed by the page proxy
_REDIRECT_CODES = (301, 302, 303, 307, 308)

NOX_COOKIE = 'nox_upstream'
NOX_COOKIE_MAX_AGE = 86400
NOX_TOKEN_HEADER = 'X-Nox-Upstream-Token'
LEGACY_AES_PREFIX = 'U2FsdGVkX1'
LEGACY_LINK_MESSAGE = '这是旧版加密链接，已无法使用，请从工具箱重新打开该链接'


# Cache urlsplit results for absolute URLs to avoid re-parsing.
# Simple LRU: when cache grows beyond 1000 entries, clear it.
_urlsplit_cache = {}
_URLSPLIT_CACHE_MAX = 1000

def _absolute_url(value, base_url, scheme):
    """Resolve *value* against *base_url* and return an absolute http(s) URL.

    Returns None for links that must be left alone (fragments, mailto:,
    javascript:, data:, tel:, or anything that does not resolve to http/https).
    """
    value = value.strip()
    if not value or value.startswith('#'):
        return None
    if value.lower().startswith(('mailto:', 'javascript:', 'data:', 'tel:')):
        return None
    if value.startswith('//'):
        value = f'{scheme}:{value}'
    # Already-absolute http(s) URLs pass through urljoin unchanged, so
    # return them directly and skip the parse entirely.
    if value.startswith('http://') or value.startswith('https://'):
        # Cache urlsplit result for reuse in other functions.
        cached = _urlsplit_cache.get(value)
        if cached is None:
            cached = urlsplit(value)
            _urlsplit_cache[value] = cached
            # Simple LRU: clear cache when it grows too large.
            if len(_urlsplit_cache) > _URLSPLIT_CACHE_MAX:
                _urlsplit_cache.clear()
        return value if cached.scheme in ('http', 'https') else None
    absolute = urljoin(base_url, value)
    if urlsplit(absolute).scheme not in ('http', 'https'):
        return None
    return absolute


def _cache_control(normalized_type, upstream):
    """Respect an upstream no-cache/no-store, otherwise set our own policy."""
    # Case-insensitive check for no-cache/no-store tokens.
    if upstream:
        tokens = [t.strip().lower() for t in upstream.split(',')]
        if 'no-cache' in tokens or 'no-store' in tokens:
            return upstream
    if normalized_type in HTML_TYPES:
        return 'private, max-age=60'
    return 'public, max-age=3600'


def _css_match_url(match):
    """Return the raw URL value of a combined CSS rule match, if any."""
    import_url = match.group('import_url')
    if import_url is not None:
        return import_url
    return match.group('url_url')


def _collect_css_match(match, base_url, scheme, resolved):
    """First pass: collect URLs without changing the CSS text.

    One alternation regex covers both url(...) and @import, so a stylesheet
    is scanned once instead of four times.  The resolved absolute URL is
    remembered so the rewrite pass never re-resolves the same value.
    """
    value = _css_match_url(match)
    if value:
        value = value.strip()
        absolute = _absolute_url(value, base_url, scheme)
        resolved[value] = absolute
    return match.group(0)


def _rewrite_css_match(match, base_url, scheme, token_map, resolved):
    """Second pass: replace url(...) and @import values via the token map."""
    raw = match.group(0)
    value = _css_match_url(match)
    if not value:
        return raw
    value = value.strip()
    absolute = resolved.get(value)
    if absolute is None:
        return raw
    if match.group('import_url') is not None:
        quote_char = '"' if '"' in raw[:20] else "'"
        return f'@import {quote_char}/url?t={token_map[absolute]}{quote_char}'
    quote_char = match.group('quote') or ''
    return f'url({quote_char}/url?t={token_map[absolute]}{quote_char})'


# A data: URL may carry commas in its payload (e.g. base64), so a plain
# split(',') would cut one candidate in two.  Match candidates instead:
# the URL is one whitespace-free token, except data: URLs which may include
# commas; descriptors are the following tokens up to the next separator.
_SRCSET_CANDIDATE_RE = re.compile(
    r'[ \t\r\n,]*(?P<url>data:[^\s]*|[^,\s]+)'
    r'(?P<descriptor>(?:[ \t\r\n]+[^,\s]+)*)',
    re.IGNORECASE)


def _srcset_candidates(value):
    """Yield (url, descriptor, original candidate) for each srcset entry."""
    for match in _SRCSET_CANDIDATE_RE.finditer(value):
        url = match.group('url')
        descriptor = match.group('descriptor').strip()
        yield url, descriptor, url + (' ' + descriptor if descriptor else '')


def _parse_html(content):
    """Parse upstream bytes, drop <base> tags and report the real doctype.

    lxml synthesizes an HTML 4 doctype for documents that had none, so only
    pass a doctype through to serialization when the upstream bytes had one.
    """
    doc = lxml_html.document_fromstring(content)
    doctype = (doc.getroottree().docinfo.doctype
               if DOCTYPE_RE.search(content[:1024]) else '')
    for base_tag in doc.iter('base'):
        base_tag.drop_tree()
    return doc, doctype


def _collect_html_urls(doc, base_url, scheme, collected,
                       link_targets, srcset_targets, meta_targets):
    """First pass: resolve every URL once and remember where it belongs."""
    for element in doc.iter('*'):
        # ES module scripts resolve their internal relative imports
        # (import("./chunk.js")) against their own URL, so rewriting src
        # breaks the whole module graph and client-side rendering (e.g.
        # GitHub's Mermaid diagrams) never runs. Root-relative script
        # srcs still reach the SPA catch-all via the cookie; absolute
        # ones load straight from upstream.
        if element.tag == 'script':
            continue
        # A meta refresh redirects the browser itself: if left alone it
        # exposes the upstream address and bypasses the proxy entirely.
        if element.tag == 'meta' and \
                (element.get('http-equiv') or '').strip().lower() == 'refresh':
            match = META_REFRESH_RE.match(element.get('content') or '')
            if match:
                absolute = _absolute_url(match.group('url').strip(),
                                         base_url, scheme)
                if absolute is not None:
                    collected.append(absolute)
                    meta_targets.append((element, match.group(1),
                                         match.group('quote'), absolute))
        # Fetch all relevant attributes in one pass. data/poster only
        # count as URLs on <object>/<video>, never on arbitrary elements.
        href = element.get('href')
        src = element.get('src')
        action = element.get('action')
        srcset = element.get('srcset')
        data = element.get('data') if element.tag == 'object' else None
        poster = element.get('poster') if element.tag == 'video' else None
        if not (href or src or action or srcset or data or poster):
            continue
        for attr, value in (('href', href), ('src', src), ('action', action),
                            ('data', data), ('poster', poster)):
            if not value:
                continue
            absolute = _absolute_url(value, base_url, scheme)
            if absolute is not None:
                collected.append(absolute)
                link_targets.append((element, attr, absolute))

        if not srcset:
            continue
        entries = []
        for url_part, descriptor, candidate in _srcset_candidates(srcset):
            # data: URLs (lazy-load placeholders) must survive verbatim;
            # None means "leave the candidate untouched" in the rewrite pass.
            if url_part.lower().startswith('data:'):
                entries.append((None, descriptor, candidate))
                continue
            absolute = _absolute_url(url_part, base_url, scheme)
            if absolute is not None:
                collected.append(absolute)
            entries.append((absolute, descriptor, candidate))
        srcset_targets.append((element, entries))


def _rewrite_html_urls(link_targets, srcset_targets, token_map, meta_targets):
    """Second pass: apply replacements using the pre-built token map."""
    for element, attr, absolute in link_targets:
        element.set(attr, '/url?t=' + token_map[absolute])

    for element, entries in srcset_targets:
        candidates = []
        for absolute, descriptor, candidate in entries:
            if absolute is None:
                candidates.append(candidate)
            else:
                candidates.append('/url?t=' + token_map[absolute]
                                  + (' ' + descriptor if descriptor else ''))
        element.set('srcset', ', '.join(candidates))

    for element, prefix, quote, absolute in meta_targets:
        element.set('content',
                    f'{prefix}{quote}/url?t={token_map[absolute]}{quote}')


def _read_capped(res, max_bytes):
    """Buffer at most *max_bytes* of a streamed response.

    Returns the bytes, or None when the upstream body exceeds the cap so
    the caller can reject before anything is sent to the client.  The
    response is always closed in a finally block — including when the
    stream raises — so the pooled connection is released on every path.
    """
    # bytearray.append is cheaper than a list of chunk objects followed by
    # b''.join for the multi-MB pages this cap allows.
    buffer = bytearray()
    total = 0
    try:
        for chunk in res.iter_content(65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                return None
            buffer += chunk
        return bytes(buffer)
    finally:
        res.close()


def _declared_length(res, cap):
    """Classify a binary response's declared Content-Length.

    Returns True when a declared length fits the cap (streamable as-is),
    False when a declared length exceeds it (must reject before reading),
    and None when no usable Content-Length exists (must buffer while capping).
    """
    raw = res.headers.get('Content-Length')
    if not raw or not raw.isdigit():
        return None
    return int(raw) <= cap


def _stream_binary(res, content_type, cache_control, status_code=200):
    """Pass the upstream body through to the client as it arrives.

    Only used when the upstream declared a Content-Length within the cap,
    so the response is never truncated by a size limit.  The gzip hook skips
    streamed responses, which is fine for binary payloads.
    """

    def generate():
        try:
            for chunk in res.iter_content(65536):
                if chunk:
                    yield chunk
        finally:
            res.close()

    return Response(stream_with_context(generate()),
                    content_type=content_type,
                    status=status_code,
                    headers={"Cache-Control": cache_control,
                             "X-Content-Type-Options": "nosniff"})


def _fetch_safe(url, request_headers, timeout, method='GET', data=None):
    """Fetch with manual redirects so every hop is revalidated against SSRF.

    requests' default ``allow_redirects=True`` would follow a 302 straight
    into an internal address after validating only the original target.  Each
    hop is checked here instead, and the validated final URL is returned
    separately: ``res.url`` may point at an internal redirect target and
    must never be used as the base for rewritten links.

    POST bodies follow browser redirect semantics: 301/302/303 switch to a
    bodyless GET, while 307/308 repeat the POST with the same body.
    """
    current = url
    cur_method = method
    cur_data = data
    for _ in range(_PROXY_REDIRECTS + 1):
        safeurl.assert_safe_url(current)
        if cur_method == 'POST':
            res = _get_session().post(url=current, headers=request_headers,
                                      timeout=timeout, data=cur_data,
                                      allow_redirects=False, stream=True)
        else:
            res = _get_session().get(url=current, headers=request_headers,
                                     timeout=timeout, allow_redirects=False,
                                     stream=True)
        location = res.headers.get('Location')
        if res.status_code in _REDIRECT_CODES and location:
            res.close()
            current = urljoin(current, location)
            if res.status_code in (301, 302, 303):
                cur_method = 'GET'
                cur_data = None
                # Copy first: request_headers may be the module-level dict.
                request_headers = dict(request_headers)
                request_headers.pop('Content-Type', None)
            continue
        return res, current
    raise ValueError('too many redirects')


# Browser request headers that an upstream Next.js app needs in order to
# answer with RSC/Server-Action data instead of a full HTML document. Only
# this allowlist (plus Next.js's own Next-*/X-Nextjs-* families) is forwarded;
# cookies, Authorization and hop-by-hop headers never leave the client.
_FORWARD_HEADER_NAMES = frozenset({
    'accept', 'accept-language',
    'rsc', 'next-action', 'next-router-state-tree', 'next-router-prefetch',
    'next-url', 'x-nextjs-data', 'x-nextjs-href', 'x-nextjs-page',
})


def _upstream_headers(content_type=None):
    """Build outbound headers from our defaults plus the safe request headers.

    Next.js client navigation and Server Actions are keyed off request headers
    such as ``RSC`` and ``Next-Action``. Dropping them makes the upstream reply
    with a whole HTML page, which the SPA then parses as an action result and
    crashes (e.g. ``Cannot read properties of undefined (reading 'chapter')``).
    """
    result = dict(headers)
    for key, value in request.headers.items():
        lower = key.lower()
        if (lower in _FORWARD_HEADER_NAMES
                or lower.startswith('next-')
                or lower.startswith('x-nextjs-')):
            result[key] = value
    if content_type:
        result['Content-Type'] = content_type
    return result


def fetch_and_rewrite(target_url, token=None, method='GET', body=None,
                      content_type=None):
    """Fetch *target_url* and return it with the proxy's rewriting policy.

    Shared by ``/url`` and the SPA asset catch-all so CSS, HTML and binary
    responses are handled identically on both paths.  POST requests carry
    the client's body and Content-Type upstream.
    """
    try:
        safeurl.assert_safe_url(target_url)
    except ValueError as exc:
        current_app.logger.warning('blocked unsafe proxy target %s: %s',
                                  target_url, exc)
        return render_error('目标地址不允许访问', 403)

    request_headers = _upstream_headers(
        content_type if method == 'POST' else None)

    try:
        res, final_url = _fetch_safe(target_url, request_headers,
                                     REQUEST_TIMEOUT, method=method, data=body)
    except ValueError as exc:
        current_app.logger.warning('blocked unsafe proxy redirect %s: %s',
                                  target_url, exc)
        return render_error('目标地址不允许访问', 403)
    except requests.exceptions.Timeout:
        return render_error('目标站点响应超时，请稍后重试', 504)
    except requests.exceptions.RequestException:
        current_app.logger.exception('proxy fetch failed: %s', target_url)
        return render_error('无法访问目标站点', 502)

    content_type = res.headers.get("Content-Type", "")
    normalized_type = content_type.lower().split(';', 1)[0].strip()
    cache_control = _cache_control(normalized_type,
                                   res.headers.get('Cache-Control'))
    status_code = res.status_code
    # Error responses must keep their real status so clients (e.g. a Next.js
    # SPA) can handle them, and must never be cached as a success.
    if status_code >= 400:
        cache_control = 'no-store'

    # Non-HTML resources must keep their real content type and exact bytes;
    # CSS is the one exception where embedded url(...) references need rewriting.
    if normalized_type not in HTML_TYPES:
        if normalized_type == 'text/css':
            try:
                body = _read_capped(res, MAX_BINARY_BYTES)
            except requests.exceptions.RequestException:
                current_app.logger.exception('proxy css stream failed: %s',
                                             target_url)
                return render_error('无法访问目标站点', 502)
            if body is None:
                return render_error('目标资源过大，无法代理', 502)
            try:
                css_text = body.decode(res.encoding or "utf-8",
                                       errors="replace")
                base_url = final_url
                # Cache urlsplit result for base_url.
                base_parts = urlsplit(base_url)
                scheme = base_parts.scheme
                resolved = {}
                # finditer collects URLs without re.sub rebuilding the
                # unchanged stylesheet text a second time; the resolved
                # values are reused by the rewrite pass below.
                for match in CSS_RULE_RE.finditer(css_text):
                    _collect_css_match(match, base_url, scheme, resolved)
                # Dedupe before minting, matching the HTML path, so repeated
                # urls(...) in one stylesheet don't cost extra lookups.
                collected = list(dict.fromkeys(
                    v for v in resolved.values() if v is not None))
                token_map = dict(zip(collected, create_tokens(collected)))
                css_text = CSS_RULE_RE.sub(
                    lambda m: _rewrite_css_match(m, base_url, scheme,
                                                  token_map, resolved),
                    css_text,
                )
            except Exception:
                current_app.logger.exception('proxy css render failed: %s',
                                             target_url)
                return render_error('页面处理失败', 500)
            return Response(css_text, mimetype="text/css",
                            status=status_code,
                            headers={"Cache-Control": cache_control,
                                     "X-Content-Type-Options": "nosniff"})
        declared = _declared_length(res, MAX_BINARY_BYTES)
        if declared is True:
            return _stream_binary(res, content_type, cache_control, status_code)
        if declared is False:
            res.close()
            return render_error('目标资源过大，无法代理', 502)
        try:
            body = _read_capped(res, MAX_BINARY_BYTES)
        except requests.exceptions.RequestException:
            current_app.logger.exception('proxy binary stream failed: %s',
                                         target_url)
            return render_error('无法访问目标站点', 502)
        if body is None:
            return render_error('目标资源过大，无法代理', 502)
        return Response(body, content_type=content_type,
                        status=status_code,
                        headers={"Cache-Control": cache_control,
                                 "X-Content-Type-Options": "nosniff"})

    try:
        body = _read_capped(res, MAX_HTML_BYTES)
    except requests.exceptions.RequestException:
        current_app.logger.exception('proxy html stream failed: %s', target_url)
        return render_error('无法访问目标站点', 502)
    if body is None:
        return render_error('目标页面过大，无法代理', 502)
    try:
        doc, doctype = _parse_html(body)
        # Cache urlsplit result for the validated final URL.
        final_parts = urlsplit(final_url)
        scheme = final_parts.scheme

        # One lock, one possible store write for the whole page.
        collected = []
        link_targets = []
        srcset_targets = []
        meta_targets = []
        _collect_html_urls(doc, final_url, scheme, collected,
                           link_targets, srcset_targets, meta_targets)
        # Dedupe before minting: repeated URLs (common on real pages)
        # would otherwise cost a reverse-index lookup per duplicate.
        unique_collected = list(dict.fromkeys(collected))
        token_map = dict(zip(unique_collected, create_tokens(unique_collected)))

        # Second pass: apply the replacements using the pre-built mapping.
        _rewrite_html_urls(link_targets, srcset_targets, token_map,
                           meta_targets)
        serialize_kwargs = {'encoding': 'unicode', 'method': 'html'}
        if doctype:
            serialize_kwargs['doctype'] = doctype
        body = lxml_html.tostring(doc, **serialize_kwargs)
    except Exception:
        current_app.logger.exception('proxy render failed: %s', target_url)
        return render_error('页面处理失败', 500)

    response = Response(body, mimetype="text/html",
                        status=status_code,
                        headers={"Content-Type": "text/html; charset=utf-8",
                                 "Cache-Control": cache_control,
                                 "X-Content-Type-Options": "nosniff"})
    if token:
        # Give JS-initiated subresources a way to identify the current
        # upstream without depending on the Referer header alone.
        response.set_cookie(NOX_COOKIE, token, max_age=NOX_COOKIE_MAX_AGE,
                            path='/', samesite='Lax', httponly=True)
    return response


@proxy_bp.route('/url', methods=['GET', 'POST'])
def url():
    # Old-format links carried the payload in ?url=... (AES) or ?cmd=...;
    # tokens now live in ?t=. Never try to decrypt or execute those.
    if request.args.get('url', '').startswith(LEGACY_AES_PREFIX):
        return render_error(LEGACY_LINK_MESSAGE, 400)
    if 'cmd' in request.args:
        return render_error(LEGACY_LINK_MESSAGE, 400)

    t = request.args.get("t")
    target = resolve_token(t) if t else None
    if target is None:
        return render_error('链接无效或已过期', 400)

    if '://' not in target:
        target = f'http://{target}'
    # GET forms put their fields in the query string; forward them upstream.
    # ``t`` is the proxy's token parameter, not an upstream query parameter.
    query = '&'.join(
        part for part in request.query_string.decode('latin-1').split('&')
        if part.split('=', 1)[0] != 't'
    )
    if query:
        target = f'{target}{"&" if "?" in target else "?"}{query}'

    if request.method == 'POST':
        return fetch_and_rewrite(target, token=t, method='POST',
                                 body=request.get_data(),
                                 content_type=request.headers.get('Content-Type'))
    return fetch_and_rewrite(target, token=t)


def _token_from_referer(referer):
    """Extract a proxy token from a (possibly relative) Referer value."""
    if not referer or 't=' not in referer:
        return None
    return parse_qs(urlsplit(referer).query).get('t', [None])[0]


def _asset_token_candidates():
    """Token sources for JS-initiated subresources, strongest signal first.

    A same-origin request carries its own ``?t=`` in the Referer, so that is
    the most specific signal and is checked before the global cookie: the
    cookie is shared by every proxied tab and would otherwise send resources
    to the wrong upstream when several sites are open at once.  If the
    Referer is missing, the cookie (or a header/query token) still applies.
    All of them point at an existing token; no global "current upstream" is
    needed (that would race between users).
    """
    # Direct tuple construction is already efficient; no need for further
    # optimization here. The tuple is small (4 elements) and short-lived.
    return (
        _token_from_referer(request.headers.get('Referer')),
        request.headers.get(NOX_TOKEN_HEADER),
        request.cookies.get(NOX_COOKIE),
        request.args.get('t'),
    )


@proxy_bp.route('/<path:asset_path>', methods=['GET', 'POST'])
def asset(asset_path):
    """Proxy root-relative SPA subresources that JS loads directly.

    Inline scripts, RSC payloads and chunk loaders call /_next/* and /api/v1/*
    on our origin; those requests never pass through the HTML/CSS rewriting
    step, so route them back to the upstream identified by our own routes.
    Exact blueprint and static routes (e.g. /url, /cmd, /api/token,
    /api/favicon, /healthz) win over this catch-all in Werkzeug, so only the
    rewritten /url endpoint needs an explicit loop guard.  In particular,
    unknown /api/* paths are SPA calls and must reach the upstream.
    """
    if asset_path == 'url' or asset_path.startswith('url/'):
        return render_error('页面不存在', 404)

    token = None
    target = None
    for candidate in _asset_token_candidates():
        resolved = resolve_token(candidate) if candidate else None
        if resolved is not None:
            token, target = candidate, resolved
            break
    if target is None:
        return render_error('页面不存在', 404)

    # Map against the upstream origin only: observed URLs are root-relative.
    if '://' not in target:
        target = f'http://{target}'
    parts = urlsplit(target)
    upstream = f'{parts.scheme}://{parts.netloc}/{asset_path}'
    # ``t`` is the proxy's token parameter, not an upstream query parameter.
    # Drop it so a token carried in the query string is never leaked upstream.
    query = '&'.join(
        part for part in request.query_string.decode('latin-1').split('&')
        if part.split('=', 1)[0] != 't'
    )
    if query:
        upstream = f'{upstream}?{query}'
    if request.method == 'POST':
        return fetch_and_rewrite(upstream, token=token, method='POST',
                                 body=request.get_data(),
                                 content_type=request.headers.get('Content-Type'))
    return fetch_and_rewrite(upstream, token=token)
