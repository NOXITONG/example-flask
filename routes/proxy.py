import re
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from flask import Blueprint, Response, current_app, request
from lxml import html as lxml_html

from config import REQUEST_TIMEOUT, headers
from errors import render_error
import safeurl
from tokens import create_tokens, resolve_token

proxy_bp = Blueprint('proxy', __name__)

# One session shared by all threads: reuses TCP/TLS connections to the same
# upstream instead of paying a fresh handshake for every proxied page.
_session = requests.Session()
_adapter = requests.adapters.HTTPAdapter(
    pool_connections=20, pool_maxsize=20)
_session.mount('http://', _adapter)
_session.mount('https://', _adapter)

CSS_URL_RE = re.compile(r'url\(\s*(["\']?)(.*?)\1\s*\)', re.IGNORECASE | re.DOTALL)
CSS_IMPORT_RE = re.compile(
    r'@import\s+(?:url\()?["\'](.*?)["\']\)?', re.IGNORECASE)
DOCTYPE_RE = re.compile(rb'<\s*!doctype\b', re.IGNORECASE)
NO_CACHE_RE = re.compile(r'\b(?:no-cache|no-store)\b', re.IGNORECASE)
HTML_TYPES = ('text/html', 'application/xhtml+xml')
LINK_ATTRS = ('href', 'src', 'action')
MAX_HTML_BYTES = 5 * 1024 * 1024  # 5 MB cap on proxied HTML pages
MAX_BINARY_BYTES = 10 * 1024 * 1024  # 10 MB cap on non-HTML responses

NOX_COOKIE = 'nox_upstream'
NOX_COOKIE_MAX_AGE = 86400
NOX_TOKEN_HEADER = 'X-Nox-Upstream-Token'
LEGACY_AES_PREFIX = 'U2FsdGVkX1'
LEGACY_LINK_MESSAGE = '这是旧版加密链接，已无法使用，请从工具箱重新打开该链接'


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
    absolute = urljoin(base_url, value)
    if urlsplit(absolute).scheme not in ('http', 'https'):
        return None
    return absolute


def _cache_control(normalized_type, upstream):
    """Respect an upstream no-cache/no-store, otherwise set our own policy."""
    if upstream and NO_CACHE_RE.search(upstream):
        return upstream
    if normalized_type in HTML_TYPES:
        return 'private, max-age=60'
    return 'public, max-age=3600'


def _token_map(urls):
    """Mint (or reuse) tokens for a whole batch in one store write."""
    return dict(zip(urls, create_tokens(urls)))


def _css_absolute(match, base_url, scheme):
    value = match.group(2).strip()
    return _absolute_url(value, base_url, scheme) if value else None


def _collect_css_url(match, base_url, scheme, collected):
    """First pass: collect URLs without changing the CSS text."""
    absolute = _css_absolute(match, base_url, scheme)
    if absolute is not None:
        collected.append(absolute)
    return match.group(0)


def _collect_css_import(match, base_url, scheme, collected):
    """Collect @import target URLs."""
    value = match.group(1).strip()
    absolute = _absolute_url(value, base_url, scheme) if value else None
    if absolute is not None:
        collected.append(absolute)
    return match.group(0)


def _rewrite_css_url(match, base_url, scheme, token_map):
    """Second pass: replace url(...) values using the pre-built token map."""
    raw = match.group(0)
    absolute = _css_absolute(match, base_url, scheme)
    if absolute is None:
        return raw
    quote_char = match.group(1)
    return f'url({quote_char}/url?t={token_map[absolute]}{quote_char})'


def _rewrite_css_import(match, base_url, scheme, token_map):
    """Replace @import "..." with a proxied URL."""
    raw = match.group(0)
    value = match.group(1).strip()
    absolute = _absolute_url(value, base_url, scheme) if value else None
    if absolute is None:
        return raw
    quote_char = '"' if '"' in raw[:20] else "'"
    return f'@import {quote_char}/url?t={token_map[absolute]}{quote_char}'


def _srcset_candidates(value):
    """Yield (url, descriptor, original candidate) for each srcset entry."""
    for candidate in value.split(','):
        candidate = candidate.strip()
        if not candidate:
            continue
        parts = candidate.split()
        yield parts[0], ' '.join(parts[1:]), candidate


def _parse_html(content):
    """Parse upstream bytes, drop <base> tags and report the real doctype.

    lxml synthesizes an HTML 4 doctype for documents that had none, so only
    pass a doctype through to serialization when the upstream bytes had one.
    """
    doc = lxml_html.document_fromstring(content)
    doctype = (doc.getroottree().docinfo.doctype
               if DOCTYPE_RE.search(content[:1024]) else '')
    for base_tag in doc.xpath('//base'):
        base_tag.drop_tree()
    return doc, doctype


def _collect_html_urls(doc, base_url, scheme, collected,
                       link_targets, srcset_targets):
    """First pass: resolve every URL once and remember where it belongs."""
    for element in doc.iter('*'):
        for attr in LINK_ATTRS:
            value = element.get(attr)
            if not value:
                continue
            absolute = _absolute_url(value, base_url, scheme)
            if absolute is not None:
                collected.append(absolute)
                link_targets.append((element, attr, absolute))

        srcset = element.get('srcset')
        if not srcset:
            continue
        entries = []
        for url_part, descriptor, candidate in _srcset_candidates(srcset):
            absolute = _absolute_url(url_part, base_url, scheme)
            if absolute is not None:
                collected.append(absolute)
            entries.append((absolute, descriptor, candidate))
        srcset_targets.append((element, entries))


