import re
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from bs4 import BeautifulSoup

import routes.proxy as proxy_module
from config import REQUEST_TIMEOUT
from tokens import create_token, resolve_token

# The autouse fixture in conftest.py replaces _get_session for network tests;
# keep the real one to verify the process-wide singleton behaviour.
_REAL_GET_SESSION = proxy_module._get_session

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

    def iter_content(self, chunk_size=1):
        yield self.content

    def close(self):
        pass


@pytest.fixture
def get_calls(monkeypatch):
    calls = []

    def fake_get(url=None, **kwargs):
        calls.append({'url': url, **kwargs})
        return FakeResponse(HTML.encode('utf-8'), PAGE_URL, 200)

    monkeypatch.setattr(proxy_module._session, 'get', fake_get)
    return calls


def _fake_get(monkeypatch, response):
    monkeypatch.setattr(proxy_module._session, 'get',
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
    assert get_calls[0]['stream'] is True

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

    # The rewrite base is the validated request URL, not the response's
    # .url: a relative action="submit" resolves against /page.
    assert rewritten_urls == [
        'https://example.org/rel',
        'https://other.example/page',
        'https://cdn.example.com/a.png',
        'https://example.org/submit',
    ]


def test_proxy_normalizes_schemeless_host_port(client, get_calls):
    # urlsplit('example.com:8080').scheme is 'example.com', so a scheme check
    # would leave the target schemeless and get rejected by the SSRF guard.
    response = client.get(_proxy_url('example.com:8080'))

    assert response.status_code == 200
    assert len(get_calls) == 1
    assert get_calls[0]['url'] == 'http://example.com:8080'


def test_proxy_url_merges_query_params(client, get_calls):
    response = client.get(_proxy_url() + '&q=hello')

    assert response.status_code == 200
    assert len(get_calls) == 1
    assert '?q=hello' in get_calls[0]['url'] or '&q=hello' in get_calls[0]['url']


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


def test_proxy_binary_streams_when_content_length_is_declared(client, monkeypatch):
    png = b'\x89PNG\r\n\x1a\n\x00\xff'
    _fake_get(monkeypatch, FakeResponse(
        png, IMAGE_URL, content_type="image/png",
        headers={'Content-Length': str(len(png))}))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.is_streamed
    assert response.content_type == 'image/png'
    assert response.get_data() == png


def test_proxy_rejects_binary_with_oversized_declared_length(client, monkeypatch):
    _fake_get(monkeypatch, FakeResponse(
        b'\x89PNG', IMAGE_URL, content_type="image/png",
        headers={'Content-Length': str(proxy_module.MAX_BINARY_BYTES + 1)}))

    response = client.get(_proxy_url())
    assert response.status_code == 502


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


def test_proxy_srcset_data_url_preserved(client, monkeypatch):
    html = ('<html><body><img srcset="data:image/png;base64,AAA 1x, '
            '/real.png 2x"></body></html>')
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    response = client.get(_proxy_url())
    assert response.status_code == 200

    soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
    srcset = soup.find('img')['srcset']
    data_part, real_part = [part.strip() for part in srcset.split(', ')]
    assert data_part == 'data:image/png;base64,AAA 1x'
    assert real_part.startswith('/url?t=') and real_part.endswith(' 2x')
    assert _resolve_from(real_part.split()[0]) == 'https://example.org/real.png'


def test_proxy_stream_error_closes_and_returns_502(client, monkeypatch):
    import requests

    class BrokenResponse(FakeResponse):
        def __init__(self):
            super().__init__(b'<html><body>ok</body></html>', PAGE_URL)
            self.closed = False

        def iter_content(self, chunk_size=1):
            yield self.content[:4]
            raise requests.exceptions.RequestException('stream broke')

        def close(self):
            self.closed = True

    res = BrokenResponse()
    _fake_get(monkeypatch, res)

    response = client.get(_proxy_url())
    assert response.status_code == 502
    assert '无法访问目标站点' in response.get_data(as_text=True)
    assert res.closed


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


def test_proxy_html_sets_upstream_cookie(client, get_calls):
    token = create_token(TARGET)
    response = client.get('/url?t=' + token)
    assert response.status_code == 200

    cookie = response.headers['Set-Cookie']
    assert 'nox_upstream=' + token in cookie
    assert 'Path=/' in cookie
    assert 'SameSite=Lax' in cookie
    assert 'Max-Age=86400' in cookie
    assert 'HttpOnly' in cookie


def _record_get(monkeypatch, content, response_url,
                content_type='text/css; charset=utf-8'):
    calls = []

    def fake_get(url=None, **kwargs):
        calls.append({'url': url, **kwargs})
        return FakeResponse(content, response_url, 200,
                            content_type=content_type)

    monkeypatch.setattr(proxy_module._session, 'get', fake_get)
    return calls


def test_catch_all_uses_cookie_token(client, monkeypatch):
    token = create_token('http://upstream.example/page/')
    css = b'body{background:url(/img/bg.png)}'
    asset_url = 'http://upstream.example/_next/static/a.css?dpl=123'
    calls = _record_get(monkeypatch, css, asset_url)

    client.set_cookie('nox_upstream', token)
    response = client.get('/_next/static/a.css?dpl=123')

    assert response.status_code == 200
    assert response.mimetype == 'text/css'
    assert len(calls) == 1
    assert calls[0]['url'] == 'http://upstream.example/_next/static/a.css?dpl=123'
    assert calls[0]['timeout'] == REQUEST_TIMEOUT

    body = response.get_data(as_text=True)
    assert '/img/bg.png' not in body
    match = re.search(r'url\((/url\?t=[^)]*)\)', body)
    assert match is not None, body
    assert _resolve_from(match.group(1)) == 'http://upstream.example/img/bg.png'


def test_catch_all_uses_referer_token_without_cookie(client, monkeypatch):
    token = create_token('http://upstream.example/page/')
    css = b'body{background:url(/img/bg.png)}'
    asset_url = 'http://upstream.example/_next/static/a.css?dpl=123'
    calls = _record_get(monkeypatch, css, asset_url)

    response = client.get('/_next/static/a.css?dpl=123',
                          headers={'Referer': '/url?t=' + token})

    assert response.status_code == 200
    assert response.mimetype == 'text/css'
    assert len(calls) == 1
    assert calls[0]['url'] == 'http://upstream.example/_next/static/a.css?dpl=123'
    body = response.get_data(as_text=True)
    match = re.search(r'url\((/url\?t=[^)]*)\)', body)
    assert match is not None, body
    assert _resolve_from(match.group(1)) == 'http://upstream.example/img/bg.png'


def test_catch_all_without_token_returns_404_and_exact_routes_win(client, monkeypatch):
    calls = []
    monkeypatch.setattr(proxy_module._session, 'get',
                        lambda *args, **kwargs: calls.append(1))

    response = client.get('/_next/static/a.css?dpl=123')
    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert '访问失败' in body
    assert '页面不存在' in body

    # Invalid tokens are treated exactly like missing ones.
    client.set_cookie('nox_upstream', 'stale-token')
    assert client.get('/api/v1/data').status_code == 404

    assert client.get('/healthz').status_code == 200
    token_response = client.post('/api/token',
                                 json={'url': 'http://upstream.example/page/'})
    assert token_response.status_code == 200
    assert resolve_token(token_response.get_json()['token']) == \
        'http://upstream.example/page/'
    assert client.get('/static/missing.css').status_code == 404
    assert not calls


def test_catch_all_serves_api_v1_with_cookie_token(client, monkeypatch):
    token = create_token('http://upstream.example/page/')
    calls = _record_get(
        monkeypatch, b'{"ok": true}',
        'http://upstream.example/api/v1/config/public?zh=hans',
        content_type='application/json')

    client.set_cookie('nox_upstream', token)
    response = client.get('/api/v1/config/public?zh=hans')

    assert response.status_code == 200
    assert response.get_json() == {'ok': True}
    assert len(calls) == 1
    assert calls[0]['url'] == \
        'http://upstream.example/api/v1/config/public?zh=hans'


def test_catch_all_serves_api_v1_with_referer_token_only(client, monkeypatch):
    token = create_token('http://upstream.example/page/')
    calls = _record_get(
        monkeypatch, b'{"ok": true}',
        'http://upstream.example/api/v1/config/public?zh=hans',
        content_type='application/json')

    response = client.get('/api/v1/config/public?zh=hans', headers={
        'Referer': 'http://proxy.local/url?t=' + token,
    })

    assert response.status_code == 200
    assert response.get_json() == {'ok': True}
    assert len(calls) == 1
    assert calls[0]['url'] == \
        'http://upstream.example/api/v1/config/public?zh=hans'


def test_catch_all_accepts_query_token_without_forwarding_it(client, monkeypatch):
    token = create_token('http://upstream.example/page/')
    calls = _record_get(
        monkeypatch, b'{"ok": true}',
        'http://upstream.example/api/v1/config/public?zh=hans',
        content_type='application/json')

    response = client.get('/api/v1/config/public?zh=hans&t=' + token)

    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0]['url'] == \
        'http://upstream.example/api/v1/config/public?zh=hans'
    assert token not in calls[0]['url']


