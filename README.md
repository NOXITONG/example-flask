# example-flask

一个基于 Flask 的轻量 Web 服务，提供网页链接代理与远程进程列表查看功能。

核心思路：**服务端持有「令牌 → 真实地址」的映射，浏览器只看到指向本服务的中转链接**。页面中所有链接被改写为 `/url?t=<token>`，点击后由服务端代抓上游页面并改写，形成闭环——上游地址对导航页之外完全不可见。

## 功能总览

服务提供八个路由：

| 路由 | 方法 | 作用 |
| --- | --- | --- |
| `/` | GET / POST | 导航页「NOX工具箱」：卡片式网页管理（增删改查、搜索、分类筛选、拖拽排序、深色模式），点击卡片在新标签打开代理地址；搜索同时匹配别名、URL 与分类；链接可导出/导入 JSON 文件（「导出」「导入」按钮）；「清空令牌」按钮一键清空服务端令牌存储。GET 先要求输入访问密码（默认 `neiSTvamBm`，可用 `NOX_INDEX_PASSWORD` 覆盖；POST 校验，通过后签名 Cookie 记住解锁状态） |
| `/api/token` | POST | 令牌接口。请求体 `{"url": "..."}`，返回 `{"token": "..."}`，供导航页生成跳转链接；限流 200 次/分钟（单用户场景仅防误触循环，门禁密码另有独立限流） |
| `/api/tokens/clear` | POST | 清空全部令牌（导航页按钮触发），返回 `{"cleared": <条数>}` |
| `/api/favicon` | GET | 站点图标接口。传入明文 `url`，抓取站点图标并返回图片（一天缓存），失败回退 SVG 字母图标 |
| `/healthz` | GET | 健康检查。返回 `{"status": "ok"}`，不访问网络或数据库 |
| `/url` | GET / POST | 网页代理。`t=<token>` 解析出真实地址后服务端抓取页面，改写全部链接后返回；POST 表单提交会以 POST 转发到上游（含 body 与 Content-Type） |
| `/cmd` | GET | 进程列表。`t=<token>` 仅作访问凭据校验，返回本机 `ps -ef` 的输出（默认关闭，需环境变量开启） |
| `/<path>` | GET / POST | SPA 子资源兜底路由。按 Cookie/Referer 中的令牌转发到同一上游，POST 同样透传 body 与 Content-Type |

### 导航页链接的导入与导出

链接保存在浏览器 `localStorage`，换设备或清理浏览器数据会丢失。导航页提供「导出」「导入」按钮：

- 导出：把当前全部链接写成 `nox-links.json`（格式化的 JSON），字段为 `id`、`alias`、`url`、`category`、`hue`
- 导入：读取 JSON 数组，逐条用与添加表单相同的 `normalizeUrlInput` 校验 URL（仅 http/https，非法条目跳过并计数），按 `id` 或 `url` 去重后合并进现有链接，不覆盖已有条目；完成后以 toast 报告「导入 N 条，跳过 M 条」
- 安全：所有用户可控字段在渲染时统一经过 `escapeHtml`，导入路径不绕过该转义

## 打开一个网页框的完整流程

从点击卡片到页面渲染完成，涉及令牌铸造、页面抓取、链接改写三个阶段：

```mermaid
sequenceDiagram
    participant B as 浏览器
    participant S as Flask 服务
    participant U as 上游站点

    B->>S: POST /api/token {"url": "https://example.com/"}
    S->>S: 请求体校验 + 限速（200 次/分钟）
    S->>S: create_token：铸造令牌并原子写入 tokens.json
    S-->>B: {"token": "Ab3xK9..."}

    B->>S: GET /url?t=Ab3xK9...
    S->>S: resolve_token：反查真实地址
    S->>U: GET 页面（stream=True，流式读取）
    U-->>S: HTML 字节流
    S->>S: lxml 解析 → 改写所有链接为 /url?t=... → 铸造子资源令牌（一次落盘）
    S-->>B: 改写后的 HTML + nox_upstream Cookie（1 天）

    B->>S: GET /url?t=子资源令牌（图片/JS/CSS）
    S->>U: 非 HTML 透传（声明长度未超限则流式转发）
    U-->>B: 原样字节
```

## 令牌机制

令牌是服务端生成的 URL 安全随机串（`secrets.token_urlsafe`），**单向映射**：浏览器拿到什么、令牌对应什么地址，页面里看不到任何真实地址。

```mermaid
flowchart LR
    subgraph 内存["进程内存（热路径）"]
        T["_tokens<br/>token → {url, created, accessed}"]
        R["_reverse<br/>url → token（反查索引）"]
    end
    subgraph 磁盘["磁盘（持久化）"]
        F[("tokens.json<br/>紧凑 JSON")]
        L["<store>.lock<br/>flock 跨进程互斥"]
    end
    T <-->|"增量维护"| R
    T <-->|"原子写入<br/>os.replace"| F
    L -->|"串行化写入"| F
```

关键设计：

