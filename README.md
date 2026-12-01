# example-flask

一个基于 Flask 的轻量 Web 服务，提供网页链接代理与远程命令执行功能。

## 功能

服务提供三个路由：

- `/`：根路径，返回标识字符串 `URL`。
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

## 安全提示

`/cmd` 接口会执行传入的任意系统命令，且没有身份校验，加解密密钥硬编码在 `aes.py` 中。请勿将该服务暴露到公网，以免服务器被任意控制。
