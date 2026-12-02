import re
from datetime import datetime, timedelta, timezone

import pytest

from config import VERSION
from tokens import create_token, resolve_token


class FakeResponse:
    content = b'<html><body>ok</body></html>'
    url = 'http://example.com/'
    status_code = 200
    headers = {'Content-Type': 'text/html; charset=utf-8'}
    encoding = 'utf-8'

    def iter_content(self, chunk_size=1):
        yield self.content

    def close(self):
        pass


def test_index_returns_200(client):
    _unlock(client)
    response = client.get('/')
    assert response.status_code == 200
    assert 'NOX工具箱' in response.get_data(as_text=True)


def test_index_has_no_cache_header(client):
    _unlock(client)
    response = client.get('/')
    assert response.status_code == 200
    assert response.headers.get('Cache-Control') == 'no-cache'


def test_index_has_security_headers(client):
    response = client.get('/')
    assert response.status_code == 200
    assert response.headers.get('X-Frame-Options') == 'SAMEORIGIN'
    assert 'Strict-Transport-Security' in response.headers


def test_index_shows_version_and_start_time(client):
    _unlock(client)
    response = client.get('/')
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'NOX工具箱' in body
    assert VERSION in body
    assert re.search(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}', body)


def test_index_start_time_is_utc_plus_8(app, client):
    start_time = app.config["START_TIME"]
    parsed = datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone(timedelta(hours=8)))
    expected = datetime.now(timezone(timedelta(hours=8)))
    assert abs((expected - parsed).total_seconds()) <= 10
    _unlock(client)
    assert start_time in client.get('/').get_data(as_text=True)


def test_healthz_returns_ok(client):
    response = client.get('/healthz')
    assert response.status_code == 200
    assert response.get_json() == {'status': 'ok'}


def test_api_token_returns_resolvable_token(client):
    url = 'https://例子.测试/路径?关键词=中文'
    response = client.post('/api/token', json={'url': url})
    assert response.status_code == 200
    token = response.get_json()['token']
    assert token != url
    assert resolve_token(token) == url


@pytest.mark.parametrize('payload', [None, {}, {'url': ''}, {'url': '   '},
                                     {'url': 123}, 'not-an-object'])
def test_api_token_invalid_body_returns_400(client, payload):
    if payload is None:
        response = client.post('/api/token')
    else:
        response = client.post('/api/token', json=payload)
    assert response.status_code == 400
    assert response.is_json
    assert 'error' in response.get_json()


def test_url_with_valid_token_returns_200(client, monkeypatch):
    import routes.proxy as proxy_module
    monkeypatch.setattr(proxy_module._session, 'get',
                        lambda *args, **kwargs: FakeResponse())
    token = create_token('http://example.com/')
    response = client.get('/url?t=' + token)
    assert response.status_code == 200
    assert 'ok' in response.get_data(as_text=True)


def test_url_without_token_returns_unified_error(client):
    response = client.get('/url')
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert '访问失败' in body
    assert '链接无效或已过期' in body


def test_url_with_bad_token_returns_unified_error(client):
    response = client.get('/url?t=bad')
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert '访问失败' in body
    assert '链接无效或已过期' in body


def test_old_api_encrypt_is_404(client):
    response = client.get('/api/encrypt?text=abc')
    assert response.status_code == 404
    assert '页面不存在' in response.get_data(as_text=True)


def test_unknown_path_returns_unified_404(client):
    response = client.get('/no-such-page')
    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert '访问失败' in body
    assert '页面不存在' in body


def test_cmd_route_is_registered(app):
    # Only check that the route exists. Never request it: it executes commands.
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert '/cmd' in rules


def test_cmd_disabled_without_env_key(client):
    response = client.get('/cmd?t=anything')
    assert response.status_code == 404


def test_favicon_fetch_closes_responses(client, monkeypatch):
    import routes.api as api_module

    class FakeResponse:
        def __init__(self, body=b'<html><body>ok</body></html>',
                     content_type='text/html; charset=utf-8',
                     location=None, status_code=200):
            self.content = body
            self.headers = {'Content-Type': content_type}
            if location:
                self.headers['Location'] = location
            self.status_code = status_code

        def iter_content(self, chunk_size=1):
            yield self.content

        def close(self):
            self.closed = True

    page = FakeResponse()
    icon = FakeResponse(b'\x89PNG', 'image/png')
    calls = []

    def fake_fetch(url, accept):
        calls.append(url)
        if url.endswith('/favicon.ico'):
            return icon, url
        return page, url

    monkeypatch.setattr(api_module, '_fetch', fake_fetch)
    monkeypatch.setattr(api_module, '_find_icon_url',
                        lambda page_url, body: 'http://example.com/favicon.ico')

    response = client.get('/api/favicon?url=http://example.com/')
    assert response.status_code == 200
    assert page.closed and icon.closed


def test_favicon_empty_page_body_falls_back():
    import routes.api as api_module

    icon = api_module._find_icon_url('http://example.com/page', b'')

    assert icon == 'http://example.com/favicon.ico'