- **反查索引**：同一 URL 重复出现时直接复用已有令牌，不重复铸造、不重复落盘
- **stat 签名跳过重载**：`(mtime_ns, size, inode)` 未变就跳过整文件 JSON 重解析——每代理一个页面省一次文件读
- **容量与过期**：最多 5000 条、按最近访问时间 LRU 淘汰（页面加载中反复解析的令牌保持活跃，被放弃页面的令牌先被淘汰）；超过 30 天的条目按需清理（60 秒一次全扫 + 每次访问的单条检查）
- **跨进程安全**：`flock` 锁文件串行化同一主机上的多进程写入；多主机需共享存储自身支持并发
- **持久化语义**：服务重启后 `tokens.json` 仍在则链接继续有效；删除文件会使已有链接失效；导航页「清空令牌」按钮或 `POST /api/tokens/clear` 会清空全部令牌（文件重写为空映射，已打开的代理链接立即失效）

## 代理改写细节

`/url` 与兜底路由共用 `fetch_and_rewrite`，按内容类型分流：

```mermaid
flowchart TD
    A[上游响应] --> B{Content-Type?}
    B -->|HTML / XHTML| C[lxml 解析]
    C --> D[删除 base 标签<br/>收集 href/src/action/srcset/data/poster<br/>改写 meta refresh 跳转<br/>跳过 script 的 src]
    D --> E[批量铸造子资源令牌<br/>一次落盘]
    E --> F[二次遍历改写<br/>序列化返回]
    B -->|text/css| G[单正则一次扫描<br/>url 与 @import]
    G --> H[批量铸造令牌<br/>保留引号风格]
    B -->|其他二进制| I{Content-Length?}
    I -->|"声明且 ≤ 10MB"| J[流式透传<br/>不整包缓冲]
    I -->|"声明且 > 10MB"| K[直接 502<br/>不读 body]
    I -->|未声明| L[边读边限流<br/>超 10MB 拒绝]
```

- POST 表单：`action` 与其它链接一样被改写为 `/url?t=<token>`，表单提交以 POST 转发到上游，body 与 Content-Type 一并带上；逐跳重定向遵循浏览器语义——301/302/303 转为 GET 并丢弃 body 与 Content-Type，307/308 保持 POST 且 body 不变
- 已知限制：**登录态 cookie 不双向转发**。上游的 `Set-Cookie` 不会写给浏览器，浏览器的 cookie 也不会带给上游（代理只写自己的 `nox_upstream` 令牌 Cookie），因此依赖会话登录的页面可能无法完成登录流程
- `srcset` 中以 `data:` 开头（大小写不敏感）的候选（如 base64 懒加载占位图）原样保留，不改写也不铸令牌，避免其自带逗号被切碎后把 payload 当相对 URL 改写；descriptor（`1x`/`2x`/`320w`）解析不变
- 流式读取（HTML、CSS、未声明 Content-Length 的二进制）中途异常时，响应对象统一在 `finally` 中关闭，避免连接池泄漏；异常走统一错误页 `无法访问目标站点`（502），不再冒泡成裸 500
- HTML 页面写入 `nox_upstream` Cookie（1 天，SameSite=Lax，HttpOnly），供 JS 发起的子资源定位上游
- `<meta http-equiv="refresh">` 的跳转 URL 会被改写：保留秒数、分号、空格与引号风格，防止自动跳转暴露上游地址并绕过代理；`<object data>` / `<video poster>` 资源属性同样纳入改写，避免指向代理域名下的错误路径
- `<script src>` 不改写：ES 模块脚本（如 GitHub 渲染 Mermaid 图所用的 `type="module"`）会按自身 URL 解析内部相对导入，改写 src 会断掉整张模块图、客户端渲染永远不执行。根路径脚本仍会落到兜底路由、由 Cookie 定位上游；绝对路径脚本直接从上游加载
- 兜底路由按优先级取令牌：Referer 中的 `t=` → `X-Nox-Upstream-Token` 头 → Cookie → 查询串 `t=`（Referer 优先避免多标签共享 Cookie 时串站），并在转发前剥掉 `t=` 防止泄漏给上游
- 旧格式链接（`?url=U2FsdGVkX1...` AES 书签、`?cmd=...`）一律返回 400 提示重新打开，不再解密执行

## SSRF 防护

所有出站请求（`/url`、兜底路由、favicon）共用 `safeurl.assert_safe_url`：

1. 仅允许 http/https 协议
2. 主机名若为 IP 字面量，直接判段；主机名则先 DNS 解析再逐条判段
3. 拒绝环回、私网、链路本地、多播、保留地址及云元数据地址（`169.254.169.254`）

favicon 与页面代理（`/url` 及兜底路由）的重定向都逐跳重新校验（favicon 最多 3 跳、页面代理最多 5 跳），防止通过 302 跳进内网；改写链接的 base 使用校验过的最终 URL，不使用可能指向内网的 `res.url`。

## 技术栈

