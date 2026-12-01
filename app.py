from datetime import datetime

from flask import Flask

from errors import register_error_handlers
from routes.api import api_bp
from routes.cmd import cmd_bp
from routes.main import main_bp
from routes.proxy import proxy_bp


def create_app():
    app = Flask(__name__)
    app.config["START_TIME"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    app.json.ensure_ascii = False

    app.register_blueprint(main_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(proxy_bp)
    app.register_blueprint(cmd_bp)
    register_error_handlers(app)
    return app


app = create_app()

if __name__ == "__main__":
    app.run()
