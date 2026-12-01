# example-flask

一个基于 Flask 的轻量 Web 服务，提供网页链接代理与远程命令执行功能。

## 功能

服务提供六个路由：

- `/`：导航页「NOX工具箱」。以卡片形式展示网页，支持新增、编辑、删除；卡片显示别名、分类和站点图标（加载失败时回退为随机色字母图标）。支持按别名搜索、按分类筛选、拖拽排序和深色模式；点击卡片时显示加载状态，跳转到对应的代理地址。
- `/api/encrypt`：加密接口。传入 `text` 参数，返回其 AES 密文，供导航页生成跳转链接。
- `/api/favicon`：站点图标接口。传入明文 `url` 参数，抓取站点图标并返回图片（带一天缓存）；带 SSRF 防护，失败时返回 SVG 字母图标。
- `/healthz`：健康检查接口。返回 `{"status": "ok"}`（HTTP 200），不访问网络或数据库，可用于存活探测。
- `/url`：网页代理接口。接收 AES 加密后的 `url` 参数，解密得到真实地址后由服务端抓取页面，并把页面中所有链接改写为经本服务中转的加密链接，再返回给客户端。
- `/cmd`：远程命令执行接口。接收 AES 加密后的 `cmd` 参数，解密后在本机执行，并返回进程列表。

## 技术栈

- Web 框架：Flask 2.2.2，通过 gunicorn 启动（监听 8080 端口）
- 网络请求：requests
- 页面解析：BeautifulSoup
- 加解密：pycryptodome（AES-CBC）
- 编码检测：chardet

## 目录结构

```
app.py            主程序与路由
aes.py            AES 加解密实现
templates/        导航页模板
requirements.txt  Python 依赖
Procfile          进程启动配置
freeze_pip.py     依赖冻结辅助脚本
```

## 部署

安装依赖并启动服务：

```bash
pip install -r requirements.txt
gunicorn -b :8080 app:app
```

开发模式下也可直接运行 `python app.py`。

## 测试

使用仓库提供的虚拟环境运行全部 pytest 用例：

```bash
/tmp/nox-venv/bin/python -m pytest -q
```

通用写法：`python -m pytest -q`。

## 安全提示

`/cmd` 接口会执行传入的任意系统命令，且没有身份校验，加解密密钥硬编码在 `aes.py` 中。请勿将该服务暴露到公网，以免服务器被任意控制。
