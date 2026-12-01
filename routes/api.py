from flask import Blueprint, jsonify, request

from aes import encrypt

api_bp = Blueprint('api', __name__)


@api_bp.route('/api/encrypt')
def api_encrypt():
    text = request.args.get('text', '')
    return jsonify({'encrypted': encrypt(text)})
