# example-flask

一个基于 Flask 的轻量 Web 服务，提供网页链接代理与远程命令执行功能。

## 功能

服务提供七个路由：

- `/`：导航页「NOX工具箱」。以卡片形式展示网页，支持新增、编辑、删除；卡片显示别名、分类和站点图标（加载失败时回退为随机色字母图标）。支持按别名搜索、按分类筛选、拖拽排序和深色模式；点击卡片时显示加载状态，跳转到对应的代理地址。
- `/api/token`：令牌接口。接收 JSON 请求体 `{"url": "..."}`（`POST`），返回 `{"token": "..."}`，供导航页生成跳转链接。缺少或非法的 `url` 返回 400。
- `/api/favicon`：站点图标接口。传入明文 `url` 参数，抓取站点图标并返回图片（带一天缓存）；带 SSRF 防护，失败时返回 SVG 字母图标。
- `/healthz`：健康检查接口。返回 `{"status": "ok"}`（HTTP 200），不访问网络或数据库，可用于存活探测。
- `/url`：网页代理接口。接收 `t=<token>` 参数，解析出真实地址后由服务端抓取页面，并把页面中所有链接改写为经本服务中转的 `/url?t=<token>` 链接，再返回给客户端。令牌无效或已过期返回 400；目标地址命中 SSRF 防护（内网/环回/元数据地址）返回 403。
- `/cmd`：远程命令执行接口。接收 `t=<token>` 参数，解析出命令后在本机执行，并返回进程列表。令牌无效或已过期返回 400。
- `/<path>`：SPA 子资源兜底路由。未被上述精确路由匹配的路径（如 SPA 直接请求的 `/_next/static/...`、`/api/v1/...`）会按 Cookie 或 Referer 中的 `t=` 令牌，转发到同一上游站点的根路径；没有有效令牌或上游不安全时返回统一 404/403 页面。

代理 HTML 时会写入 `nox_upstream` Cookie（1 天，SameSite=Lax，HttpOnly）。所有出站请求（`/url`、兜底路由、favicon）都经过同一套 SSRF 防护：仅允许 http/https，且主机名解析结果不得落在环回、私网或云元数据地址段。代理请求复用同一个 `requests.Session`，对同一上游免重复 TCP/TLS 握手。非 HTML 资源（JS/CSS/图片等）原样透传：上游声明了 `Content-Length` 且未超上限时按块流式转发，不整包缓冲；声明长度超限直接拒绝（502），未声明长度则边读边限流（HTML 上限 5MB，其他 10MB）。favicon 与代理的流式响应读取完毕（或重定向跳过后）都会关闭，连接归还连接池复用。旧格式链接（`?url=U2FsdGVkX1...` 或 `?cmd=...`）现在返回 400 提示，请从工具箱重新打开。

## 技术栈

- Web 框架：Flask 3.1.3，通过 waitress 启动（单进程、16 线程，监听 `PORT` 环境变量，默认 8080）
- 网络请求：requests（页面代理复用单例 Session）
- 页面解析：lxml（favicon 发现与代理 HTML 改写共用，BeautifulSoup 仅测试依赖）
- 令牌映射：服务端随机令牌（`secrets.token_urlsafe`），映射持久化到 `tokens.json`（紧凑 JSON 分隔符，文件更小）；最多 5000 条、FIFO 淘汰，超过 30 天的条目按需清理；文件 stat 签名未变时跳过整文件重解析
- SSRF 防护：`safeurl.assert_safe_url` 统一校验所有出站 URL

## 目录结构

```
app.py            应用工厂（gzip、蓝图注册）
safeurl.py        出站 URL 的 SSRF 校验（favicon 与代理共用）
tokens.py         服务端令牌映射（生成、解析、持久化）
config.py         版本号与请求超时等常量
errors.py         统一错误页
routes/           main（导航页）、api（令牌/favicon/健康检查）、
                  proxy（页面代理与 SPA 兜底）、cmd（远程命令）
templates/        index.html（导航页）、error.html（错误页）
tests/            pytest 用例
requirements.txt  运行时依赖
requirements-dev.txt  测试依赖（pytest）
Procfile          进程启动配置
freeze_pip.py     依赖冻结辅助脚本（仅回写运行时依赖）
```

## 部署

安装依赖并启动服务：

```bash
pip install -r requirements.txt
waitress-serve --listen=*:${PORT:-8080} --threads=16 app:app
```

`Procfile` 使用同一命令，通过 `sh -c` 让 `${PORT:-8080}` 在运行时展开。开发模式下也可直接运行 `python app.py`。

waitress 以**单进程 + 线程池**方式运行，没有 gunicorn 的控制 socket，也不会在只读文件系统上创建 `/root/.gunicorn/gunicorn.ctl`；无需 `gunicorn.conf.py` 一类的多 worker 配置。端口完全由 `PORT` 决定，不设置时回退到 8080。

令牌映射默认保存在**第一个可写的候选目录**下的 `tokens.json`（已加入 `.gitignore`，不会提交）。候选顺序为：仓库目录 → `/app/.cache` → `/tmp`，启动时以真实写文件测试探测，以适配 Hostless 的只读根文件系统。可通过环境变量 `NOX_TOKEN_STORE` 强制指定路径，跳过探测，例如：

```bash
NOX_TOKEN_STORE=/var/lib/nox/tokens.json waitress-serve --listen=*:8080 --threads=16 app:app
```

若多进程或多容器同时运行，令牌存储必须位于**共享文件系统**上，否则各进程看到的映射不一致，部分链接会失效。此时应把 `NOX_TOKEN_STORE` 指向挂载的共享卷（例如上面的 `/var/lib/nox/tokens.json`）。写入由 `flock`（锁文件 `<NOX_TOKEN_STORE>.lock`）串行化，可保护同一主机上的多个进程；`flock` 不保证跨主机互斥，多主机场景需要后端存储自身支持并发写入。

注意：令牌是服务端随机生成的，服务重启后 `tokens.json` 仍在则链接继续有效；删除该文件会使已有链接失效。旧的 AES 加密书签不再可用，需要重新添加。

## 测试

安装运行时与测试依赖后运行全部 pytest 用例：

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

## 安全提示

`/cmd` 接口会执行传入的任意系统命令，且没有身份校验。请勿将该服务暴露到公网，以免服务器被任意控制。`tokens.json` 以明文保存 URL 与命令，请限制其文件权限；旧的 AES 加密链接已不再被支持。
