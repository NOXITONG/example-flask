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
    """Directories to try for the default token store, in priority order.

    Priority: repo dir (for dev/local deploys) -> /app/.cache (conventional
    writable cache) -> /tmp (fallback on read-only root FS).
    """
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
_CLEANUP_INTERVAL = 60  # seconds between full expiry sweeps

_lock = threading.Lock()
_tokens = {}  # token -> {"url": str, "created": epoch, "accessed": epoch}
_reverse = {}  # url -> token, maintained incrementally
_last_cleanup_time = 0.0
# Cheap identity of the on-disk store; skipping a reload when this matches
# avoids re-parsing the whole JSON file on every proxied page.
_store_sig = None


def _store_signature():
    """Return (mtime_ns, size, inode) of the store file, or None if unreadable."""
    try:
        stat = TOKEN_STORE.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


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


def _is_expired(entry, now=None):
    """Check whether a single token entry has aged out."""
    if not isinstance(entry, dict):
        return False
    created = entry.get('created')
    if created is None:
        return False
    now = time.time() if now is None else now
    return now - created > MAX_AGE_SECONDS


def _access_time(entry):
    """Return the last-access epoch of *entry*, falling back to creation.

    Entries written by older versions have no ``accessed`` field; treating
    their creation time as access time keeps them evicted in creation order,
    which matches the old FIFO behaviour for stale data.
    """
    accessed = entry.get('accessed')
    if isinstance(accessed, (int, float)):
        return accessed
    created = entry.get('created')
    return created if isinstance(created, (int, float)) else 0.0


def _remove_reverse_for(token, entry):
    """Remove the reverse-index entry for *token* if it still points at it."""
    if not isinstance(entry, dict):
        return
    url = entry.get('url')
    if isinstance(url, str) and _reverse.get(url) == token:
        _reverse.pop(url, None)


def _rebuild_reverse_unlocked():
    """Rebuild the url -> token index from the forward mapping.

    Only called on initial load; day-to-day updates are incremental.
    """
    global _reverse
    reverse = {}
    for token, entry in _tokens.items():
        url = entry.get('url') if isinstance(entry, dict) else None
        if isinstance(url, str):
            reverse[url] = token
    _reverse = reverse


def _load_unlocked():
    """Replace both in-memory mappings with the current contents of the store."""
    global _tokens, _store_sig
    try:
        with TOKEN_STORE.open('r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        # Log the failure reason for debugging (e.g. corrupted file).
        import logging
        logging.warning('token store load failed: %s', exc)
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
    _store_sig = _store_signature()


def _save_unlocked():
    """Persist the mapping atomically so readers never see a partial file."""
    global _store_sig
    TOKEN_STORE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(TOKEN_STORE.parent), prefix='.tokens-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(_tokens, handle, ensure_ascii=False,
                      separators=(',', ':'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, TOKEN_STORE)
        _store_sig = _store_signature()
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _maybe_drop_expired_unlocked():
    """Periodically sweep expired tokens (at most once per _CLEANUP_INTERVAL).

    Between sweeps, individual expiry is still checked in resolve_token and
    create_tokens so a stale token is never served even if the sweep hasn't
    run yet.
    """
    global _last_cleanup_time
    now = time.time()
    if now - _last_cleanup_time < _CLEANUP_INTERVAL:
        return
    _last_cleanup_time = now
    expired = [
        token for token, entry in _tokens.items()
        if _is_expired(entry, now)
    ]
    for token in expired:
        entry = _tokens.pop(token, None)
        _remove_reverse_for(token, entry)


def _enforce_cap_unlocked():
    """Drop expired entries first, then evict least-recently-used to fit the cap.

    Eviction is by last access, not insertion order: while a page is loading
    its own tokens keep getting resolved (and therefore touched), so they stay
    hot, whereas tokens from abandoned pages go cold and are the ones dropped.
    FIFO eviction could evict a page's own tokens mid-load as each HTML
    subresource minted newer ones, breaking the page's images.
    """
    _maybe_drop_expired_unlocked()
    while len(_tokens) > MAX_ENTRIES:
        lru_token = min(_tokens, key=lambda t: _access_time(_tokens[t]))
        entry = _tokens.pop(lru_token, None)
        _remove_reverse_for(lru_token, entry)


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
            # Reload under the file lock only when the file actually changed
            # since our last read: a sibling worker may have replaced the
            # store, but most pages hit tokens we already have, so the stat
            # signature skips the full JSON re-parse in the common case.
            if _store_sig != _store_signature():
                _load_unlocked()

            now = time.time()
            result = []
            changed = False
            for url in urls:
                token = _reverse.get(url)
                entry = _tokens.get(token) if token is not None else None
                expired = _is_expired(entry, now) if entry is not None else False
                if token is None or entry is None or expired:
                    if expired and token is not None:
                        _tokens.pop(token, None)
                    token = secrets.token_urlsafe(10)
                    while token in _tokens:
                        token = secrets.token_urlsafe(10)
                    _tokens[token] = {'url': url, 'created': now,
                                      'accessed': now}
                    _reverse[url] = token
                    changed = True
                else:
                    # A reused token is being used right now; keep it hot.
                    entry['accessed'] = now
                result.append(token)

            if changed:
                _enforce_cap_unlocked()
                _save_unlocked()
            return result


def create_token(url: str) -> str:
    """Store *url* under a fresh opaque token and return that token."""
    return create_tokens([url])[0]


def clear_tokens():
    """Drop every token: in-memory mappings, reverse index, and the store file.

    Used by the navigation page's clear button. Returns how many entries
    were dropped. The store is rewritten as an empty mapping (rather than
    deleted) so the stat-signature reload logic keeps working unchanged.
    """
    with _lock:
        with _file_lock():
            count = len(_tokens)
            _tokens.clear()
            _reverse.clear()
            _save_unlocked()
            return count


def resolve_token(token: str):
    """Return the URL for *token*, or None when it is unknown/expired."""
    if not token:
        return None
    with _lock:
        _maybe_drop_expired_unlocked()
        entry = _tokens.get(token)
        if entry is not None and _is_expired(entry):
            _tokens.pop(token, None)
            _remove_reverse_for(token, entry)
            entry = None
        if entry is None:
            # A different process may have just minted the token.  Take the
            # cross-process lock (thread lock first) so the fresh disk read
            # cannot race a sibling worker's replace; the stat signature
            # skips the re-parse when nothing changed on disk.
            with _file_lock():
                if _store_sig != _store_signature():
                    _load_unlocked()
                _maybe_drop_expired_unlocked()
                entry = _tokens.get(token)
                if entry is not None and _is_expired(entry):
                    _tokens.pop(token, None)
                    _remove_reverse_for(token, entry)
                    entry = None
        if not isinstance(entry, dict):
            return None
        # A successful resolve means the token is hot; refresh its access
        # time so LRU eviction keeps loading pages' tokens and drops idle ones.
        entry['accessed'] = time.time()
        url = entry.get('url')
        return url if isinstance(url, str) else None


_load_unlocked()
