import os
import shlex
import tempfile

from flask import Blueprint, request

from errors import render_error
from tokens import resolve_token

cmd_bp = Blueprint('cmd', __name__)


@cmd_bp.route('/cmd')
def cmd():
    t = request.args.get('t')
    command = resolve_token(t) if t else None
    if command is None:
        return render_error('链接无效或已过期', 400)
    os.system(command)
    # The process list goes to the system temp dir: the application root is a
    # read-only filesystem on Hostless, so a relative "cmd.log" would fail.
    with tempfile.NamedTemporaryFile(prefix='cmd-', suffix='.log',
                                     delete=False) as handle:
        log_path = handle.name
    try:
        os.system(f"ps -ef > {shlex.quote(log_path)}")
        with open(log_path, 'r') as f:
            ret = '<br>'.join(f.readlines())
    finally:
        try:
            os.unlink(log_path)
        except OSError:
            pass
    return ret
