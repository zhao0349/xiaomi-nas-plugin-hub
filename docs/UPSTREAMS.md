# 上游与调查基线

> **文档范围说明**：本文件记录 **2026-11-06** 对两份参考上游仓库的许可证审计与契约调查事实（锁定提交见根目录 [upstreams.lock.json](../upstreams.lock.json)）。此后本项目已转向**第一方独立原创实现**，当前 8 款插件的实现与 RP05 实机验证状态以 [`README.md`](../README.md) 与 [验证计划](VALIDATION.md) 为准，不得将本文档中的早期上游调查限制误读为本项目当前现状。

| 上游 | 锁定提交 | 提交日期 | 仓库级许可 | 再分发状态 | 用途 |
| --- | --- | --- | --- | --- | --- |
| [lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin) | `3f53223f5325742cc48876ffd1f786c066e5603d` | 2026-10-26 | 未声明（无根 `LICENSE`） | 阻塞直接复制/再分发 | `sysmon`、`dockerctl`、`pcbackup`、`motrix` 业务、持久化与部署参考 |
| [nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market) | `8cce2f1340ab07221072abad272beee5e0f9c715` | 2026-09-04 | 未声明（作者声明待定） | 阻塞直接复制/再分发 | 社区市场、`bundle-v1` 清单与安装事务参考 |

## 许可证与再分发核实结论（2026-11-06 调查）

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

### 3. 本项目遵循的许可边界与发行资产替换策略

遵循 [AGENTS.md](../AGENTS.md) 关于上游许可证与再分发限制的工程底线：

1. **仓库源码独立实现**：[upstreams.lock.json](../upstreams.lock.json) 锁定参考上游 URL、commit SHA 与许可状态；仓内全部 8 款插件前后端代码、配置模板、打包与安装/恢复工具均为本项目独立实现。
2. **构建产物的第三方资产边界**：当前签名包构建（`scripts/build_catalog.py`）仍可能从锁定上游目录读取部分插件图标、许可证文件及第三方二进制（如 `rclone`）。**仓库源码独立实现不等于发行包不含第三方资产**。公开发布（P3）前须逐项核对授权、署名与再分发条件；无法确认授权的上游原创素材须替换为自主制作或明确获许可的资源。
3. **插件图标替换决策（公开发布前资源合规任务，不阻塞当前 P0 开发）**：
   - 除 `115sync` 与 `aliyundrivesync` 外，其余 6 款第一方插件（`devicemanager`、`dockerctl`、`pcbackup`、`motrix`、`webdav`、`qbittorrent`）统一改用本项目自主设计的 SVG 图标作为唯一设计源，并在开发机或 CI 构建阶段导出 PNG 供小米原生客户端使用（不向 NAS 运行时引入额外转换依赖）。
   - `115sync` 与 `aliyundrivesync` 保留对应网盘服务的官方品牌图标，优先从官方资源获取并遵守适用的品牌使用与再分发条件，避免从无许可证的第三方插件仓库间接复制。
   - 图标设计源文件与构建产物均由本项目统一管理，不再依赖锁定上游仓库获取图标；各插件安装包继续各自携带对应的 PNG 产物，保持独立安装、升级与卸载架构。

## 历史调查：上游关键代码与契约基线（2026-11-06）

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

## 历史调查：上游默认配置快照（2026-11-06）

| 插件 | 数字 ID | 声明端口 | 持久/运行路径（上游调查时状态） |
| --- | --- | --- | --- |
| `sysmon` | 98 | 9301 | `/data/plugin/sysmon` / `/run/sysmon/ups-timer.json`（本项目已合并入 `devicemanager`） |
| `dockerctl` | 97 | 9302 | `/data/plugin/dockerctl` |
| `pcbackup` | 96 | 9303 | `/data/backup/plugins/pcbackup/state`（持久状态，环境变量 `PCBACKUP_DATA`） |
| `motrix` | 95 | 8080 | 容器 `motrix` + `motrix-web-proxy.service`（`/run/motrix-web-proxy/proxy.sock`） |
| `communitystore` | 11002 | 18119 | `/data/plugin/community-store` |
| `devicemanager` | 11001 | 18080 | `/data/plugin/xiaomi-device-manager` |
| `115sync` | 1000 | 18115 | `/data/plugin/115-sync` |
| `aliyundrivesync` | 1002 | 18117 | `/data/plugin/aliyundrive-sync` |
| `webdav` | 11003 | 18120 | `/data/plugin/webdav` |
| `qbittorrent` | 11004 | 18122 | `/data/plugin/qbittorrent` |

这里只比较 2026-11-06 调查时的上游元数据和包定义，不代表本项目当前全部内部监听与端口配置（现行配置以仓内 `adapters/*/spec.json` 为准）。

## 历史调查限制与当前项目状态区分

- **上游历史限制（2026-11-06 调查时）**：上游市场当时处于测试发布阶段，上游 qBittorrent 尚未完成其维护者真机下载验收，上游 WebDAV 为候选版，云盘需各自获批应用；`minas_plugin` 的测试记录仅证明上游环境，不构成本项目兼容性结论。
- **本项目当前状态（截至 PR #32）**：本项目已独立完成 8 款第一方插件实现，并在 RP05 上完成了洁净签名包部署、Docker Compose 实际部署与清理、下载引擎部分真实下载与控制操作及重启恢复等局部实机验证；外部 WebDAV 服务端、真实 115 / 阿里云盘开放平台账号等仍待实机验收，详见 [`README.md`](../README.md) 与 [验证计划](VALIDATION.md)。
