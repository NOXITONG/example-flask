import gzip
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from flask import Flask, request

from errors import register_error_handlers
from routes.api import api_bp
from routes.cmd import cmd_bp
from routes.main import main_bp
from routes.proxy import proxy_bp


def _setup_logging(app):
    """Configure logging to stdout so platform log collectors can capture it."""
    if not app.logger.handlers:
        handler = logging.StreamHandler()
        handler.setLevel(logging.INFO)
        formatter = logging.Formatter(
            '%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'
        )
        handler.setFormatter(formatter)
        app.logger.addHandler(handler)
        app.logger.setLevel(logging.INFO)
        app.logger.propagate = False

COMPRESSIBLE_MIMETYPES = frozenset({
    'text/html', 'text/css', 'text/plain',
    'application/javascript', 'text/javascript',
    'application/json', 'image/svg+xml',
})
MIN_COMPRESS_BYTES = 500


def _accepts_gzip():
    header = request.headers.get('Accept-Encoding', '').lower()
    # Most clients do not send gzip at all; skip the split work entirely.
    if 'gzip' not in header:
        return False
    # Quick reject: if gzip is followed by q=0, it's explicitly disabled.
    if ', gzip;q=0' in header or header.endswith(';q=0'):
        return False
    # More precise: parse tokens and check for q=0 on gzip specifically.
    for token in header.split(','):
        token = token.strip()
        if not token:
            continue
        if ';' in token:
            encoding, _, params = token.partition(';')
            encoding = encoding.strip()
            params = params.strip()
            if encoding == 'gzip' and 'q=0' in params:
                return False
            if encoding == 'gzip':
                return True
        elif token == 'gzip':
            return True
    return False


def _gzip_response(response):
    if (not _accepts_gzip()
            or 'Content-Encoding' in response.headers
            or response.mimetype not in COMPRESSIBLE_MIMETYPES
            or response.is_streamed
            or request.method == 'HEAD'):
        return response

    body = response.get_data()
    if len(body) < MIN_COMPRESS_BYTES:
        return response

    # Level 6 instead of the default 9: roughly 2-3x faster for the multi-MB
    # proxied pages, at the cost of ~1-2% larger output.
    response.set_data(gzip.compress(body, 6))
    response.headers['Content-Encoding'] = 'gzip'
    response.vary.add('Accept-Encoding')
    return response


def _security_headers(response):
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Strict-Transport-Security',
                                'max-age=31536000; includeSubDomains')
    return response


def create_app():
    app = Flask(__name__)
    # waitress logs "Serving on ..." at INFO level; some log collectors
    # (e.g. Railway) classify those lines as errors. Silence them so the
    # runtime log stays clean.
    logging.getLogger('waitress').setLevel(logging.WARNING)
    # Use UTC for the start time, then format in the desired timezone.
    # Use a fixed UTC+8 timezone for the start time display.
    app.config["START_TIME"] = datetime.now(timezone.utc).astimezone(
        timezone(timedelta(hours=8))
    ).strftime("%Y-%m-%d %H:%M:%S")
    _setup_logging(app)
    app.config['MAX_CONTENT_LENGTH'] = 64 * 1024  # 64 KB JSON body cap
    app.json.ensure_ascii = False
    # Signs the session cookie that remembers the index-page unlock; a random
    # per-instance key is fine (a restart simply asks for the password again).
    # Set NOX_SECRET_KEY to keep unlocks across restarts / multi-process deploys.
    app.secret_key = os.environ.get('NOX_SECRET_KEY') or secrets.token_urlsafe(32)

    app.register_blueprint(main_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(proxy_bp)
    app.register_blueprint(cmd_bp)
    register_error_handlers(app)
    app.after_request(_gzip_response)
    app.after_request(_security_headers)
    return app


app = create_app()

if __name__ == "__main__":
    app.run()