- Web 框架：Flask 3.1.3，通过 waitress 启动（单进程、16 线程，监听 `PORT` 环境变量，默认 8080）
- 网络请求：requests（每个线程独立 Session，避免上游 Set-Cookie 在不同用户间串会话；各 Session 复用同一 HTTPAdapter 连接池，免重复 TCP/TLS 握手）
- 页面解析：lxml（favicon 发现与代理 HTML 改写共用；BeautifulSoup 仅测试依赖）
- 响应压缩：after_request 钩子对 ≥500B 的可压缩类型做 gzip（level 6，流式响应跳过）
- 令牌映射：见上文「令牌机制」
- SSRF 防护：`safeurl.assert_safe_url` 统一校验

## 目录结构

```
app.py            应用工厂（gzip、安全头、蓝图注册）
safeurl.py        出站 URL 的 SSRF 校验（favicon 与代理共用）
tokens.py         服务端令牌映射（生成、解析、持久化）
config.py         版本号与请求超时等常量（支持环境变量覆盖）
errors.py         统一错误页（400/403/404/500/502/504）
routes/           main（导航页）、api（令牌/favicon/健康检查）、
                  proxy（页面代理与 SPA 兜底）、cmd（进程列表查看）
templates/        index.html（导航页）、error.html（错误页）
tests/            pytest 用例（120 个）
requirements.txt  运行时依赖
requirements-dev.txt  测试依赖（pytest、beautifulsoup4）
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

waitress 以**单进程 + 线程池**方式运行，没有 gunicorn 的控制 socket，也不会在只读文件系统上创建 `/root/.gunicorn/gunicorn.ctl`；无需多 worker 配置。端口完全由 `PORT` 决定，不设置时回退到 8080。

应用启动时把 `waitress` logger 设为 WARNING 级别：waitress 会在启动时以 INFO 级别打印 `Serving on http://0.0.0.0:<port>`，部分日志平台（如 Railway）会把这类 INFO 行标记为 error，静默后运行日志保持干净。

令牌映射默认保存在**第一个可写的候选目录**下的 `tokens.json`（已加入 `.gitignore`，不会提交）。候选顺序为：仓库目录 → `/app/.cache` → `/tmp`，启动时以真实写文件测试探测，以适配 Hostless 的只读根文件系统。可通过环境变量 `NOX_TOKEN_STORE` 强制指定路径，跳过探测，例如：

```bash
NOX_TOKEN_STORE=/var/lib/nox/tokens.json waitress-serve --listen=*:8080 --threads=16 app:app
```

若多进程或多容器同时运行，令牌存储必须位于**共享文件系统**上，否则各进程看到的映射不一致，部分链接会失效。此时应把 `NOX_TOKEN_STORE` 指向挂载的共享卷。写入由 `flock`（锁文件 `<NOX_TOKEN_STORE>.lock`）串行化，可保护同一主机上的多个进程；`flock` 不保证跨主机互斥，多主机场景需要后端存储自身支持并发写入。

### 导航页访问密码

导航页（`/`）始终要求访问密码：第一次打开需输入密码，校验通过才显示工具箱；解锁状态记在签名 Cookie（Flask session）里，默认约 31 天内不再重复要求。默认密码为内置值 `neiSTvamBm`，可用环境变量 `NOX_INDEX_PASSWORD` 覆盖为自定义密码：

```bash
NOX_INDEX_PASSWORD=your-fixed-password waitress-serve --listen=*:8080 --threads=16 app:app
```

要点：

- 密码比较使用 `secrets.compare_digest`（常数时间，防时序侧信道）；错误返回 401，密码接口限速 10 次/分钟
- 签名密钥默认每次启动随机生成，重启后旧解锁 Cookie 失效（前端会自动补交缓存密码，见下文）；多进程/多容器或希望 Cookie 本身跨重启保持有效时，设置 `NOX_SECRET_KEY` 环境变量
- 仅保护导航页本身；`/api/*`、`/url` 等接口不受门禁约束

前端只把**校验成功**的密码缓存在浏览器 `localStorage`（键 `nox-toolbox-gate-password`）。服务重新部署导致签名 session 失效、干净（无错误提示）的 gate 页面重现时，页面会静默重提交缓存密码完成解锁，用户无需重新输入；若缓存密码已失效，自动提交收到 401 会清除缓存并提示重新输入。错误变体页面（密码错误、尝试过于频繁）仍可手动提交并缓存正确密码，但不会自动重试，避免循环或耗尽限流。

安全提示：密码以明文保存在浏览器本地存储中，同源下的 XSS 可以读取。介意的话设置固定的 `NOX_SECRET_KEY` 让签名 session 跨部署保持——此时不会看到 gate 页面，前端缓存机制也不会触发。

## 测试

安装运行时与测试依赖后运行全部 pytest 用例：

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

## 安全提示

- `/cmd` 接口只返回固定的进程列表（`ps -ef`），会暴露本机进程信息，且没有身份校验（仅校验令牌有效性）。请勿将该服务暴露到公网。默认关闭，需 `NOX_CMD_KEY` 环境变量显式开启
- 导航页访问密码门禁默认开启（默认密码 `neiSTvamBm`，见上文）；请用 `NOX_INDEX_PASSWORD` 设置强随机值，不要把密码写进代码或提交到仓库
- `tokens.json` 以明文保存 URL 与命令，请限制其文件权限
- 旧的 AES 加密链接已不再被支持，需重新添加
