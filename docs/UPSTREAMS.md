# 发行素材与历史上游

签名包、测试与 CI 从本仓的八个适配器读取资源。WebDAV 正式包另取 rclone 官方发行物。[部署说明](DEPLOYMENT.md) 介绍在线、离线构建命令，[来源记录](../upstreams.lock.json) 保存第三方素材的版本、摘要和历史参考提交。

## 市场与插件图标

九枚图标均为 256 × 256 透明 PNG。市场顶栏与原生入口共用 [icon.png](../hub/web/icon.png)。其余八枚从各自适配器的 `assets/<id>.png` 同时写入签名包的 `icon` 和市场目录的 `icons/<id>.png`。

| 图标 | 设计或来源 | 署名与使用范围 |
| --- | --- | --- |
| 插件市场 | [购物袋与插件方块](../assets/icons/hub-store.svg) | 本项目原创 |
| 设备管家 | [双盘位 NAS](../assets/icons/devicemanager.svg) | 本项目原创 |
| Docker 管理 | [层叠货柜](../assets/icons/dockerctl.svg) | 本项目原创 |
| PC 备份 | [显示器与备份时钟](../assets/icons/pcbackup.svg) | 本项目原创 |
| WebDAV 文件桥 | [互传文件夹](../assets/icons/webdav.svg) | 本项目原创 |
| 115 云备份 | [云端归档托盘](../assets/icons/115sync.svg) | 本项目原创业务图案，服务名称标识备份对象 |
| 阿里云盘备份 | [折角文档与云朵](../assets/icons/aliyundrivesync.svg) | 本项目原创业务图案，服务名称标识备份对象 |
| qBittorrent | [5.1.4 官方 ICO](https://github.com/qbittorrent/qBittorrent/blob/33e5e772200b5e2f9d23af8870ce7436ec216faa/src/icons/qbittorrent.ico) 的 256 像素原始 PNG 帧 | HVS 原作，Atif Afzal 矢量化并修改。官方标注 GPL-2.0-or-later，本包采用 GPLv3，附[署名、许可与可编辑图稿](../adapters/qbittorrent/licenses)。 |
| Motrix | [1.8.19 官方应用图标](https://github.com/agalwood/Motrix/blob/a0a1fe90f7e9f6d305ed2b512f62c8d36c2fb95a/build/256x256.png)，裁去全透明外边后缩放 | Dr_rOot，MIT。包内附[原文与处理说明](../adapters/motrix/licenses)。 |

两个官方图标用于标识对应下载引擎；相关商标归各自权利人。重绘原创图标时编辑 [SVG 设计源](../assets/icons)，在开发机执行以下命令即可重新生成七枚 PNG。打包直接读取已入库的 PNG。

```sh
python -m pip install resvg-py==0.5.0
python scripts/export_icons.py
```

## WebDAV 随包组件

WebDAV 使用 rclone v1.75.0 官方 Linux ARM64 可执行文件。在线构建校验官方压缩包及包内二进制的 SHA-256，离线构建校验同一二进制摘要。[官方下载](https://downloads.rclone.org/v1.75.0/rclone-v1.75.0-linux-arm64.zip) · [WebDAV 包定义](../adapters/webdav/spec.json)

该二进制的 Go 1.26.5 构建信息列出 244 个依赖模块。随包清单逐项记录模块版本、源码下载地址、Go 校验和与许可原文。Go 运行时和标准库、嵌入的 rclone-web v1.1.11、个别源文件及数据表另有归属声明。更新二进制时，按新文件的 `go version -m`、目标平台编译输入及嵌入素材重新核对清单。[模块清单](../adapters/webdav/licenses/RCLONE-DEPENDENCIES.txt) · [随包声明](../adapters/webdav/licenses)

rclone 自身使用 MIT 许可。此构建静态链接了 LGPLv3 的 `cloudsoda/sddl`，并包含 MPL 2.0 组件。接收者可获取固定版本源码、修改该库并重新链接 rclone，也可让 WebDAV 使用重建后的程序。[源码获取、重链与使用说明](../adapters/webdav/licenses/RCLONE-NOTICE.txt)

## 历史参考仓库

本项目保留两份参考仓库的调查提交，以便复核早期设计依据。当前构建、测试和 CI 均使用仓内适配器，两份参考仓库均未向当前发行包提供素材。

| 上游 | 2026-11-06 调查所用提交 | 提交日期 | 当时的许可记录 | 参考内容 |
| --- | --- | --- | --- | --- |
| `lvmaple/minas_plugin` | [`3f53223f5325742cc48876ffd1f786c066e5603d`](https://github.com/lvmaple/minas_plugin/tree/3f53223f5325742cc48876ffd1f786c066e5603d) | 2026-10-26 | 无根 `LICENSE`，Motrix 第三方素材另附声明 | 四款插件的业务、持久化与部署 |
| `nijez/xiaomi-nas-plugin-market` | [`8cce2f1340ab07221072abad272beee5e0f9c715`](https://github.com/nijez/xiaomi-nas-plugin-market/tree/8cce2f1340ab07221072abad272beee5e0f9c715) | 2026-09-04 | 作者尚未确定自编代码的统一开源许可 | 社区市场、`bundle-v1` 清单与安装事务 |

## 参考仓库的许可（2026-11-29 核对）

### 1. `nijez/xiaomi-nas-plugin-market`

- 上游默认分支仍为调查表中的提交。作者尚未确定自编代码的统一开源许可，第三方商标、素材和依赖各自适用其权利人的条款。[作者声明](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/THIRD_PARTY_NOTICES.md#L9)
- 仓库内附带的第三方组件各自保有上游许可：
  - `projects/xiaomi-webdav-plugin/licenses/` 与 `vendor/*.dist-info/`：`rclone`（MIT，构建时从官方地址下载并核对 SHA-256）、`WsgiDAV`（MIT）、`Cheroot`（BSD-3-Clause）、`Jinja2`（BSD-3-Clause）等及 Radix Icons（MIT）。
  - `projects/xiaomi-qbittorrent-plugin/licenses/`：qBittorrent 图标与文档（GPLv3 / COPYING），Radix Icons（MIT）；容器镜像运行时拉取。
- 复制或再分发该仓库作者的代码、界面或包含这些内容的预构建包，仍需取得作者许可。

### 2. `lvmaple/minas_plugin`

- 2026-11-18，上游发布《minas_plugin 非商业许可 1.0》，适用于 `xiaomi-nas-plugin-sysmon/`、`xiaomi-nas-plugin-pcbackup/`、`xiaomi-nas-plugin-dockerctl/` 和 `xiaomi-nas-plugin-motrix/` 四个目录中权利人有权授权的原创插件代码、脚本和文档。[许可原文](https://github.com/lvmaple/minas_plugin/blob/f36ed18973a6c81f060554901e3499b211ecbfe2/LICENSE)
- 许可允许非商业使用、复制、修改及再分发，包括将原版或修改版纳入非商业插件合集。分发时须附原版权声明、许可全文及适用的第三方声明，授权不得超过原许可范围。许可不要求提供对应源码或公开独立开发的管理器源码。商业使用须事先取得相应权利人的书面授权，免费提供软件本身无法确定用途是否属于非商业。
- 根目录部署脚本和上述四个目录以外的文件均在授权范围外。上游代码、第三方素材、商标、字体及权属未确认的素材按各自条款处理，包括 sysmon 仪表盘图标、Docker 标志及含该标志的插件图标、Motrix 上游前端与构建产物。本项目随包的 Motrix 图标直接取自 Motrix 官方版本，其来源与 MIT 声明见上文。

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
