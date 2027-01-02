### 共享字体与静态响应

- 共享 HTTP 工具新增 `send_http_bytes_response` 通用字节与固定长度流式响应发送函数，统一校验响应头、`Content-Length`（含 `HEAD` 与流式响应）、安全响应头与可选的通配符 CORS 拦截。
- 新增同源共享字体响应入口（`/fonts.css` 与 `/fonts/*.woff2`），供 Hub、各第一方插件及基于 SDK WSGI 运行时的插件直接复用宿主机持久化字体目录；未就绪或禁用时返回空样式且不报错。
