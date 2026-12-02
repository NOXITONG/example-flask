from flask import render_template

# Error pages differ only by (message, code), both server-controlled constants,
# so render each variant once instead of re-running Jinja per error.
_error_cache = {}


def render_error(message, code=500):
    key = (message, code)
    body = _error_cache.get(key)
    if body is None:
        body = render_template('error.html', message=message, code=code)
        _error_cache[key] = body
    return body, code


def register_error_handlers(app):
    @app.errorhandler(400)
    def bad_request(e):
        return render_error('请求无效', 400)

    @app.errorhandler(403)
    def forbidden(e):
        return render_error('访问被拒绝', 403)

    @app.errorhandler(404)
    def page_not_found(e):
        return render_error('页面不存在', 404)

    @app.errorhandler(500)
    def server_error(e):
        return render_error('服务内部错误', 500)

    @app.errorhandler(502)
    def bad_gateway(e):
        return render_error('无法访问目标站点', 502)

    @app.errorhandler(504)
    def gateway_timeout(e):
        return render_error('目标站点响应超时，请稍后重试', 504)
