# 上游与调查基线

调查与核实日期：2026-11-06。两份上游基线提交均已核实可达，并锁定于根目录 [upstreams.lock.json](../upstreams.lock.json)。

| 上游 | 锁定提交 | 提交日期 | 仓库级许可 | 再分发状态 | 用途 |
| --- | --- | --- | --- | --- | --- |
| [lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin) | `3f53223f5325742cc48876ffd1f786c066e5603d` | 2026-10-26 | 未声明（无根 `LICENSE`） | 阻塞直接复制/再分发 | `sysmon`、`dockerctl`、`pcbackup`、`motrix` 业务、持久化与部署参考 |
| [nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market) | `8cce2f1340ab07221072abad272beee5e0f9c715` | 2026-09-04 | 未声明（作者声明待定） | 阻塞直接复制/再分发 | 社区市场、`bundle-v1` 清单与安装事务参考 |

## M0 许可证与再分发核实结论

### 1. `nijez/xiaomi-nas-plugin-market`

- 仓库根目录及 `projects/xiaomi-community-app-store`、`xiaomi-115-sync-plugin`、`xiaomi-aliyundrive-sync-plugin`、`xiaomi-device-manager-prototype` 均无开源许可证文件；GitHub API 返回 `license: null`。
- 上游 `THIRD_PARTY_NOTICES.md` 明确写明：“本项目自编代码的统一开源许可证尚待作者确定；公开提供源码不表示第三方商标、素材或依赖被重新授权。第三方组件始终遵循其原有许可。”
- 仓库内附带的第三方组件各自保有上游许可：
  - `projects/xiaomi-webdav-plugin/licenses/` 与 `vendor/*.dist-info/`：`rclone`（MIT，构建时从官方地址下载并核对 SHA-256）、`WsgiDAV`（MIT）、`Cheroot`（BSD-3-Clause）、`Jinja2`（BSD-3-Clause）等及 Radix Icons（MIT）。
  - `projects/xiaomi-qbittorrent-plugin/licenses/`：qBittorrent 图标与文档（GPLv3 / COPYING），Radix Icons（MIT）；容器镜像运行时拉取。
- **结论**：在获得上游作者明确开源许可或授权前，**不得将 `xiaomi-nas-plugin-market` 的自编代码、前端资源、图标或预构建包复制到本仓库或作为本仓库发行物再分发**。

### 2. `lvmaple/minas_plugin`

- 仓库根目录、`deploy-plugins.py`、`xiaomi-nas-plugin-sysmon`、`xiaomi-nas-plugin-dockerctl`、`xiaomi-nas-plugin-pcbackup`、`xiaomi-nas-root-tool-1.0.9.462` 均无 `LICENSE` 文件；GitHub API 返回 `license: null`。
- 仅 `xiaomi-nas-plugin-motrix/licenses/` 含 Motrix 上游前端资产的 MIT 许可证（`Copyright 2018-present Dr_rOot`）及 `THIRD_PARTY_NOTICES.md`；NAS 插件包装与部署脚本未单独声明开源许可。
- **结论**：在获得上游作者明确许可前，**不得将 `minas_plugin` 的插件源码、脚本或图标直接复制到本仓库或随仓库分发**。

### 3. 本项目可执行的最小引入方式

根据 [AGENTS.md](../AGENTS.md)“上游版本、许可证和再分发权限先核实后导入；公开源码不自动等于允许复制或再分发”及“缺少明确授权时记录为该组件导入/分发阻塞，继续其他独立工作”：

1. **仓库内只保存本项目自研实现**：
   - [upstreams.lock.json](../upstreams.lock.json)：锁定上游仓库 URL、commit SHA 与许可状态。
   - 本项目独立编写的适配清单（manifest 规格与配置模板）、注册表加锁合并工具、声明式 `bundle-v1` 打包与离线安装/卸载/恢复管理器，以及对应的离线测试。
2. **本地构建期外部引用（不入库、不分发上游源码）**：
   - 打包工具通过命令行参数（如 `--minas-dir`）读取开发者本机已检出的 `minas_plugin` 锁定提交目录，校验 commit SHA 与所需文件存在后，在本地隔离构建目录（`artifacts/`，已被 `.gitignore` 忽略）生成签名的 `sysmon` `bundle-v1` 包用于本地隔离验证。
   - 待上游补充开源许可或给出书面授权后，再评估是否纳入仓库或发布预构建包。

## 已核实关键代码与契约基线

