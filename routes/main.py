import secrets
import threading
import time

from flask import (Blueprint, current_app, make_response, redirect,
                   render_template, request, session)

from config import INDEX_PASSWORD, VERSION

main_bp = Blueprint('main', __name__)

# The index page is fully static for the lifetime of an app instance
# (version and start time are fixed at startup), so render it once per
# app and reuse the bytes instead of re-running Jinja on every request.
_INDEX_CACHE_KEY = '_index_cache'

# Simple token-bucket rate limiter for the gate's POST: 10 attempts/minute,
# so an online brute-force attack against the fixed password is throttled.
_GATE_RATE_LIMIT = 10
_GATE_RATE_WINDOW = 60
_gate_times = []
_gate_lock = threading.Lock()

# Pre-allocate a small buffer for gate times to avoid frequent list resizing.
# This is a minor optimization: the list is small (< 10 items) most of the time.

# Gate pages differ only by the error message, which comes from a fixed set
# of server-controlled strings, so render each variant once instead of
# re-running Jinja on every locked request (the first page every visitor
# sees before unlocking).
_gate_cache = {}


def _gate_page(error):
    """Return the cached gate page for *error* (rendered once per variant)."""
    body = _gate_cache.get(error)
    if body is None:
        body = render_template('gate.html', error=error)
        _gate_cache[error] = body
    return body


@main_bp.route('/')
def index():
    if INDEX_PASSWORD and not session.get('index_unlocked'):
        return _gate_page('')
    cached = current_app.config.get(_INDEX_CACHE_KEY)
    if cached is None:
        cached = render_template('index.html',
                                 version=VERSION,
                                 start_time=current_app.config['START_TIME'])
        current_app.config[_INDEX_CACHE_KEY] = cached
    resp = make_response(cached)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@main_bp.route('/', methods=['POST'])
def index_gate():
    now = time.time()
    with _gate_lock:
        # Filter out expired timestamps in-place to avoid creating a new list.
        write_idx = 0
        for read_idx in range(len(_gate_times)):
            if now - _gate_times[read_idx] < _GATE_RATE_WINDOW:
                _gate_times[write_idx] = _gate_times[read_idx]
                write_idx += 1
        del _gate_times[write_idx:]
        if len(_gate_times) >= _GATE_RATE_LIMIT:
            return _gate_page('尝试过于频繁，请一分钟后再试'), 429
        _gate_times.append(now)

    # Constant-time comparison so a wrong password cannot be timed.
    # compare_digest(str, str) raises TypeError on non-ASCII input, so
    # encode both sides as UTF-8 bytes (still constant-time).
    if not secrets.compare_digest(
            request.form.get('password', '').encode('utf-8'),
            INDEX_PASSWORD.encode('utf-8')):
        return _gate_page('密码错误'), 401
    session['index_unlocked'] = True
    session.permanent = True
    return redirect('/')
