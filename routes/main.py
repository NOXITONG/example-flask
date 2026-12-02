from flask import Blueprint, current_app, make_response, render_template

from config import VERSION

main_bp = Blueprint('main', __name__)


@main_bp.route('/')
def index():
    resp = make_response(render_template('index.html',
                           version=VERSION,
                           start_time=current_app.config['START_TIME']))
    resp.headers['Cache-Control'] = 'no-cache'
    return resp
