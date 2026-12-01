import re
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from bs4 import BeautifulSoup

import routes.proxy as proxy_module
from aes import decrypt, encrypt
from config import REQUEST_TIMEOUT

TARGET = 'https://example.org/page'
PAGE_URL = 'https://example.org/page/index.html'
CSS_URL = 'https://example.org/static/site.css'
IMAGE_URL = 'https://example.org/static/pic.png'

HTML = '''<!DOCTYPE html>
<html><head><base href="https://example.org/base/"></head><body>
<a href="/rel">relative</a>
<a href="https://other.example/page">absolute</a>
<img src="//cdn.example.com/a.png">
<form action="submit" method="post"></form>
<a href="#frag">fragment</a>
<a href="mailto:someone@example.com">mail</a>
</body></html>'''


class FakeResponse:
    def __init__(self, content, url, status_code=200,
                 content_type="text/html; charset=utf-8", encoding="utf-8"):
        self.content = content
        self.url = url
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self.encoding = encoding


@pytest.fixture
def get_calls(monkeypatch):
    calls = []

    def fake_get(url=None, **kwargs):
        calls.append({'url': url, **kwargs})
        return FakeResponse(HTML.encode('utf-8'), PAGE_URL, 200)

    monkeypatch.setattr(proxy_module.requests, 'get', fake_get)
    return calls


def _fake_get(monkeypatch, response):
    monkeypatch.setattr(proxy_module.requests, 'get',
                        lambda url=None, **kwargs: response)


def test_proxy_rewrites_links(client, get_calls):
    response = client.get('/url?url=' + quote(encrypt(TARGET)))
    assert response.status_code == 200

    # The decrypted https:// target is forwarded untouched, with config timeout.
    assert len(get_calls) == 1
    assert get_calls[0]['url'] == TARGET
    assert get_calls[0]['timeout'] == REQUEST_TIMEOUT

    body = response.get_data(as_text=True)
    assert '<base' not in body
    assert 'http://http://' not in body
    assert 'href="#frag"' in body
    assert 'href="mailto:someone@example.com"' in body

    soup = BeautifulSoup(body, 'html.parser')
    rewritten_urls = []
    for tag in soup.find_all(True):
        for attr in ('href', 'src', 'action'):
            value = tag.get(attr)
            if not value:
                continue
            if value.startswith('#') or value.lower().startswith('mailto:'):
                continue
            assert value.startswith('/url?url='), value
            encrypted = parse_qs(urlsplit(value).query)['url'][0]
            rewritten_urls.append(decrypt(encrypted))

    assert rewritten_urls == [
        'https://example.org/rel',
        'https://other.example/page',
        'https://cdn.example.com/a.png',
        'https://example.org/page/submit',
    ]


def test_proxy_css_rewrites_url_and_keeps_css_mimetype(client, monkeypatch):
    css = b'body{background:url(/img/bg.png)}'
    _fake_get(monkeypatch, FakeResponse(
        css, CSS_URL, content_type="text/css; charset=utf-8", encoding="utf-8"))

    response = client.get('/url?url=' + quote(encrypt(TARGET)))
    assert response.status_code == 200
    assert response.mimetype == 'text/css'

    body = response.get_data(as_text=True)
    assert '/img/bg.png' not in body
    match = re.search(r'url\((/url\?url=[^)]*)\)', body)
    assert match is not None, body
    encrypted = parse_qs(urlsplit(match.group(1)).query)['url'][0]
    assert decrypt(encrypted) == 'https://example.org/img/bg.png'


def test_proxy_css_preserves_quotes_and_skips_special_values(client, monkeypatch):
    css = (b'a{background:url("https://cdn.example.com/a.png")}'
           b'b{background:url(data:image/png;base64,AAA)}'
           b'c{background:url(#frag)}'
           b'd{background:url()}'
           b'e{background:url(about:blank)}')
    _fake_get(monkeypatch, FakeResponse(css, CSS_URL, content_type="text/css"))

    response = client.get('/url?url=' + quote(encrypt(TARGET)))
    assert response.status_code == 200
    assert response.mimetype == 'text/css'

    body = response.get_data(as_text=True)
    match = re.search(r'url\("(/url\?url=[^"]*)"\)', body)
    assert match is not None, body
    encrypted = parse_qs(urlsplit(match.group(1)).query)['url'][0]
    assert decrypt(encrypted) == 'https://cdn.example.com/a.png'
    assert 'url(data:image/png;base64,AAA)' in body
    assert 'url(#frag)' in body
    assert 'url()' in body


def test_proxy_binary_response_preserves_bytes_and_content_type(client, monkeypatch):
    png = b'\x89PNG\r\n\x1a\n\x00\xff'
    _fake_get(monkeypatch, FakeResponse(
        png, IMAGE_URL, content_type="image/png"))

    response = client.get('/url?url=' + quote(encrypt(TARGET)))
    assert response.status_code == 200
    assert response.content_type == 'image/png'
    assert response.get_data() == png


def test_proxy_html_rewrites_srcset_and_preserves_descriptors(client, monkeypatch):
    html = '<html><body><img srcset="/a.png 1x, /b.png 2x"></body></html>'
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    response = client.get('/url?url=' + quote(encrypt(TARGET)))
    assert response.status_code == 200
    assert response.mimetype == 'text/html'

    soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
    srcset = soup.find('img')['srcset']
    rewritten = []
    for candidate in srcset.split(','):
        parts = candidate.strip().split()
        encrypted = parse_qs(urlsplit(parts[0]).query)['url'][0]
        rewritten.append((decrypt(encrypted), parts[1]))

    assert rewritten == [
        ('https://example.org/a.png', '1x'),
        ('https://example.org/b.png', '2x'),
    ]