def test_catch_all_accepts_token_header(client, monkeypatch):
    token = create_token('http://upstream.example/page/')
    calls = _record_get(
        monkeypatch, b'{"ok": true}',
        'http://upstream.example/api/v1/config/public?zh=hans',
        content_type='application/json')

    response = client.get('/api/v1/config/public?zh=hans', headers={
        proxy_module.NOX_TOKEN_HEADER: token,
    })

    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0]['url'] == \
        'http://upstream.example/api/v1/config/public?zh=hans'


def test_exact_api_routes_and_healthz_win_over_catch_all(client, monkeypatch):
    calls = []
    monkeypatch.setattr(proxy_module._session, 'get',
                        lambda *args, **kwargs: calls.append(1))
    client.set_cookie('nox_upstream',
                      create_token('http://upstream.example/page/'))

    health = client.get('/healthz')
    assert health.status_code == 200
    assert health.get_json() == {'status': 'ok'}

    token_response = client.post('/api/token',
                                 json={'url': 'http://upstream.example/page/'})
    assert token_response.status_code == 200
    assert resolve_token(token_response.get_json()['token']) == \
        'http://upstream.example/page/'

    favicon = client.get('/api/favicon')
    assert favicon.status_code == 200
    assert 'image/svg+xml' in favicon.content_type
    assert not calls