def test_favicon_fetch_closes_redirect_hops(client, monkeypatch):
    import routes.api as api_module

    class Hop:
        def __init__(self, location):
            self.headers = {'Location': location}
            self.status_code = 302
            self.closed = False

        def close(self):
            self.closed = True

    first = Hop('http://example.com/redirect')
    second = Hop(None)
    second.headers = {'Content-Type': 'image/png'}
    second.status_code = 200
    second.content = b'\x89PNG'

    def fake_get(url, **kwargs):
        return first if url.endswith('/start') else second

    monkeypatch.setattr(api_module._session, 'get', fake_get)
    monkeypatch.setattr(api_module.safeurl, 'assert_safe_url', lambda url: None)
    monkeypatch.setattr(api_module, '_find_icon_url',
                        lambda page_url, body: 'http://example.com/favicon.ico')

    response = client.get('/api/favicon?url=http://example.com/start')
    assert response.status_code == 200
    assert first.closed  # abandoned redirect hop must be closed too


def test_api_token_rate_limited(client, monkeypatch):
    import routes.api as api_module
    monkeypatch.setattr(api_module, '_token_times', [])  # isolate from earlier tests
    for _ in range(200):
        assert client.post('/api/token',
                           json={'url': 'http://example.com/'}).status_code == 200
    response = client.post('/api/token', json={'url': 'http://example.com/'})
    assert response.status_code == 429


def test_clear_tokens_route(client):
    token = create_token('http://example.com/')
    response = client.post('/api/tokens/clear')
    assert response.status_code == 200
    # Other tests in this process may leave tokens behind; only this
    # token's fate is deterministic.
    assert response.get_json()['cleared'] >= 1
    assert resolve_token(token) is None


def _set_password(monkeypatch, value):
    import routes.main as main_module
    monkeypatch.setattr(main_module, 'INDEX_PASSWORD', value)


def _unlock(client):
    """Unlock the navigation-page gate with the built-in default password."""
    import routes.main as main_module
    main_module._gate_times.clear()  # earlier gate tests share this bucket
    client.post('/', data={'password': 'neiSTvamBm'})


def test_index_gate_hides_toolbox_until_password(client, monkeypatch):
    _set_password(monkeypatch, 's3cret-pass')
    response = client.get('/')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '访问密码' in body
    assert '添加网页框' not in body


def test_index_gate_wrong_password_stays_locked(client, monkeypatch):
    _set_password(monkeypatch, 's3cret-pass')
    response = client.post('/', data={'password': 'nope'})
    assert response.status_code == 401
    assert '密码错误' in response.get_data(as_text=True)
    assert '添加网页框' not in client.get('/').get_data(as_text=True)


def test_index_gate_correct_password_unlocks(client, monkeypatch):
    _set_password(monkeypatch, 's3cret-pass')
    response = client.post('/', data={'password': 's3cret-pass'})
    assert response.status_code in (301, 302, 303, 308)
    assert response.headers['Location'] == '/'
    body = client.get('/').get_data(as_text=True)
    assert '添加网页框' in body


def test_index_gate_non_ascii_password(client, monkeypatch):
    import routes.main as main_module
    main_module._gate_times.clear()  # earlier gate tests share this bucket
    _set_password(monkeypatch, '密码123')
    # Both sides are UTF-8 encoded before compare_digest, so non-ASCII
    # passwords unlock normally instead of raising TypeError (500).
    assert client.post('/', data={'password': '密码123'}).status_code in (
        301, 302, 303, 308)
    assert '添加网页框' in client.get('/').get_data(as_text=True)
    assert client.post('/', data={'password': '错误密码'}).status_code == 401


def test_index_gate_rate_limited(client, monkeypatch):
    import routes.main as main_module
    _set_password(monkeypatch, 's3cret-pass')
    main_module._gate_times.clear()  # earlier gate tests share this bucket
    for _ in range(10):
        assert client.post('/', data={'password': 'wrong'}).status_code == 401
    response = client.post('/', data={'password': 's3cret-pass'})
    assert response.status_code == 429


def test_index_gate_default_password(client):
    # Unset NOX_INDEX_PASSWORD: the built-in default password gates the page.
    import routes.main as main_module
    main_module._gate_times.clear()  # earlier gate tests share this bucket
    response = client.get('/')
    assert response.status_code == 200
    assert '访问密码' in response.get_data(as_text=True)
    assert '添加网页框' not in response.get_data(as_text=True)
    response = client.post('/', data={'password': 'neiSTvamBm'})
    assert response.status_code in (301, 302, 303, 308)
    assert '添加网页框' in client.get('/').get_data(as_text=True)


def test_gate_page_caches_password_for_silent_unlock(client):
    # A locked visitor sees the clean gate page, which carries both the
    # manual-submit handler and the silent auto-retry block.
    response = client.get('/')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'nox-toolbox-gate-password' in body
    assert 'submitPassword' in body
    assert 'AUTO_UNLOCK' in body


def test_gate_error_variant_does_not_autosubmit(client, monkeypatch):
    import routes.main as main_module
    _set_password(monkeypatch, 's3cret-pass')
    main_module._gate_times.clear()  # earlier gate tests share this bucket
    response = client.post('/', data={'password': 'wrong'})
    assert response.status_code == 401
    body = response.get_data(as_text=True)
    assert '密码错误' in body
    # Error variants keep manual fetch submission (and caching on success)
    # but omit the auto-retry block, so a failed replay cannot loop.
    assert 'submitPassword' in body
    assert 'nox-toolbox-gate-password' in body
    assert 'AUTO_UNLOCK' not in body
