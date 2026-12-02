import base64
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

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
    monkeypatch.setattr(tokens, '_store_sig', None)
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
    # Simulate a second worker process with an empty in-memory cache.
    tokens._tokens = {}
    tokens._store_sig = None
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


def test_cap_evicts_least_recently_used(store, monkeypatch):
    """Tokens that keep being resolved survive eviction; idle ones go first.

    Regression test for the GitHub README image breakage: FIFO eviction
    dropped a loading page's own tokens as each HTML subresource minted
    newer ones, so the page's later requests hit 400.
    """
    monkeypatch.setattr(tokens, 'MAX_ENTRIES', 8)
    page = [tokens.create_token(f'https://example.com/page/{i}') for i in range(4)]
    # The browser resolves two of the page's tokens while the page loads.
    assert tokens.resolve_token(page[0]) == 'https://example.com/page/0'
    assert tokens.resolve_token(page[1]) == 'https://example.com/page/1'
    # New traffic pushes the store over the cap.
    for i in range(6):
        tokens.create_token(f'https://example.com/other/{i}')
    assert len(tokens._tokens) == 8
    # Hot tokens (resolved) survive; the idle ones from the same page are gone.
    assert tokens.resolve_token(page[0]) == 'https://example.com/page/0'
    assert tokens.resolve_token(page[1]) == 'https://example.com/page/1'
    assert tokens.resolve_token(page[2]) is None
    assert tokens.resolve_token(page[3]) is None


def test_clear_tokens_empties_store(store):
    first = tokens.create_token(ASCII_URL)
    second = tokens.create_token(CHINESE_URL)
    assert len(tokens._tokens) == 2
    cleared = tokens.clear_tokens()
    assert cleared == 2
    assert tokens._tokens == {}
    assert tokens._reverse == {}
    assert tokens.resolve_token(first) is None
    assert tokens.resolve_token(second) is None
    with store.open(encoding='utf-8') as handle:
        assert json.load(handle) == {}
    # The store stays usable after a clear.
    assert tokens.resolve_token(tokens.create_token(ASCII_URL)) == ASCII_URL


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
    tokens._store_sig = None
    assert tokens.create_token(ASCII_URL) == token


_CHILD_SCRIPT = '''
import os
import sys
import time

import tokens

worker = int(os.environ['WORKER_ID'])
count = int(os.environ['TOKEN_COUNT'])
worker_count = int(os.environ['WORKER_COUNT'])
barrier_dir = os.environ['BARRIER_DIR']

# Line every process up so their read-modify-write windows overlap.
marker = os.path.join(barrier_dir, 'ready-' + str(worker))
with open(marker, 'w'):
    pass
deadline = time.time() + 10
while sum(
    os.path.exists(os.path.join(barrier_dir, 'ready-' + str(i)))
    for i in range(worker_count)
) < worker_count:
    if time.time() > deadline:
        raise RuntimeError('worker barrier timed out')
    time.sleep(0.001)

for i in range(count):
    tokens.create_tokens(['https://example.com/process-%d/%d' % (worker, i)])
    # Widen the window between batches: without a cross-process lock each
    # worker would keep overwriting a stale snapshot of the store.
    time.sleep(0.005)
'''


def test_create_tokens_across_processes_no_token_loss(store, tmp_path):
    """Separate processes with separate module state must not lose tokens."""
    repo_root = Path(tokens.__file__).resolve().parent
    script = tmp_path / 'child_create_tokens.py'
    script.write_text(_CHILD_SCRIPT, encoding='utf-8')

    worker_count = 4
    per_worker = 10
    barrier_dir = tmp_path / 'barrier'
    barrier_dir.mkdir()
    env = dict(os.environ)
    env['NOX_TOKEN_STORE'] = str(store)
    env['PYTHONPATH'] = os.pathsep.join(
        [str(repo_root), env.get('PYTHONPATH', '')])
    env['WORKER_COUNT'] = str(worker_count)
    env['TOKEN_COUNT'] = str(per_worker)
    env['BARRIER_DIR'] = str(barrier_dir)

    children = []
    for worker in range(worker_count):
        child_env = dict(env, WORKER_ID=str(worker))
        children.append(subprocess.Popen(
            [sys.executable, str(script)],
            env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        ))
    for worker, child in enumerate(children):
        _, stderr = child.communicate(timeout=60)
        assert child.returncode == 0, 'worker %d failed: %s' % (worker, stderr)

    data = json.loads(store.read_text(encoding='utf-8'))
    assert len(data) == worker_count * per_worker
    expected = {
        'https://example.com/process-%d/%d' % (worker, i)
        for worker in range(worker_count) for i in range(per_worker)
    }
    assert {entry['url'] for entry in data.values()} == expected
    # The parent has an empty cache here, so each lookup exercises the
    # reload-on-miss path that must see tokens minted in sibling processes.
    for token, entry in data.items():
        assert tokens.resolve_token(token) == entry['url']


def test_create_tokens_threaded_no_lost_updates(store):
    """Concurrent threads in one process must not lose each other's tokens."""
    thread_count = 8
    per_thread = 10
    barrier = threading.Barrier(thread_count)
    created_by_thread = {}

    def worker(index):
        barrier.wait()
        urls = [
            'https://example.com/thread-%d/%d' % (index, i)
            for i in range(per_thread)
        ]
        created_by_thread[index] = tokens.create_tokens(urls)

    workers = [
        threading.Thread(target=worker, args=(index,))
        for index in range(thread_count)
    ]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=30)
        assert not thread.is_alive(), 'worker thread did not finish'

    data = json.loads(store.read_text(encoding='utf-8'))
    assert len(data) == thread_count * per_thread
    for index, created in created_by_thread.items():
        assert len(created) == per_thread
        for i, token in enumerate(created):
            url = 'https://example.com/thread-%d/%d' % (index, i)
            assert data[token]['url'] == url
            assert tokens.resolve_token(token) == url


def test_token_store_override_is_honored(tmp_path):
    """An explicit NOX_TOKEN_STORE wins over the read-only FS fallback."""
    override = tmp_path / 'custom-store.json'
    env = dict(os.environ)
    env['NOX_TOKEN_STORE'] = str(override)
    repo_root = Path(tokens.__file__).resolve().parent
    env['PYTHONPATH'] = os.pathsep.join(
        [str(repo_root), env.get('PYTHONPATH', '')])
    result = subprocess.run(
        [sys.executable, '-c', 'import tokens; print(tokens.TOKEN_STORE)'],
        env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(override)


def test_default_store_falls_back_to_writable_dir(monkeypatch, tmp_path):
    """A non-writable candidate is skipped in favor of the first writable one."""
    blocked_parent = tmp_path / 'not-a-directory'
    blocked_parent.write_text('occupied', encoding='utf-8')
    blocked = blocked_parent / 'tokens'      # mkdir fails: parent is a file
    writable = tmp_path / 'cache'
    monkeypatch.setattr(
        tokens, '_candidate_store_dirs', lambda: [blocked, writable])
    assert not tokens._dir_is_writable(blocked)
    assert tokens._dir_is_writable(writable)

    chosen = tokens._default_store_path()
    assert chosen == writable / 'tokens.json'

    # Keep flock/atomic-write behavior working through the fallback path.
    monkeypatch.setattr(tokens, 'TOKEN_STORE', chosen)
    monkeypatch.setattr(tokens, '_tokens', {})
    monkeypatch.setattr(tokens, '_reverse', {})
    token = tokens.create_token(ASCII_URL)
    assert tokens.resolve_token(token) == ASCII_URL
    assert chosen.exists()