def test_url_route_still_wins_over_catch_all(client, monkeypatch):
    calls = _record_get(monkeypatch, b'{"ok": true}', TARGET,
                        content_type='application/json')
    client.set_cookie('nox_upstream',
                      create_token('http://upstream.example/page/'))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.get_json() == {'ok': True}
    assert len(calls) == 1
    assert calls[0]['url'] == TARGET

    # /url/... is our own rewritten endpoint, never an upstream asset path.
    assert client.get('/url/extra').status_code == 404
    assert len(calls) == 1


def test_legacy_aes_url_param_returns_400_without_fetch(client, monkeypatch):
    calls = []
    monkeypatch.setattr(proxy_module._session, 'get',
                        lambda *args, **kwargs: calls.append(1))

    response = client.get('/url?url=U2FsdGVkX1abcdef')
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert '旧' in body
    assert '工具箱' in body
    assert not calls


def test_legacy_cmd_param_returns_400_without_fetch(client, monkeypatch):
    calls = []
    monkeypatch.setattr(proxy_module._session, 'get',
                        lambda *args, **kwargs: calls.append(1))

    response = client.get('/url?cmd=U2FsdGVkX1abcdef')
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert '旧' in body
    assert '工具箱' in body
    assert not calls


@pytest.mark.parametrize('blocked', [
    'http://127.0.0.1/admin',
    'http://169.254.169.254/latest/meta-data/',
    'http://10.0.0.1/internal',
])
def test_proxy_blocks_unsafe_targets_without_fetch(client, monkeypatch, blocked):
    calls = []
    monkeypatch.setattr(proxy_module._session, 'get',
                        lambda *args, **kwargs: calls.append(1))

    response = client.get('/url?t=' + create_token(blocked))
    assert response.status_code == 403
    assert not calls


def test_proxy_rejects_redirect_into_internal_address(client, monkeypatch):
    # The initial target is public (the lenient DNS patch in conftest lets the
    # fake host through), but the 302 Location points at a literal loopback
    # address, which the real assert_safe_url still rejects on the next hop.
    for location in ('http://127.0.0.1/latest/meta-data/',
                     '//127.0.0.1/latest/meta-data/'):
        calls = []

        def fake_get(url=None, **kwargs):
            calls.append({'url': url, **kwargs})
            return FakeResponse(b'', TARGET, 302,
                                headers={'Location': location})

        monkeypatch.setattr(proxy_module._session, 'get', fake_get)
        response = client.get(_proxy_url())

        assert response.status_code == 403
        # Redirects are followed manually, and the unsafe hop is refused
        # before a second request is ever issued.
        assert len(calls) == 1
        assert calls[0]['allow_redirects'] is False


