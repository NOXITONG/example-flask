import os
import tempfile

# Set the store before importing the app: tokens.py loads the path at import.
_TOKEN_DIR = tempfile.mkdtemp(prefix='nox-token-tests-')
os.environ['NOX_TOKEN_STORE'] = os.path.join(_TOKEN_DIR, 'tokens.json')

import pytest

import safeurl
from app import create_app


@pytest.fixture(autouse=True)
def _allow_unresolvable_test_hosts(monkeypatch):
    """Tests use fake hosts (upstream.example, cdn.example.com) that do not
    resolve, so let DNS failures through while keeping every other guard
    (loopback/private/metadata literal IPs, missing hostname) enforced."""
    real = safeurl.assert_safe_url

    def lenient(url):
        try:
            real(url)
        except ValueError as exc:
            if str(exc) != 'dns lookup failed':
                raise

    monkeypatch.setattr(safeurl, 'assert_safe_url', lenient)


@pytest.fixture(autouse=True)
def _deterministic_http_session(monkeypatch):
    """Give the (single-threaded) test run one predictable Session.

    Production builds a per-thread Session through ``_get_session()``; the
    existing tests monkeypatch ``_session.get`` on the proxy/api modules. Route
    both through the same object so those monkeypatches keep intercepting
    every outbound request without editing every test individually.
    """
    import requests

    import routes.api as api_module
    import routes.proxy as proxy_module

    session = requests.Session()
    monkeypatch.setattr(proxy_module, '_session', session, raising=False)
    monkeypatch.setattr(api_module, '_session', session, raising=False)
    monkeypatch.setattr(proxy_module, '_get_session', lambda: session)
    monkeypatch.setattr(api_module, '_get_session', lambda: session)


@pytest.fixture
def app():
    application = create_app()
    application.config['TESTING'] = True
    return application


@pytest.fixture
def client(app):
    return app.test_client()
