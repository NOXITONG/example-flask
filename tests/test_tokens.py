import base64
import json

import pytest

import tokens

ASCII_URL = 'https://example.com/search?q=hello&lang=en'
CHINESE_URL = 'https://例子.测试/搜索?关键词=中文'


@pytest.fixture
def store(monkeypatch, tmp_path):
    """Give each test its own token store and a clean in-memory cache."""
    path = tmp_path / 'tokens.json'
    monkeypatch.setattr(tokens, 'TOKEN_STORE', path)
    monkeypatch.setattr(tokens, '_tokens', {})
    monkeypatch.setattr(tokens, '_reverse', {})
    return path


@pytest.fixture
def save_calls(monkeypatch):
    """Count calls to the token-store's atomic save routine."""
    calls = []
    original = tokens._save_unlocked

    def counted():
        calls.append(1)
        original()

    monkeypatch.setattr(tokens, '_save_unlocked', counted)
    return calls


@pytest.mark.parametrize('url', [ASCII_URL, CHINESE_URL])
def test_create_resolve_roundtrip(store, url):
    token = tokens.create_token(url)
    assert token != url
    assert tokens.resolve_token(token) == url


@pytest.mark.parametrize('url', [ASCII_URL, CHINESE_URL])
def test_token_is_opaque(store, url):
    token = tokens.create_token(url)
    assert url not in token
    assert not any(ch in token for ch in '/+=')
    for padding in ('', '=', '==', '==='):
        try:
            decoded = base64.b64decode(token + padding, validate=True).decode('utf-8')
        except Exception:
            continue
        assert url not in decoded


def test_token_store_is_persisted(store):
    token = tokens.create_token(ASCII_URL)
    assert store.exists()
    with store.open(encoding='utf-8') as handle:
        data = json.load(handle)
    assert token in data
    assert data[token]['url'] == ASCII_URL


def test_resolve_reloads_after_fresh_in_memory_state(store):
    token = tokens.create_token(ASCII_URL)
    # Simulate a second gunicorn worker with an empty in-memory cache.
    tokens._tokens = {}
    assert tokens.resolve_token(token) == ASCII_URL


@pytest.mark.parametrize('token', ['missing-token', '', None])
def test_missing_token_returns_none(store, token):
    assert tokens.resolve_token(token) is None


def test_fifo_cap_evicts_oldest(store, monkeypatch):
    assert tokens.MAX_ENTRIES == 5000
    monkeypatch.setattr(tokens, 'MAX_ENTRIES', 8)
    created = [tokens.create_token(f'https://example.com/{i}') for i in range(10)]
    assert len(tokens._tokens) == 8
    assert tokens.resolve_token(created[0]) is None
    assert tokens.resolve_token(created[1]) is None
    assert tokens.resolve_token(created[-1]) == 'https://example.com/9'
    with store.open(encoding='utf-8') as handle:
        assert len(json.load(handle)) == 8


def test_expired_token_is_not_resolved(store, monkeypatch):
    token = tokens.create_token(ASCII_URL)
    monkeypatch.setattr(tokens, 'MAX_AGE_SECONDS', -1)
    assert tokens.resolve_token(token) is None


def test_create_tokens_batch_saves_once(store, save_calls):
    urls = [f'https://example.com/batch/{i}' for i in range(10)]
    created = tokens.create_tokens(urls)
    assert len(created) == 10
    assert len(set(created)) == 10
    assert [tokens.resolve_token(token) for token in created] == urls
    assert len(save_calls) == 1


def test_create_tokens_reuses_token_across_calls(store, save_calls):
    first = tokens.create_tokens([ASCII_URL])
    second = tokens.create_tokens([ASCII_URL])
    third = tokens.create_tokens([ASCII_URL, ASCII_URL])
    assert first == second
    assert third == first * 2
    assert len(save_calls) == 1  # only the first call minted anything


def test_create_tokens_mixed_batch_saves_once(store, save_calls):
    existing = tokens.create_tokens([ASCII_URL])[0]
    save_calls.clear()

    fresh = [f'https://example.com/mixed/{i}' for i in range(3)]
    created = tokens.create_tokens([fresh[0], ASCII_URL, fresh[1],
                                    ASCII_URL, fresh[2]])
    assert created[1] == created[3] == existing
    assert len(set(created)) == 4
    assert len(save_calls) == 1


def test_create_tokens_rebuilds_reverse_index_on_reload(store):
    token = tokens.create_token(ASCII_URL)
    # Simulate a fresh worker that has not loaded the store yet.
    tokens._tokens = {}
    tokens._reverse = {}
    assert tokens.create_token(ASCII_URL) == token