def test_catch_all_blocks_unsafe_upstream_without_fetch(client, monkeypatch):
    calls = _record_get(monkeypatch, b'{}', 'http://127.0.0.1/page/')

    client.set_cookie('nox_upstream',
                      create_token('http://127.0.0.1/page/'))
    response = client.get('/_next/static/a.css')

    assert response.status_code == 403
    assert not calls


@pytest.mark.parametrize('blocked', [
    'ftp://example.com/file',
    'gopher://example.com/',
    'file:///etc/passwd',
])
def test_proxy_blocks_non_http_schemes_without_fetch(client, monkeypatch, blocked):
    calls = []
    monkeypatch.setattr(proxy_module._session, 'get',
                        lambda *args, **kwargs: calls.append(1))

    response = client.get('/url?t=' + create_token(blocked))
    assert response.status_code == 403
    assert not calls


def test_proxy_html_response_has_nosniff(client, monkeypatch):
    _fake_get(monkeypatch, FakeResponse(
        b'<html><body><a href="/x">x</a></body></html>', PAGE_URL))
    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.headers.get('X-Content-Type-Options') == 'nosniff'


def test_proxy_css_response_has_nosniff(client, monkeypatch):
    _fake_get(monkeypatch, FakeResponse(
        b'body{color:red}', CSS_URL, content_type='text/css'))
    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.headers.get('X-Content-Type-Options') == 'nosniff'


def test_proxy_rejects_oversized_html(client, monkeypatch):
    huge = b'<html><body>' + b'x' * (6 * 1024 * 1024) + b'</body></html>'
    _fake_get(monkeypatch, FakeResponse(huge, PAGE_URL))
    response = client.get(_proxy_url())
    assert response.status_code == 502


def test_proxy_css_rewrites_at_import_without_url(client, monkeypatch):
    css = b'@import "https://cdn.example.com/style.css"'
    _fake_get(monkeypatch, FakeResponse(
        css, CSS_URL, content_type="text/css; charset=utf-8", encoding="utf-8"))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.mimetype == 'text/css'

    body = response.get_data(as_text=True)
    assert 'cdn.example.com/style.css' not in body
    match = re.search(r'@import "(/url\?t=[^"]*)"', body)
    assert match is not None, body
    assert _resolve_from(match.group(1)) == 'https://cdn.example.com/style.css'


def test_proxy_css_rewrites_at_import_with_single_quotes(client, monkeypatch):
    css = b"@import 'https://cdn.example.com/theme.css'"
    _fake_get(monkeypatch, FakeResponse(
        css, CSS_URL, content_type="text/css"))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'cdn.example.com/theme.css' not in body
    match = re.search(r"@import '(/url\?t=[^']*)'", body)
    assert match is not None, body
    assert _resolve_from(match.group(1)) == 'https://cdn.example.com/theme.css'


def test_proxy_rejects_oversized_binary(client, monkeypatch):
    huge = b'\x89PNG' + b'\x00' * (11 * 1024 * 1024)
    _fake_get(monkeypatch, FakeResponse(
        huge, IMAGE_URL, content_type="image/png"))
    response = client.get(_proxy_url())
    assert response.status_code == 502


def test_proxy_rejects_oversized_css(client, monkeypatch):
    huge = b'body{color:red}' + b' ' * (11 * 1024 * 1024)
    _fake_get(monkeypatch, FakeResponse(
        huge, CSS_URL, content_type="text/css"))
    response = client.get(_proxy_url())
    assert response.status_code == 502


def test_proxy_response_has_security_headers(client, monkeypatch):
    _fake_get(monkeypatch, FakeResponse(
        b'<html><body><a href="/x">x</a></body></html>', PAGE_URL))
    response = client.get(_proxy_url())
    assert response.status_code == 200
    assert response.headers.get('X-Frame-Options') == 'SAMEORIGIN'
    assert 'Strict-Transport-Security' in response.headers


def test_proxy_rewrites_meta_refresh(client, monkeypatch):
    html = (
        '<html><head>'
        '<meta http-equiv="refresh" content="0;url=/next">'
        '</head><body>'
        '<object data="/app.swf">obj</object>'
        '<video poster="/poster.png"></video>'
        '</body></html>'
    )
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')

    content = soup.find('meta')['content']
    assert content.startswith('0;url=/url?t=')
    assert _resolve_from(content.split('url=', 1)[1]) == \
        'https://example.org/next'
    assert _resolve_from(soup.find('object')['data']) == \
        'https://example.org/app.swf'
    assert _resolve_from(soup.find('video')['poster']) == \
        'https://example.org/poster.png'


