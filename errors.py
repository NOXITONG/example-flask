from flask import render_template


def render_error(message, code=500):
    return render_template('error.html', message=message, code=code), code


def register_error_handlers(app):
    @app.errorhandler(404)
    def page_not_found(e):
        return render_error('页面不存在', 404)

    @app.errorhandler(500)
    def server_error(e):
        return render_error('服务内部错误', 500)
