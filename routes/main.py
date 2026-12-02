from flask import Blueprint, current_app, make_response, render_template

from config import VERSION

main_bp = Blueprint('main', __name__)

# The index page is fully static for the lifetime of an app instance
# (version and start time are fixed at startup), so render it once per
# app and reuse the bytes instead of re-running Jinja on every request.
_INDEX_CACHE_KEY = '_index_cache'


@main_bp.route('/')
def index():
    cached = current_app.config.get(_INDEX_CACHE_KEY)
    if cached is None:
        cached = render_template('index.html',
                                 version=VERSION,
                                 start_time=current_app.config['START_TIME'])
        current_app.config[_INDEX_CACHE_KEY] = cached
    resp = make_response(cached)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp
