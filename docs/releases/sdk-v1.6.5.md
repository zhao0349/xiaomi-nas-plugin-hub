### 从创建项目到发布软件源

- 用 `python xmhub-plugin.pyz --version`、`-V` 或 `version` 可查询 SDK 自身的版本。运行工具需要 Python 3.11 或更高版本，插件最低兼容 Hub 仍为 1.3.2。
- 本版签名发行包的 `init` 为静态和 WSGI 项目生成 `.github/workflows/release.yml`，固定调用同一标签下的可复用工作流。单插件仓库配置自己的 `PLUGIN_SOURCE_SIGNING_KEY` 后，即可从 `main` 手动发布插件和签名清单。已有项目可只复制新模板中的工作流，沿用原软件源密钥。
- SDK 1.6.1 和普通源码构建仍可使用 `pack --key` 和 `catalog --key` 手动发布。旧版三文件附件仍可验签下载，无需调整已有插件的安装方式或迁移数据。

### 预览与签名

- `dev` 预览的 `GET /healthz` 支持检查更新推迟原因及最近一次用户活动。预览和受管服务都向后端报告 `wsgi.multithread=True`。停止服务时，先通知后端停止任务，等在途请求结束后再执行清理钩子。
- 静态资源分发复用 `hub/http_delivery.py` 的缓存与 Gzip 压缩策略，大文件自动绕过内存缓存，并增强路径边界与响应头校验。
- 签名命令支持 Git for Windows 的 UCRT64 路径和 macOS Homebrew OpenSSL 3。Linux 与 macOS 的备用路径还会检查可执行文件的属主和写权限。
