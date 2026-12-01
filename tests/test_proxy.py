import re
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup

import routes.proxy as proxy_module
from config import REQUEST_TIMEOUT
from tokens import create_token, resolve_token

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
                 content_type="text/html; charset=utf-8", encoding="utf-8",
                 headers=None):
        self.content = content
        self.url = url
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        if headers:
            self.headers.update(headers)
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


def _proxy_url(url=TARGET):
    return '/url?t=' + create_token(url)


def _resolve_from(proxied):
    token = parse_qs(urlsplit(proxied).query)['t'][0]
    return resolve_token(token)


def test_proxy_rewrites_links(client, get_calls):
    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, max-age=60'

    # The resolved https:// target is forwarded untouched, with config timeout.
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
            assert value.startswith('/url?t='), value
            rewritten_urls.append(_resolve_from(value))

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

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.mimetype == 'text/css'
    assert response.headers['Cache-Control'] == 'public, max-age=3600'

    body = response.get_data(as_text=True)
    assert '/img/bg.png' not in body
    match = re.search(r'url\((/url\?t=[^)]*)\)', body)
    assert match is not None, body
    assert _resolve_from(match.group(1)) == 'https://example.org/img/bg.png'


def test_proxy_css_preserves_quotes_and_skips_special_values(client, monkeypatch):
    css = (b'a{background:url("https://cdn.example.com/a.png")}'
           b'b{background:url(data:image/png;base64,AAA)}'
           b'c{background:url(#frag)}'
           b'd{background:url()}'
           b'e{background:url(about:blank)}')
    _fake_get(monkeypatch, FakeResponse(css, CSS_URL, content_type="text/css"))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.mimetype == 'text/css'

    body = response.get_data(as_text=True)
    match = re.search(r'url\("(/url\?t=[^"]*)"\)', body)
    assert match is not None, body
    assert _resolve_from(match.group(1)) == 'https://cdn.example.com/a.png'
    assert 'url(data:image/png;base64,AAA)' in body
    assert 'url(#frag)' in body
    assert 'url()' in body


def test_proxy_binary_response_preserves_bytes_and_content_type(client, monkeypatch):
    png = b'\x89PNG\r\n\x1a\n\x00\xff'
    _fake_get(monkeypatch, FakeResponse(
        png, IMAGE_URL, content_type="image/png"))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.content_type == 'image/png'
    assert response.headers['Cache-Control'] == 'public, max-age=3600'
    assert response.get_data() == png


def test_proxy_html_rewrites_srcset_and_preserves_descriptors(client, monkeypatch):
    html = '<html><body><img srcset="/a.png 1x, /b.png 2x"></body></html>'
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.mimetype == 'text/html'

    body = response.get_data(as_text=True)
    # lxml invents an HTML 4 doctype for documents without one; do not emit it.
    assert '<!DOCTYPE' not in body.upper()

    soup = BeautifulSoup(body, 'html.parser')
    srcset = soup.find('img')['srcset']
    rewritten = []
    for candidate in srcset.split(','):
        parts = candidate.strip().split()
        rewritten.append((_resolve_from(parts[0]), parts[1]))

    assert rewritten == [
        ('https://example.org/a.png', '1x'),
        ('https://example.org/b.png', '2x'),
    ]


def test_proxy_many_links_saves_once_and_shares_tokens(client, monkeypatch):
    import tokens as tokens_module

    html = ('<html><body>' + ''.join(
        f'<a href="/bulk/{i % 10}">L{i}</a>' for i in range(20)
    ) + '</body></html>')
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    target = _proxy_url()

    save_calls = []
    original_save = tokens_module._save_unlocked

    def counted_save():
        save_calls.append(1)
        original_save()

    monkeypatch.setattr(tokens_module, '_save_unlocked', counted_save)

    response = client.get(target)
    assert response.status_code == 200

    body = response.get_data(as_text=True)
    found = re.findall(r'/url\?t=([A-Za-z0-9_-]+)', body)
    assert len(found) == 20
    assert len(set(found)) == 10  # repeated URLs share one token
    assert len(save_calls) == 1
    assert {resolve_token(token) for token in found} == {
        f'https://example.org/bulk/{i}' for i in range(10)
    }


def test_proxy_html_preserves_doctype_script_style_and_entities(client, monkeypatch):
    html = (
        '<!DOCTYPE html>\n'
        '<html><head><script>if (a < b && c > d) { x = "a&b"; }</script>'
        '<style>a>b { color: red; }</style></head><body>'
        '<a href="/x?a=1&amp;b=2" title=\'he said "hi" & bye\'>link</a>'
        '<br><img src="/p.png">'
        '</body></html>'
    )
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    response = client.get(_proxy_url())
    assert response.status_code == 200

    body = response.get_data(as_text=True)
    assert body.startswith('<!DOCTYPE html>')
    soup = BeautifulSoup(body, 'html.parser')
    assert soup.script.string == 'if (a < b && c > d) { x = "a&b"; }'
    assert soup.style.string == 'a>b { color: red; }'
    link = soup.find('a')
    assert link['title'] == 'he said "hi" & bye'
    assert _resolve_from(link['href']) == 'https://example.org/x?a=1&b=2'
    assert soup.find('br') is not None
    assert soup.find('img')['src'].startswith('/url?t=')


@pytest.mark.parametrize('upstream', [
    'no-store',
    'no-cache',
    'private, no-store, max-age=0',
    'NO-CACHE, must-revalidate',
])
def test_proxy_preserves_upstream_no_cache_headers(client, monkeypatch, upstream):
    _fake_get(monkeypatch, FakeResponse(
        b'<html><body><a href="/x">x</a></body></html>', PAGE_URL,
        headers={'Cache-Control': upstream}))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == upstream


@pytest.mark.parametrize(('content_type', 'expected'), [
    ('text/html; charset=utf-8', 'private, max-age=60'),
    ('text/css; charset=utf-8', 'public, max-age=3600'),
    ('image/png', 'public, max-age=3600'),
])
def test_proxy_replaces_ordinary_upstream_cache_headers(
        client, monkeypatch, content_type, expected):
    payload = (b'<html><body>x</body></html>' if 'html' in content_type
               else b'body{color:red}' if 'css' in content_type else b'\x89PNG')
    _fake_get(monkeypatch, FakeResponse(
        payload, IMAGE_URL, content_type=content_type,
        headers={'Cache-Control': 'public, max-age=5'}))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == expected


def test_proxy_large_html_page_saves_once(client, monkeypatch):
    import tokens as tokens_module

    html = ('<html><body>' + ''.join(
        f'<a href="/large/{i % 10}">L{i}</a>' for i in range(100)
    ) + '</body></html>')
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    save_calls = []
    original_save = tokens_module._save_unlocked

    def counted_save():
        save_calls.append(1)
        original_save()

    monkeypatch.setattr(tokens_module, '_save_unlocked', counted_save)

    response = client.get(_proxy_url())
    assert response.status_code == 200

    body = response.get_data(as_text=True)
    found = re.findall(r'/url\?t=([A-Za-z0-9_-]+)', body)
    assert len(found) == 100
    assert len(set(found)) == 10
    assert len(save_calls) == 1
    assert {resolve_token(token) for token in found} == {
        f'https://example.org/large/{i}' for i in range(10)
    }