def test_proxy_meta_refresh_preserves_quotes_and_ignores_other_meta(
        client, monkeypatch):
    html = (
        '<html><head>'
        '<meta http-equiv="refresh" content="5; URL=\'/next\'">'
        '<meta name="description" content="0;url=/keep">'
        '</head><body></body></html>'
    )
    _fake_get(monkeypatch, FakeResponse(html.encode('utf-8'), PAGE_URL))

    response = client.get(_proxy_url())
    assert response.status_code == 200
    soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')

    refresh = soup.find('meta', attrs={'http-equiv': 'refresh'})
    content = refresh['content']
    assert content.startswith("5; URL='/url?t=")
    assert content.endswith("'")
    token = re.search(r'/url\?t=([A-Za-z0-9_-]+)', content).group(1)
    assert resolve_token(token) == 'https://example.org/next'

    description = soup.find('meta', attrs={'name': 'description'})
    assert description['content'] == '0;url=/keep'


def test_proxy_post_forwards_body_content_type_and_rewrites_action(
        client, monkeypatch):
    calls = []

    def fake_post(url=None, **kwargs):
        calls.append({'url': url, **kwargs})
        return FakeResponse(HTML.encode('utf-8'), PAGE_URL, 200)

    monkeypatch.setattr(proxy_module._session, 'post', fake_post)

    response = client.post(
        _proxy_url(), data=b'msg=hello',
        content_type='application/x-www-form-urlencoded')

    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0]['url'] == TARGET
    assert calls[0]['data'] == b'msg=hello'
    assert calls[0]['headers']['Content-Type'] == \
        'application/x-www-form-urlencoded'
    assert calls[0]['timeout'] == REQUEST_TIMEOUT
    assert calls[0]['allow_redirects'] is False
    assert calls[0]['stream'] is True

    # The rewritten form still submits to our /url endpoint, not upstream.
    soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
    action = soup.find('form')['action']
    assert action.startswith('/url?t=')
    assert _resolve_from(action) == 'https://example.org/submit'


def test_proxy_post_redirect_semantics(client, monkeypatch):
    final = FakeResponse(b'<html><body>ok</body></html>',
                         'https://example.org/final', 200)
    for code, expected_method in ((302, 'GET'), (303, 'GET'),
                                  (307, 'POST'), (308, 'POST')):
        get_calls = []
        post_calls = []
        redirect = FakeResponse(b'', TARGET, code,
                                headers={'Location': '/final'})

        def fake_get(url=None, **kwargs):
            get_calls.append({'url': url, **kwargs})
            return final

        def fake_post(url=None, **kwargs):
            post_calls.append({'url': url, **kwargs})
            return redirect if len(post_calls) == 1 else final

        monkeypatch.setattr(proxy_module._session, 'get', fake_get)
        monkeypatch.setattr(proxy_module._session, 'post', fake_post)

        response = client.post(
            _proxy_url(), data=b'msg=hello',
            content_type='application/x-www-form-urlencoded')

        assert response.status_code == 200
        assert post_calls[0]['url'] == TARGET
        assert post_calls[0]['data'] == b'msg=hello'
        if expected_method == 'GET':
            assert len(post_calls) == 1
            assert len(get_calls) == 1
            assert get_calls[0]['url'] == 'https://example.org/final'
            assert 'data' not in get_calls[0]
            assert 'Content-Type' not in get_calls[0]['headers']
        else:
            assert not get_calls
            assert len(post_calls) == 2
            assert post_calls[1]['url'] == 'https://example.org/final'
            assert post_calls[1]['data'] == b'msg=hello'

    # POST redirects are revalidated for SSRF on every hop, just like GET.
    def unsafe_post(url=None, **kwargs):
        return FakeResponse(b'', TARGET, 302,
                            headers={'Location': 'http://127.0.0.1/admin'})

    monkeypatch.setattr(proxy_module._session, 'post', unsafe_post)
    response = client.post(_proxy_url(), data=b'msg=hello',
                           content_type='application/x-www-form-urlencoded')
    assert response.status_code == 403


def _header(sent, name):
    """HTTP header names are case-insensitive (Werkzeug title-cases them)."""
    for key, value in sent.items():
        if key.lower() == name.lower():
            return value
    return None


