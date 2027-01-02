# Xiaomi NAS Plugin Hub

面向已获取 `root` 权限的小米 NAS，提供开源社区插件中心与运行底座，支持一键部署、签名校验、在线/离线安装与开机自愈，并与小米原厂应用市场及官方应用和平共存。部署后既可通过局域网浏览器管理，也可直接接入小米官方客户端，使用内置的 11 款常用插件（涵盖硬件监控、Docker、下载、网盘同步、小米云备份、WebDAV、摄像头录像、小爱点歌与 PC 备份），并支持通过开发者模式和插件 SDK 安装第三方插件或订阅自定义软件源。

> 说明：本项目为社区非官方工具，与小米无官方隶属关系。默认仅启用本项目签名维护的内置插件源；如需安装第三方签名/未签名插件包或添加外部软件源，可在市场右上角的「自定义安装」中通过 `root SSH` 开启开发者模式。[开发者模式与覆盖安装](docs/DEPLOYMENT.md#手动安装第三方插件)

## 在线体验与离线包

如果想在部署到真实小米 NAS 之前先体验插件市场和全部 11 款插件的前端交互界面，可以直接使用仓外独立构建的演示页面。演示环境的所有状态均保存在浏览器内存中，不会连接或修改任何真实设备。

- **在线体验**：前往 [GitHub Pages 在线交互演示](https://zhao0349.github.io/xiaomi-nas-plugin-hub/)，可直接浏览插件市场、切换明暗主题并操作各插件工作台。
- **离线体验包**：从 [离线交互体验包 (ZIP)](https://zhao0349.github.io/xiaomi-nas-plugin-hub/xiaomi-nas-plugin-hub-demo-offline.zip) 下载压缩包并完整解压，直接用浏览器打开其中的 `index.html` 即可离线体验。

## 功能与内置插件

部署完成后，你可以通过局域网浏览器访问面板，也可以在小米官方客户端打开「社区插件市场」。RP05 的普通重启已验证能恢复市场和已装插件，固件 OTA 后的自动恢复仍待实机验证。[固件与客户端实测范围](docs/INSTALL.md#先确认设备和客户端)

目录包含 11 款插件，各自的数据、配置与后端进程彼此独立。

| 插件 | 主要功能 | 插件 ID | 后端与 API |
| :--- | :--- | :--- | :--- |
| 设备管家 | 系统实时遥测、硬盘 SMART 状态与休眠防唤醒保护、UPS 供电与自动关机策略、Windows 同窗监测 | `devicemanager` | [遥测与 UPS](docs/DEVICEMANAGER_API_CONTRACT.md) |
| Docker 控制台 | 容器、镜像、Compose 编排、卷与网络管理，以及按需申请的分级宿主授权 | `dockerctl` | [容器管理与后台任务](docs/DOCKERCTL_API_CONTRACT.md) |
| qBittorrent | 受管下载容器部署与 BT/磁力下载管理 | `qbittorrent` | [BT 任务与下载引擎](docs/QBITTORRENT_API_CONTRACT.md) |
| Motrix | Motrix 下载管理与网关代理适配 | `motrix` | [直链、磁力链与下载引擎](docs/MOTRIX_API_CONTRACT.md) |
| 115 网盘同步 | 115 网盘文件同步任务管理 | `115sync` | [115 授权与同步](docs/115SYNC_API_CONTRACT.md) |
| 阿里云盘同步 | 阿里云盘文件同步任务管理 | `aliyundrivesync` | [阿里云盘授权与同步](docs/ALIYUNDRIVESYNC_API_CONTRACT.md) |
| 小米云备份 | 将小米云相册、云录音、云盘、云笔记、通讯录、短信和通话记录备份到 NAS，支持多账号、端到端加密解锁与私密内容隔离 | `micloudbackup` | [小米云备份接口与架构契约](docs/MICLOUDBACKUP_API_CONTRACT.md) |
| WebDAV 文件桥 | 将 NAS 目录通过 HTTPS 共享给播放器和电脑，支持 DDNS、frp、网盘下载与定时复制 | `webdav` | [共享、远程访问与文件传输](docs/WEBDAV_API_CONTRACT.md) |
| 摄像头录像 | 管理 RTSP 摄像头和录像目录，查看直播、按日期回放和下载录像 | `nvr` | [录像、播放与下载](docs/NVR_API_CONTRACT.md) · [电脑端运动检测评测](scripts/nvr-motion-eval/README.md) |
| 小爱点歌台 | 在小爱音箱上连续播放 NAS 歌单，支持小米云点歌和 DLNA 局域网播放 | `songloft` | [绑定音箱与点歌](adapters/songloft/README.md) |
| PC 增量备份 | 搭配独立 Windows 绿色便携伴侣，纯出站单向增量备份本机文件夹到 NAS（见[伴侣指南](docs/PCBACKUP_COMPANION.md)） | `pcbackup` | [设备配对与增量传输](docs/PCBACKUP_API_CONTRACT.md) |

## 社区扩展

除内置的 11 款第一方插件外，社区开发者也基于本项目的公开扩展契约在独立仓库维护并签名发布了多款第三方插件。这类扩展保留原作者署名与独立发布渠道，**不会并入本仓库或默认内置到官方插件源**；如需使用，须由机主在市场右上角「自定义安装」中通过 `root SSH` 开启开发者模式，手动添加作者提供的 HTTPS 软件源并核对 ECDSA P-256 公钥指纹，相关功能支持、兼容性与安全风险亦由对应作者与机主自行承担。已收录的第三方软件源、订阅步骤、责任边界与申请收录方式见 **[社区扩展目录](docs/COMMUNITY_EXTENSIONS.md)**。

## 使用前提与共存边界

- **设备环境**：已开启 `root` SSH 权限的小米 NAS（目前主要基于 ARM64 架构的 RP05 开发与验证），系统需具备原生的 `python3`（3.10+）、`openssl`、`systemd` 与 `nginx`。
- **容器插件要求**：如需使用 `dockerctl`、`qbittorrent` 或 `motrix`，NAS 需已开启 Docker 服务。
- **原厂共存与数据安全**：不改动或接管小米官方应用市场与原厂应用；程序文件、插件配置和 `/nas/pool0` 用户数据分目录存放，绝不触碰 `/nas/pool0/*/bak`。

## 下载、安装与首次设置

首次安装推荐使用一键在线引导命令。使用 `root` 身份通过 SSH 登录小米 NAS 后，直接运行下面任意一条命令即可开始安装（国内网络优先推荐 CNB 镜像）：

```sh
# 国内网络推荐（CNB 镜像直连）
curl -fsSL https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/git/raw/main/install.sh | sh

# GitHub 原链备选
curl -fsSL https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/main/install.sh | sh
```

引导脚本内嵌了项目官方发行公钥与指纹，会自动优选可用下载源拉取当前稳定版安装包并完成 SHA-256 与 ECDSA 签名核验，随后自动识别机主账号、引导设置局域网登录密码并完成部署与自检；安装完成后会在终端直接打印局域网访问地址与本机 HTTPS 证书指纹。完整交互说明、无 `curl` 备选命令以及离线手工安装流程请见 **[RP05 首次安装指南](docs/INSTALL.md)**；如遇到浏览器自签证书警告、客户端找不到市场入口或固定图标未生效等问题，可先查阅[首次安装常见问题](docs/INSTALL.md#首次安装常见问题)。

从 Hub 1.2.0 起，插件市场与各款业务插件独立发版。市场会按在线签名清单自动选择下载源并核验 `.mihub` 安装包。

如果 NAS 离线，请在联网电脑上到 [GitHub Releases](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases) 或 [CNB 镜像 Releases](https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/releases) 查找 `plugin-<插件 ID>-v<版本>` 标签。部分插件已改在 [`plugins` 滚动发行页](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/plugins) 发布。**请以附件区（Assets）中可点击下载的 `.mihub` 文件为准**，正文表格列出了多个发行页的版本。找不到时可在[插件清单](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/catalog/catalog.json)中按插件 ID 查看 `releaseTag`（所在发行页）和 `assetName`（文件名）。下载后在市场右上角的「自定义安装 → 手动安装」上传，安装第一方签名包无需开启开发者模式。

如需离线安装 Hub 本体或从源码自行打包，请参阅[首次安装指南（离线步骤）](docs/INSTALL.md#离线安装与手工核验签名)与[部署手册](docs/DEPLOYMENT.md#打包与离线构建目录)。若要使用 PC 增量备份，先在需要备份的 Windows 电脑上解压并运行一次伴侣程序，之后即可直接从电脑端的 PC 备份工作台一键唤起。[Windows 伴侣指南](docs/PCBACKUP_COMPANION.md)

## 开发自己的插件

如果只需要纯网页前端工具，可以从 SDK 的 `static` 模板起步；若还需要后端查询接口或 NAS 侧处理逻辑，则选用 `wsgi` 模板。两种模板都支持先在开发机本地预览效果，确认无误后打包成 `.mihub` 上传到开启开发者模式的 NAS 上试装。当你准备向其他机主公开发布插件时，使用自己仓库的签名密钥发布独立软件源后，也可按指引申请收录到社区扩展目录。[从创建项目到首次安装](docs/EXTENSION_DEVELOPMENT.md#创建预览和首次安装) · [软件源管理](docs/PLUGIN_SOURCES.md) · [申请收录社区扩展](docs/COMMUNITY_EXTENSIONS.md#申请收录与信息更新)

## 升级、修复、卸载与排障

- **升级 Hub 本体与自动更新**：打开市场右上角菜单中的「关于」并点击「检查更新」，NAS 会并发向 CNB 镜像、已签名的公共 GitHub 加速前缀以及 GitHub 原链拉取经过项目签名的 Hub 稳定版清单，并用本机固定的发行公钥核验后与当前版本比对。发现新版时点击「一键安装」，设备会并发探测上述候选源的下载速度并自动选用更快的通道，如遇断流、持续低速或校验不符则自动回退到其余候选源，在核对安装包大小、SHA-256 摘要和分离签名无误后再执行更新，升级后完整保留既有插件、配置与管理密码。各款业务插件的更新则按其绑定软件源的签名清单单独判断（其中内置第一方源同样支持 CNB 镜像、动态下发的 GitHub 加速前缀与 GitHub 原链自动选源），在对应插件卡片内点击升级即可。

  「关于」弹窗的更新区下方还提供了**自动更新 Hub** 与**自动更新插件**两个独立开关（均默认关闭）。开启后，Hub 会低频学习机主的日常使用习惯，在识别出的偏好空闲时段内再结合系统负载与插件状态安全执行无人值守升级；其中「自动更新插件」默认只更新内置第一方源，并可按需勾选允许已信任的第三方软件源，遇到不兼容或需要清理数据的版本时会自动跳过。
  若需从尚未配备「关于」入口的早期市场升级，或需要在离线环境下手动升级，请将已验签的新版安装包解压到临时目录（如 `/tmp/xmhub-deploy-new`），进入该目录执行：
  ```sh
  cd /tmp/xmhub-deploy-new
  sh scripts/deploy.sh upgrade --user-id u10001 --catalog /tmp/xmhub-deploy-new/catalog
  ```
- **日常修复与卸载**（可使用常驻维护脚本 `/data/plugin/plugin-hub/current/scripts/deploy.sh`）：
  - **开机自愈或意外损坏修复**（重建入口映射、服务与缺失的运行文件）：
    ```sh
    sh /data/plugin/plugin-hub/current/scripts/deploy.sh repair --user-id u10001
    ```
  - **卸载与数据保留**：
    - 卸载单个插件（网页面板或 CLI 均可）：默认只移除程序与服务，保留配置和用户数据；如需连带清理插件自身状态或受管引擎配置，可在确认弹窗勾选对应清理选项（对应 `--clean-config` / `--clean-all`）。**任何清理档位都不会删除 `/nas/pool0` 用户文件、用户现有的 Docker 容器/镜像/卷/网络及小米原厂组件**。
    - 卸载 Hub 本体：先执行预演再按需附加 `--uninstall-plugins`、`--clean-security` 或 `--remove-trust-anchor`（默认保留已装插件与配置）：
      ```sh
      sh /data/plugin/plugin-hub/current/scripts/deploy.sh uninstall --user-id u10001 --dry-run
      ```
- **导出只读诊断信息**：可在网页端右上角菜单点击「导出诊断信息」（按字段白名单生成，默认不包含日志，先预览确认无敏感内容再保存，绝不自动上传），或在 SSH 进入安装目录后执行：
  ```sh
  cd /data/plugin/plugin-hub/current
  python3 -m hub.cli --user-id u10001 diagnostics --output /tmp/xmhub-diag.json
  ```

完整命令行参数、公钥轮换（`--rotate-trust-anchor`）与失败回退说明见 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md#部署前检查)。

## 参与贡献

欢迎反馈问题或提交 PR 一起完善插件功能和真机适配。开发环境要求、本地测试与构建命令以及 PR 提交说明见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 仓库结构与文档索引

```text
.
├── install.sh          # 一键在线安装与升级引导脚本（内置官方公钥指纹验签）
├── hub/                # Hub 核心底座：安装器、签名校验、部署维护、网关与各插件服务端
├── adapters/           # 底座适配及第一方插件打包配置（spec/service/conf/ui）
├── frontend/           # React + TypeScript + Vite 前端源码（插件市场与各插件工作台）
├── demo/               # 在线演示站点与离线单文件体验包源码（复用 frontend 组件与内存 Mock）
├── companion/          # 独立桌面伴侣客户端源码（companion/pcbackup/ Windows 增量备份伴侣）
├── assets/             # 原创矢量图标源（SVG）
├── scripts/            # 目录打包、伴侣端构建验签、发布扫描与 UI 走查脚本
├── tests/              # Python 单元/集成测试与构建校验门禁（导览见 tests/README.md）
├── docs/               # 部署手册、架构安全规范、固件约束与交付标准
└── upstreams.lock.json # 第三方随包组件版本、校验和与来源记录
```

- **部署与使用参考**：[`docs/INSTALL.md`](docs/INSTALL.md)（首次安装指南）、[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)（完整部署/升级/回退手册）、[`docs/PLUGIN_SOURCES.md`](docs/PLUGIN_SOURCES.md)（软件源订阅与发布）、[`docs/COMMUNITY_EXTENSIONS.md`](docs/COMMUNITY_EXTENSIONS.md)（第三方社区扩展与独立软件源目录）、[`docs/PCBACKUP_COMPANION.md`](docs/PCBACKUP_COMPANION.md)（PC 备份伴侣安全与排查）、[`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)（随包依赖与素材来源许可）
- **架构与开发文档**：[`SECURITY.md`](SECURITY.md)（安全政策与漏洞报告）、[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)、[`docs/SECURITY_ARCHITECTURE.md`](docs/SECURITY_ARCHITECTURE.md)、[`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md)（RP05 固件边界与已知坑点）、[`docs/NATIVE_ENTRY.md`](docs/NATIVE_ENTRY.md)（小米原生入口投影机制）、[`docs/EXTENSION_DEVELOPMENT.md`](docs/EXTENSION_DEVELOPMENT.md)（独立插件开发与 SDK 发布）、[`docs/FRONTEND_STACK.md`](docs/FRONTEND_STACK.md)、[`docs/UI_UX_DESIGN.md`](docs/UI_UX_DESIGN.md)、[`docs/VALIDATION.md`](docs/VALIDATION.md)、[`docs/ROADMAP.md`](docs/ROADMAP.md)、[`tests/README.md`](tests/README.md)（测试目录导览）、[`adapters/devicemanager/DESIGN.md`](adapters/devicemanager/DESIGN.md)、[`adapters/dockerctl/SECURITY.md`](adapters/dockerctl/SECURITY.md)
- **维护交接与智能体规范**：[`docs/HANDOFF.md`](docs/HANDOFF.md)（当前有效状态快照）、[`AGENTS.md`](AGENTS.md)（Coding Agent 行为总纲）

## 许可证

项目原创代码、文档和十枚自绘图标采用 GNU General Public License 第 3 版（`GPL-3.0-only`）。第三方组件、上游补丁和素材各自的许可与署名随包提供。[许可全文](LICENSE) · [适用范围](COPYING.md) · [第三方来源](docs/UPSTREAMS.md)

## 致谢

本项目在探索小米 NAS 插件体系的过程中，得益于社区先行者的开源实践，谨向以下项目与作者致谢：

- **[lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin)**（作者：[lvmaple](https://github.com/lvmaple)）：开源分享了 `sysmon`、`dockerctl`、`pcbackup`、`motrix` 等实用插件，为本项目在系统监控、容器管理、备份下载以及插件部署与持久化设计上提供了重要启发；同时也感谢作者在授权边界与致谢方式上的坦诚沟通。
- **[nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market)**（作者：[nijez](https://github.com/nijez)）：分享了小米 NAS 社区插件市场的先行探索，为本项目在插件目录结构、`bundle-v1` 清单格式及安装流程设计上提供了宝贵参考。

参考仓库的版本、随包程序与图标来源及许可说明见[上游与许可说明](docs/UPSTREAMS.md)。
