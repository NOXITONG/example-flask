import os
import tempfile

# Set the store before importing the app: tokens.py loads the path at import.
_TOKEN_DIR = tempfile.mkdtemp(prefix='nox-token-tests-')
os.environ['NOX_TOKEN_STORE'] = os.path.join(_TOKEN_DIR, 'tokens.json')

import pytest

from app import create_app


@pytest.fixture
def app():
    application = create_app()
    application.config['TESTING'] = True
    return application


@pytest.fixture
def client(app):
    return app.test_client()
