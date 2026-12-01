import re
from urllib.parse import urljoin, quote, urlsplit

import requests
from bs4 import BeautifulSoup
from flask import Blueprint, Response, current_app, request

from aes import decrypt, encrypt
from config import REQUEST_TIMEOUT, headers
from errors import render_error

proxy_bp = Blueprint('proxy', __name__)

CSS_URL_RE = re.compile(r'url\(\s*(["\']?)(.*?)\1\s*\)', re.IGNORECASE | re.DOTALL)


def _proxied_url(value, base_url, scheme):
    """Resolve a URL against *base_url* and return its proxied form.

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
    return "/url?url=" + quote(encrypt(absolute))


def _rewrite_css_url(match, base_url, scheme):
    raw = match.group(0)
    quote_char = match.group(1)
    value = match.group(2).strip()
    # Empty, '#' and data:/about: (and any other non-http(s)) values are
    # rejected by _proxied_url and left untouched.
    proxied = _proxied_url(value, base_url, scheme) if value else None
    if proxied is None:
        return raw
    return f'url({quote_char}{proxied}{quote_char})'


@proxy_bp.route('/url')
def url():
    raw_url = request.args.get("url")
    if not raw_url:
        return render_error('缺少 url 参数', 400)

    try:
        target = decrypt(raw_url.replace(' ', '+'))
    except Exception:
        current_app.logger.exception('URL decrypt failed')
        return render_error('链接解密失败，请检查参数是否正确', 400)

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
                css_text = CSS_URL_RE.sub(
                    lambda m: _rewrite_css_url(m, res.url, urlsplit(res.url).scheme),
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
        for tag in soup.find_all(True):
            for attr in ("href", "src", "action"):
                value = tag.get(attr)
                if not value:
                    continue
                proxied = _proxied_url(value, res.url, scheme)
                if proxied is not None:
                    tag[attr] = proxied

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
                proxied = _proxied_url(url_part, res.url, scheme)
                if proxied is None:
                    candidates.append(candidate)
                else:
                    candidates.append(proxied + (' ' + descriptor if descriptor else ''))
            tag['srcset'] = ', '.join(candidates)
    except Exception:
        current_app.logger.exception('proxy render failed: %s', target)
        return render_error('页面处理失败', 500)

    return Response(str(soup), mimetype="text/html",
                    headers={"Content-Type": "text/html; charset=utf-8"})