- **市场安装器 (`storelib.py`)**：
  - 校验 `catalog.json` 与 `*.bundle.zip` 的 OpenSSL P-256 SHA-256 分离签名（`openssl dgst -sha256 -verify`）及 SHA-256 摘要。
  - 限制压缩包 `<= 64 MiB`、解压后 `<= 192 MiB`、文件数 `<= 5000`，拒绝路径穿越与符号链接/特殊文件。
  - `manifest.json` 仅允许字段 `schemaVersion` (1)、`id`、`name`、`version`、`pluginId`、`port`、`paths` (`releaseRoot`, `uiKey`, `iconName`)、`service`、`nginx`、`healthPath`、`registry` 及可选 `requirements`。
  - 安装事务将 `runtime/` 复制到 `<releaseRoot>/releases/<version>-<op>` 并更新 `<releaseRoot>/current` 软链，`ui/` 复制到 `/home/<user_id>/plugin/<uiKey>/src/ui`，`icon` 复制到 `/data/plugin/www/icon/<iconName>`，`config/<service>` 与 `config/<nginx>`（替换 `__NAS_USER_ID__`）写入 `/etc/systemd/system/` 与 `/etc/nginx/conf.d/luci/`，执行 `nginx -t`、`systemctl daemon-reload/enable/restart`、轮询 `http://127.0.0.1:<port><healthPath>`，最后更新 `/data/plugin/<user_id>.list` 与 `/data/plugin/community-store/state/<id>.json`。
- **市场注册脚本 (`register_plugin.py`)**：
  - 合并写入 `communitystore` 条目（默认 ID `11002`，端口 `18119`），通过临时文件 `.replace()` 原子替换，但**未加跨进程文件锁**，也未包含开机恢复服务。
- **`sysmon` 部署与恢复 (`deploy/deploy2.sh`、`files/httpd.py`、`ui/app.js`、`ui/sysmon.cgi`)**：
  - `httpd.py` 监听 `127.0.0.1:9301`（环境变量 `PLUG_PORT`），仅提供 JSON 接口（`/api/info`、`/api/health`、`/api/docker`、`/api/temps`），**不直接托管静态 HTML/JS/CSS**；同时内置 `UpsShutdownMonitor` 线程（读取 `/run/sysmon/ups-timer.json`，触发时调用 `systemctl poweroff`）。
  - `deploy2.sh` 将代码放入 `/home/u<uid>/plugin/sysmon/src/{files,ui}`，建立 `/data/plugin/www/u<uid>/sysmon -> /home/u<uid>/plugin/sysmon/src/ui` 软链供 `plugin.cgi` / `sysmon.cgi` 提供静态页面（且 `sysmon.cgi` 自身也支持将 `api/*` 经 `curl` 转发到 `127.0.0.1:9301`），向 `/etc/nginx/conf.d/luci/plugincenter.conf` 注入 `/plugin/u?<uid>/sysmon/api/` 反代，并启用 `sysmon-restore.service`（持锁 `/run/lock/minas-plugin-restore.lock` 从 `/data/backup/plugins/sysmon` 恢复目录、软链、`.list` 与 Nginx 规则）。

## 默认配置调查

| 插件 | 数字 ID | 声明端口 | 持久/运行路径 |
| --- | --- | --- | --- |
| `sysmon` | 98 | 9301 | `/data/plugin/sysmon`（适配后） / `/run/sysmon/ups-timer.json` |
| `dockerctl` | 97 | 9302 | `/data/plugin/dockerctl`（规划） |
| `pcbackup` | 96 | 9303 | `/data/backup/plugins/pcbackup/state`（持久状态，环境变量 `PCBACKUP_DATA`） |
| `motrix` | 95 | 8080 | 容器 `motrix` + `motrix-web-proxy.service`（`/run/motrix-web-proxy/proxy.sock`） |
| `communitystore` | 11002 | 18119 | `/data/plugin/community-store` |
| `devicemanager` | 11001 | 18080 | `/data/plugin/xiaomi-device-manager` |
| `115sync` | 1000 | 18115 | `/data/plugin/115-sync` |
| `aliyundrivesync` | 1002 | 18117 | `/data/plugin/aliyundrive-sync` |
| `webdav` | 11003 | 18120 | `/data/plugin/webdav` |
| `qbittorrent` | 11004 | 18122 | `/data/plugin/qbittorrent` |

这里只比较元数据和包定义，不包含所有内部监听、容器映射、设备已占用端口。不得据此宣布完全无冲突。

## 已知限制

市场当前为测试发布；qB 未完成维护者真机下载验收，WebDAV 为候选版；云盘需要各自获批应用。`minas_plugin` 的部分测试和部署记录仅证明上游环境。上述记录不构成本项目设备兼容性结论。
