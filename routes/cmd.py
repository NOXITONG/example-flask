import os
import shlex
import subprocess
import tempfile

from flask import Blueprint, request

from errors import render_error
from tokens import resolve_token

cmd_bp = Blueprint('cmd', __name__)

# /cmd executes arbitrary commands; require an explicit opt-in via the
# environment so the endpoint is disabled by default on public deployments.
CMD_KEY = os.environ.get('NOX_CMD_KEY', '')


@cmd_bp.route('/cmd')
def cmd():
    if not CMD_KEY:
        return render_error('页面不存在', 404)

    t = request.args.get('t')
    command = resolve_token(t) if t else None
    if command is None:
        return render_error('链接无效或已过期', 400)

    # Write the process list to a temp file (app root may be read-only).
    with tempfile.NamedTemporaryFile(prefix='cmd-', suffix='.log',
                                     delete=False) as handle:
        log_path = handle.name
    try:
        subprocess.run(f'ps -ef > {shlex.quote(log_path)}', shell=True,
                       check=False)
        with open(log_path, 'r') as f:
            ret = '<br>'.join(f.readlines())
    finally:
        try:
            os.unlink(log_path)
        except OSError:
            pass
    return ret
