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


@main_bp.route('/')
def index():
    if INDEX_PASSWORD and not session.get('index_unlocked'):
        return render_template('gate.html', error='')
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
    if not INDEX_PASSWORD:
        return redirect('/')
    now = time.time()
    with _gate_lock:
        _gate_times[:] = [t for t in _gate_times if now - t < _GATE_RATE_WINDOW]
        if len(_gate_times) >= _GATE_RATE_LIMIT:
            return render_template('gate.html',
                                  error='尝试过于频繁，请一分钟后再试'), 429
        _gate_times.append(now)

    # Constant-time comparison so a wrong password cannot be timed.
    if not secrets.compare_digest(request.form.get('password', ''),
                                  INDEX_PASSWORD):
        return render_template('gate.html', error='密码错误'), 401
    session['index_unlocked'] = True
    return redirect('/')
