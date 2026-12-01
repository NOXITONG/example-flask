"""Server-side opaque token mapping for proxied URLs and commands.

Tokens are short, URL-safe random strings.  The token -> URL mapping is kept
in memory and persisted to a JSON file so that separate gunicorn workers can
resolve each other's tokens.
"""

import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

TOKEN_STORE = Path(os.environ.get(
    "NOX_TOKEN_STORE", Path(__file__).resolve().parent / "tokens.json"))

MAX_ENTRIES = 5000
MAX_AGE_SECONDS = 30 * 24 * 60 * 60

_lock = threading.Lock()
_tokens = {}  # token -> {"url": str, "created": epoch seconds}


def _load_unlocked():
    """Replace the in-memory mapping with the current contents of the store."""
    global _tokens
    try:
        with TOKEN_STORE.open('r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    cleaned = {}
    for token, entry in data.items():
        if isinstance(entry, dict) and isinstance(entry.get('url'), str):
            cleaned[token] = entry
        elif isinstance(entry, str):
            cleaned[token] = {'url': entry, 'created': time.time()}
    _tokens = cleaned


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
    for token, entry in list(_tokens.items()):
        created = entry.get('created')
        if created is not None and now - created > MAX_AGE_SECONDS:
            _tokens.pop(token, None)


def create_token(url: str) -> str:
    """Store *url* under a fresh opaque token and return that token."""
    with _lock:
        # Merge in anything another worker created since our last write.
        _load_unlocked()
        token = secrets.token_urlsafe(10)
        while token in _tokens:
            token = secrets.token_urlsafe(10)
        _tokens[token] = {'url': url, 'created': time.time()}
        while len(_tokens) > MAX_ENTRIES:
            oldest = next(iter(_tokens))
            _tokens.pop(oldest, None)
        _save_unlocked()
    return token


def resolve_token(token: str):
    """Return the URL for *token*, or None when it is unknown/expired."""
    if not token:
        return None
    with _lock:
        _drop_expired_unlocked()
        entry = _tokens.get(token)
        if entry is None:
            # A different worker may hold the mapping: reload from disk.
            _load_unlocked()
            _drop_expired_unlocked()
            entry = _tokens.get(token)
        if not isinstance(entry, dict):
            return None
        url = entry.get('url')
        return url if isinstance(url, str) else None


_load_unlocked()
