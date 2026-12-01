import re
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from flask import Blueprint, Response, current_app, request

from config import REQUEST_TIMEOUT, headers
from errors import render_error
from tokens import create_tokens, resolve_token

proxy_bp = Blueprint('proxy', __name__)

CSS_URL_RE = re.compile(r'url\(\s*(["\']?)(.*?)\1\s*\)', re.IGNORECASE | re.DOTALL)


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


def _rewrite_css_url(match, base_url, scheme, token_map):
    """Second pass: replace url(...) values using the pre-built token map."""
    raw = match.group(0)
    absolute = _css_absolute(match, base_url, scheme)
    if absolute is None:
        return raw
    quote_char = match.group(1)
    return f'url({quote_char}/url?t={token_map[absolute]}{quote_char})'


@proxy_bp.route('/url')
def url():
    t = request.args.get("t")
    target = resolve_token(t) if t else None
    if target is None:
        return render_error('链接无效或已过期', 400)

    if not urlsplit(target).scheme:
        target = f'http://{target}'

    try:
        res = requests.get(url=target, headers=headers, timeout=REQUEST_TIMEOUT)
    except requests.exceptions.Timeout:
        return render_error('目标站点响应超时，请稍后重试', 504)
    except requests.exceptions.RequestException:
        current_app.logger.exception('proxy fetch failed: %s', target)
        return render_error('无法访问目标站点', 502)

    content_type = res.headers.get("Content-Type", "")
    normalized_type = content_type.lower().split(';', 1)[0].strip()

    # Non-HTML resources must keep their real content type and exact bytes;
    # CSS is the one exception where embedded url(...) references need rewriting.
    if normalized_type not in ("text/html", "application/xhtml+xml"):
        if normalized_type == "text/css":
            try:
                css_text = res.content.decode(res.encoding or "utf-8", errors="replace")
                base_url = res.url
                scheme = urlsplit(base_url).scheme
                collected = []
                CSS_URL_RE.sub(
                    lambda m: _collect_css_url(m, base_url, scheme, collected),
                    css_text,
                )
                token_map = _token_map(collected)
                css_text = CSS_URL_RE.sub(
                    lambda m: _rewrite_css_url(m, base_url, scheme, token_map),
                    css_text,
                )
            except Exception:
                current_app.logger.exception('proxy css render failed: %s', target)
                return render_error('页面处理失败', 500)
            return Response(css_text, mimetype="text/css")
        return Response(res.content, content_type=content_type)

    try:
        soup = BeautifulSoup(res.content, "html.parser")
        for base_tag in soup.find_all("base"):
            base_tag.decompose()

        scheme = urlsplit(res.url).scheme

        # First pass: gather every absolute URL that needs a proxy token.
        collected = []
        for tag in soup.find_all(True):
            for attr in ("href", "src", "action"):
                value = tag.get(attr)
                if not value:
                    continue
                absolute = _absolute_url(value, res.url, scheme)
                if absolute is not None:
                    collected.append(absolute)

            srcset = tag.get('srcset')
            if not srcset:
                continue
            for candidate in srcset.split(','):
                candidate = candidate.strip()
                if not candidate:
                    continue
                absolute = _absolute_url(candidate.split()[0], res.url, scheme)
                if absolute is not None:
                    collected.append(absolute)

        # One lock, one possible store write for the whole page.
        token_map = _token_map(collected)

        # Second pass: apply the replacements using the pre-built mapping.
        for tag in soup.find_all(True):
            for attr in ("href", "src", "action"):
                value = tag.get(attr)
                if not value:
                    continue
                absolute = _absolute_url(value, res.url, scheme)
                if absolute is not None:
                    tag[attr] = '/url?t=' + token_map[absolute]

            srcset = tag.get('srcset')
            if not srcset:
                continue
            candidates = []
            for candidate in srcset.split(','):
                candidate = candidate.strip()
                if not candidate:
                    continue
                parts = candidate.split()
                url_part = parts[0]
                descriptor = ' '.join(parts[1:])
                absolute = _absolute_url(url_part, res.url, scheme)
                if absolute is None:
                    candidates.append(candidate)
                else:
                    candidates.append('/url?t=' + token_map[absolute]
                                      + (' ' + descriptor if descriptor else ''))
            tag['srcset'] = ', '.join(candidates)
    except Exception:
        current_app.logger.exception('proxy render failed: %s', target)
        return render_error('页面处理失败', 500)

    return Response(str(soup), mimetype="text/html",
                    headers={"Content-Type": "text/html; charset=utf-8"})
