import html
import os
import subprocess

from flask import Blueprint, request

from errors import render_error
from tokens import resolve_token

cmd_bp = Blueprint('cmd', __name__)

# /cmd returns a fixed process list; require an explicit opt-in via the
# environment so the endpoint is disabled by default on public deployments.
CMD_KEY = os.environ.get('NOX_CMD_KEY', '')


@cmd_bp.route('/cmd')
def cmd():
    if not CMD_KEY:
        return render_error('页面不存在', 404)

    # The token only gates access; the command executed is fixed below.
    t = request.args.get('t')
    if (resolve_token(t) if t else None) is None:
        return render_error('链接无效或已过期', 400)

    # Capture stdout directly; no temp file, no shell.
    # 'ps -ef' is a common command available on most Unix-like systems.
    result = subprocess.run(['ps', '-ef'], capture_output=True,
                           text=True, check=False)
    return '<br>'.join(html.escape(line) for line in result.stdout.splitlines())