def _rewrite_html_urls(link_targets, srcset_targets, token_map):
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


def fetch_and_rewrite(target_url, token=None):
    """Fetch *target_url* and return it with the proxy's rewriting policy.

    Shared by ``/url`` and the SPA asset catch-all so CSS, HTML and binary
    responses are handled identically on both paths.
    """
    try:
        safeurl.assert_safe_url(target_url)
    except ValueError as exc:
        current_app.logger.warning('blocked unsafe proxy target %s: %s',
                                  target_url, exc)
        return render_error('目标地址不允许访问', 403)

    try:
        res = _session.get(url=target_url, headers=headers,
                           timeout=REQUEST_TIMEOUT)
    except requests.exceptions.Timeout:
        return render_error('目标站点响应超时，请稍后重试', 504)
    except requests.exceptions.RequestException:
        current_app.logger.exception('proxy fetch failed: %s', target_url)
        return render_error('无法访问目标站点', 502)

    content_type = res.headers.get("Content-Type", "")
    normalized_type = content_type.lower().split(';', 1)[0].strip()
    cache_control = _cache_control(normalized_type,
                                   res.headers.get('Cache-Control'))

    # Non-HTML resources must keep their real content type and exact bytes;
    # CSS is the one exception where embedded url(...) references need rewriting.
    if normalized_type not in HTML_TYPES:
        if normalized_type == 'text/css':
            try:
                if len(res.content) > MAX_BINARY_BYTES:
                    return render_error('目标资源过大，无法代理', 502)
                css_text = res.content.decode(res.encoding or "utf-8", errors="replace")
                base_url = res.url
                scheme = urlsplit(base_url).scheme
                collected = []
                CSS_URL_RE.sub(
                    lambda m: _collect_css_url(m, base_url, scheme, collected),
                    css_text,
                )
                CSS_IMPORT_RE.sub(
                    lambda m: _collect_css_import(m, base_url, scheme, collected),
                    css_text,
                )
                token_map = _token_map(collected)
                css_text = CSS_URL_RE.sub(
                    lambda m: _rewrite_css_url(m, base_url, scheme, token_map),
                    css_text,
                )
                css_text = CSS_IMPORT_RE.sub(
                    lambda m: _rewrite_css_import(m, base_url, scheme, token_map),
                    css_text,
                )
            except Exception:
                current_app.logger.exception('proxy css render failed: %s',
                                             target_url)
                return render_error('页面处理失败', 500)
            return Response(css_text, mimetype="text/css",
                            headers={"Cache-Control": cache_control,
                                     "X-Content-Type-Options": "nosniff"})
        if len(res.content) > MAX_BINARY_BYTES:
            return render_error('目标资源过大，无法代理', 502)
        return Response(res.content, content_type=content_type,
                        headers={"Cache-Control": cache_control,
                                 "X-Content-Type-Options": "nosniff"})

    try:
        if len(res.content) > MAX_HTML_BYTES:
            return render_error('目标页面过大，无法代理', 502)
        doc, doctype = _parse_html(res.content)
        scheme = urlsplit(res.url).scheme

        # One lock, one possible store write for the whole page.
        collected = []
        link_targets = []
        srcset_targets = []
        _collect_html_urls(doc, res.url, scheme, collected,
                           link_targets, srcset_targets)
        token_map = _token_map(collected)

        # Second pass: apply the replacements using the pre-built mapping.
        _rewrite_html_urls(link_targets, srcset_targets, token_map)
        serialize_kwargs = {'encoding': 'unicode', 'method': 'html'}
        if doctype:
            serialize_kwargs['doctype'] = doctype
        body = lxml_html.tostring(doc, **serialize_kwargs)
    except Exception:
        current_app.logger.exception('proxy render failed: %s', target_url)
        return render_error('页面处理失败', 500)

    response = Response(body, mimetype="text/html",
                        headers={"Content-Type": "text/html; charset=utf-8",
                                 "Cache-Control": cache_control,
                                 "X-Content-Type-Options": "nosniff"})
    if token:
        # Give JS-initiated subresources a way to identify the current
        # upstream without depending on the Referer header alone.
        response.set_cookie(NOX_COOKIE, token, max_age=NOX_COOKIE_MAX_AGE,
                            path='/', samesite='Lax', httponly=True)
    return response


@proxy_bp.route('/url')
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

    if not urlsplit(target).scheme:
        target = f'http://{target}'

    return fetch_and_rewrite(target, token=t)


def _token_from_referer(referer):
    """Extract a proxy token from a (possibly relative) Referer value."""
    if not referer:
        return None
    return parse_qs(urlsplit(referer).query).get('t', [None])[0]


def _asset_token_candidates():
    """Token sources for JS-initiated subresources, strongest signal first.

    The cookie is set on rewritten HTML responses and same-origin fetch/XHR
    sends it by default.  A fetch made with credentials omitted still has a
    Referer (possibly origin-only) or can carry ``t`` in the query string or
    a header it read from the page.  All of them point at an existing token;
    no global "current upstream" is needed (that would race between users).
    """
    return (
        request.cookies.get(NOX_COOKIE),
        _token_from_referer(request.headers.get('Referer')),
        request.headers.get(NOX_TOKEN_HEADER),
        request.args.get('t'),
    )


@proxy_bp.route('/<path:asset_path>')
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
    if not urlsplit(target).scheme:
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
    return fetch_and_rewrite(upstream, token=token)
