import os

VERSION = "1.2.0"

# Navigation-page gate: the index page requires this password before
# showing the toolbox (remembered via a signed session cookie).
# Override with NOX_INDEX_PASSWORD; when unset, the built-in default
# below applies, so the gate is always on.
INDEX_PASSWORD = os.environ.get('NOX_INDEX_PASSWORD') or 'neiSTvamBm'

# (连接超时, 读取超时) 秒 — overridable via NOX_REQUEST_TIMEOUT="5,15"
_timeout_env = os.environ.get('NOX_REQUEST_TIMEOUT', '5,15')
try:
    _t = tuple(int(x.strip()) for x in _timeout_env.split(','))
    if len(_t) == 2 and all(v > 0 for v in _t):
        REQUEST_TIMEOUT = _t
    else:
        raise ValueError
except (ValueError, AttributeError):
    REQUEST_TIMEOUT = (5, 15)

# User-Agent for outbound requests. Override with NOX_USER_AGENT.
_USER_AGENT = os.environ.get(
    'NOX_USER_AGENT',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) rv:89.0 '
    'Gecko/20100101 Firefox/89.0')

headers = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN",
}
