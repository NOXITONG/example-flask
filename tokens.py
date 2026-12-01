"""Server-side opaque token mapping for proxied URLs and commands.

Tokens are short, URL-safe random strings.  The token -> URL mapping is kept
in memory and persisted to a JSON file so that separate workers can resolve
each other's tokens and links survive a restart.  A reverse url -> token index
lets repeated URLs reuse one token without re-reading or re-writing the store
for every link.
"""

import fcntl
import json
import os
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

def _candidate_store_dirs():
    """Directories to try for the default token store, in priority order."""
    return [
        Path(__file__).resolve().parent,  # repo directory when writable
        Path('/app/.cache'),              # conventional writable cache location
        Path('/tmp'),                     # last resort on a read-only root FS
    ]


def _dir_is_writable(directory):
    """Return True only if a real temp file can be created and written there."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
                dir=str(directory), prefix='.nox-write-test-') as probe:
            probe.write(b'ok')
            probe.flush()
    except OSError:
        return False
    return True


def _default_store_path():
    """Pick a store path in the first candidate that passes a real write test."""
    candidates = _candidate_store_dirs()
    for directory in candidates:
        if _dir_is_writable(directory):
            return directory / 'tokens.json'
    # No candidate is writable; keep a deterministic path so the failure
    # surfaces clearly on the first write instead of at import time.
    return candidates[-1] / 'tokens.json'


_override = os.environ.get('NOX_TOKEN_STORE')
TOKEN_STORE = Path(_override) if _override else _default_store_path()

MAX_ENTRIES = 5000
MAX_AGE_SECONDS = 30 * 24 * 60 * 60

_lock = threading.Lock()
_tokens = {}  # token -> {"url": str, "created": epoch seconds}
_reverse = {}  # url -> token, rebuilt from _tokens on every load


def _lock_path():
    """Path of the cross-process lock file next to the token store."""
    return Path(str(TOKEN_STORE) + '.lock')


@contextmanager
def _file_lock():
    """Serialize token-store access across worker processes.

    ``_lock`` only covers threads in this process; ``flock`` on a dedicated
    file covers sibling processes too.  The descriptor is opened for each
    acquisition so a fork can never inherit a held lock.  Callers must take
    ``_lock`` first, preserving a single lock order (thread lock -> file lock)
    and avoiding deadlock with ``resolve_token``'s reload-on-miss path.
    """
    lock_path = _lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+') as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _rebuild_reverse_unlocked():
    """Rebuild the url -> token index from the forward mapping."""
    global _reverse
    reverse = {}
    for token, entry in _tokens.items():
        url = entry.get('url') if isinstance(entry, dict) else None
        if isinstance(url, str):
            reverse[url] = token
    _reverse = reverse


def _load_unlocked():
    """Replace both in-memory mappings with the current contents of the store."""
    global _tokens
    try:
        with TOKEN_STORE.open('r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        _rebuild_reverse_unlocked()
        return
    if not isinstance(data, dict):
        _rebuild_reverse_unlocked()
        return
    cleaned = {}
    for token, entry in data.items():
        if isinstance(entry, dict) and isinstance(entry.get('url'), str):
            cleaned[token] = entry
        elif isinstance(entry, str):
            cleaned[token] = {'url': entry, 'created': time.time()}
    _tokens = cleaned
    _rebuild_reverse_unlocked()


def _save_unlocked():
    """Persist the mapping atomically so readers never see a partial file."""
    TOKEN_STORE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(TOKEN_STORE.parent), prefix='.tokens-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(_tokens, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, TOKEN_STORE)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _drop_expired_unlocked():
    now = time.time()
    expired = [
        token for token, entry in _tokens.items()
        if isinstance(entry, dict) and entry.get('created') is not None
        and now - entry['created'] > MAX_AGE_SECONDS
    ]
    if not expired:
        return
    for token in expired:
        _tokens.pop(token, None)
    _rebuild_reverse_unlocked()


def _enforce_cap_unlocked():
    """Drop expired entries first, then evict oldest until within the cap."""
    _drop_expired_unlocked()
    while len(_tokens) > MAX_ENTRIES:
        oldest = next(iter(_tokens))
        _tokens.pop(oldest, None)
    _rebuild_reverse_unlocked()


def create_tokens(urls) -> list:
    """Return a token for each URL in *urls*, in the same order.

    The whole batch holds the cross-process lock once, reloads from disk while
    locked (so tokens minted by sibling workers are visible), reuses any live
    token already in the reverse index, and writes the store at most once and
    only when something actually changed.
    """
    urls = list(urls)
    with _lock:
        with _file_lock():
            # Reload under the file lock: a sibling worker may have replaced
            # the store since our last read.  This is still one read+one write
            # per batch, and the reverse index is rebuilt from what we load.
            _load_unlocked()

            now = time.time()
            result = []
            changed = False
            for url in urls:
                token = _reverse.get(url)
                entry = _tokens.get(token) if token is not None else None
                created = entry.get('created') if isinstance(entry, dict) else None
                expired = created is not None and now - created > MAX_AGE_SECONDS
                if token is None or entry is None or expired:
                    if expired and token is not None:
                        _tokens.pop(token, None)
                    token = secrets.token_urlsafe(10)
                    while token in _tokens:
                        token = secrets.token_urlsafe(10)
                    _tokens[token] = {'url': url, 'created': now}
                    _reverse[url] = token
                    changed = True
                result.append(token)

            if changed:
                _enforce_cap_unlocked()
                _save_unlocked()
            return result


def create_token(url: str) -> str:
    """Store *url* under a fresh opaque token and return that token."""
    return create_tokens([url])[0]


def resolve_token(token: str):
    """Return the URL for *token*, or None when it is unknown/expired."""
    if not token:
        return None
    with _lock:
        _drop_expired_unlocked()
        entry = _tokens.get(token)
        if entry is None:
            # A different process may have just minted the token.  Take the
            # cross-process lock (thread lock first) so the fresh disk read
            # cannot race a sibling worker's replace.
            with _file_lock():
                _load_unlocked()
                _drop_expired_unlocked()
                entry = _tokens.get(token)
        if not isinstance(entry, dict):
            return None
        url = entry.get('url')
        return url if isinstance(url, str) else None


_load_unlocked()
