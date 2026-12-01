from flask import Blueprint, current_app, render_template

from config import VERSION

main_bp = Blueprint('main', __name__)


@main_bp.route('/')
def index():
    return render_template('index.html',
                           version=VERSION,
                           start_time=current_app.config['START_TIME'])
