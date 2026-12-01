from urllib.parse import parse_qs, quote, urlsplit

import pytest
from bs4 import BeautifulSoup

import routes.proxy as proxy_module
from aes import decrypt, encrypt
from config import REQUEST_TIMEOUT

TARGET = 'https://example.org/page'
PAGE_URL = 'https://example.org/page/index.html'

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
    def __init__(self, content, url, status_code=200):
        self.content = content
        self.url = url
        self.status_code = status_code


@pytest.fixture
def get_calls(monkeypatch):
    calls = []

    def fake_get(url=None, **kwargs):
        calls.append({'url': url, **kwargs})
        return FakeResponse(HTML.encode('utf-8'), PAGE_URL, 200)

    monkeypatch.setattr(proxy_module.requests, 'get', fake_get)
    return calls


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
