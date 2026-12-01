from urllib.parse import quote

from aes import decrypt


def test_index_returns_200(client):
    response = client.get('/')
    assert response.status_code == 200
    assert 'NOX工具箱' in response.get_data(as_text=True)


def test_healthz_returns_ok(client):
    response = client.get('/healthz')
    assert response.status_code == 200
    assert response.get_json() == {'status': 'ok'}


def test_api_encrypt_ascii_round_trip(client):
    response = client.get('/api/encrypt?text=abc')
    assert response.status_code == 200
    assert decrypt(response.get_json()['encrypted']) == 'abc'


def test_api_encrypt_chinese_url_round_trip(client):
    text = 'https://例子.测试/路径?关键词=中文'
    response = client.get('/api/encrypt?text=' + quote(text, safe=''))
    assert response.status_code == 200
    assert decrypt(response.get_json()['encrypted']) == text


def test_url_without_param_returns_unified_error(client):
    response = client.get('/url')
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert '访问失败' in body
    assert '缺少 url 参数' in body


def test_url_with_garbage_cipher_returns_unified_error(client):
    response = client.get('/url?url=' + quote('not-base64!!!'))
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert '访问失败' in body
    assert '链接解密失败' in body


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