def test_proxy_forwards_rsc_navigation_headers(client, monkeypatch):
    """Next.js RSC requests need their header family to reach the upstream."""
    calls = _record_get(monkeypatch, b'{}', 'https://example.org/api/v1/chapter',
                        content_type='text/x-component')
    token = create_token('https://example.org/api/v1/chapter')

    client.get('/api/v1/chapter?t=' + token, headers={
        'RSC': '1',
        'Next-Router-State-Tree': '["tree"]',
        'Next-Router-Prefetch': '1',
        'Accept': 'text/x-component',
    })

    assert len(calls) == 1
    sent = calls[0]['headers']
    assert _header(sent, 'RSC') == '1'
    assert _header(sent, 'Next-Router-State-Tree') == '["tree"]'
    assert _header(sent, 'Next-Router-Prefetch') == '1'
    assert _header(sent, 'Accept') == 'text/x-component'


def test_catch_all_forwards_next_action_header_on_post(client, monkeypatch):
    """Server Action POSTs through the catch-all keep their action header."""
    calls = []
    token = create_token('http://upstream.example/read/92660030')

    def fake_post(url=None, **kwargs):
        calls.append({'url': url, **kwargs})
        return FakeResponse(b'1:{"data":{}}', url, 200,
                            content_type='text/x-component')

    monkeypatch.setattr(proxy_module._session, 'post', fake_post)
    response = client.post('/read/92660030', data=b'payload',
                           content_type='text/plain;charset=UTF-8',
                           headers={proxy_module.NOX_TOKEN_HEADER: token,
                                    'Next-Action': 'action-id-123'})

    assert response.status_code == 200
    assert len(calls) == 1
    sent = calls[0]['headers']
    assert _header(sent, 'Next-Action') == 'action-id-123'
    assert _header(sent, 'Content-Type') == 'text/plain;charset=UTF-8'
    assert calls[0]['data'] == b'payload'


def test_session_is_process_wide_singleton():
    """A single Session keeps upstream login cookies across requests."""
    first = _REAL_GET_SESSION()
    second = _REAL_GET_SESSION()
    assert first is second
    assert isinstance(first, requests.Session)


def test_proxy_propagates_upstream_json_error_status(client, monkeypatch):
    def fake_get(url=None, **kwargs):
        return FakeResponse(b'{"error":"not found"}', PAGE_URL, 404,
                            content_type='application/json')

    monkeypatch.setattr(proxy_module._session, 'get', fake_get)
    response = client.get(_proxy_url())

    assert response.status_code == 404
    assert response.get_data() == b'{"error":"not found"}'
    assert response.headers['Cache-Control'] == 'no-store'


def test_proxy_propagates_upstream_html_error_status(client, monkeypatch):
    def fake_get(url=None, **kwargs):
        return FakeResponse(b'<html><body>gone</body></html>', PAGE_URL, 410,
                            content_type='text/html; charset=utf-8')

    monkeypatch.setattr(proxy_module._session, 'get', fake_get)
    response = client.get(_proxy_url())

    assert response.status_code == 410
    assert response.headers['Cache-Control'] == 'no-store'


def test_proxy_propagates_upstream_css_error_status(client, monkeypatch):
    def fake_get(url=None, **kwargs):
        return FakeResponse(b'body{}', PAGE_URL, 404, content_type='text/css')

    monkeypatch.setattr(proxy_module._session, 'get', fake_get)
    response = client.get(_proxy_url())

    assert response.status_code == 404
    assert response.headers['Cache-Control'] == 'no-store'


def test_proxy_propagates_streamed_binary_error_status(client, monkeypatch):
    def fake_get(url=None, **kwargs):
        return FakeResponse(b'binary', PAGE_URL, 503,
                            content_type='application/octet-stream',
                            headers={'Content-Length': '6'})

    monkeypatch.setattr(proxy_module._session, 'get', fake_get)
    response = client.get(_proxy_url())

    assert response.status_code == 503
    assert response.headers['Cache-Control'] == 'no-store'


def test_proxy_does_not_forward_cookies_or_authorization(client, monkeypatch):
    calls = _record_get(monkeypatch, HTML.encode(), PAGE_URL)
    client.get(_proxy_url(), headers={
        'Cookie': 'session=secret',
        'Authorization': 'Bearer secret',
        'RSC': '1',
    })
    sent = calls[0]['headers']
    assert _header(sent, 'Cookie') is None
    assert _header(sent, 'Authorization') is None
    assert _header(sent, 'RSC') == '1'
