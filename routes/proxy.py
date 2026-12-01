from urllib.parse import urljoin, quote, urlsplit

import requests
from bs4 import BeautifulSoup
from flask import Blueprint, Response, current_app, request

from aes import decrypt, encrypt
from config import REQUEST_TIMEOUT, headers
from errors import render_error

proxy_bp = Blueprint('proxy', __name__)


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
                value = value.strip()
                if not value or value.startswith('#'):
                    continue
                if value.lower().startswith(('mailto:', 'javascript:', 'data:', 'tel:')):
                    continue
                if value.startswith('//'):
                    value = f'{scheme}:{value}'
                absolute = urljoin(res.url, value)
                if urlsplit(absolute).scheme not in ('http', 'https'):
                    continue
                tag[attr] = "/url?url=" + quote(encrypt(absolute))
    except Exception:
        current_app.logger.exception('proxy render failed: %s', target)
        return render_error('页面处理失败', 500)

    return Response(str(soup), mimetype="text/html",
                    headers={"Content-Type": "text/html; charset=utf-8"})
