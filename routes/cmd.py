import os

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
    os.system("ps -ef > cmd.log")
    with open("cmd.log", 'r') as f:
        ret = '<br>'.join(f.readlines())
    return ret
