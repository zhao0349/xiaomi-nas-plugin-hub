# Xiaomi NAS Plugin Hub

面向已获取 `root` 权限的小米 NAS，提供一套可离线签名分发、支持一键部署与开机自愈的第一方插件中心。它与小米原厂应用市场和官方应用和平共存，不修改官方固件的原生应用流程。

> 说明：本项目为社区非官方工具，与小米无官方隶属关系。当前仅维护仓内第一方插件，暂不提供第三方插件生态或任意侧载。

## 功能与内置插件

部署完成后，你可以通过局域网浏览器访问插件中心面板，也可以直接在小米官方客户端里打开「社区插件市场」入口；NAS 重启或固件 OTA 更新后，内置的自愈任务会自动恢复服务和插件界面映射。

目录包含 9 款插件，各自的数据、配置与后端进程彼此独立。

| 插件 | 主要功能 | 插件 ID | 后端与 API |
| :--- | :--- | :--- | :--- |
| 设备管家 | 系统实时遥测、硬盘 SMART 状态与休眠防唤醒保护、UPS 供电与自动关机策略、Windows 同窗监测 | `devicemanager` | [遥测与 UPS](docs/DEVICEMANAGER_API_CONTRACT.md) |
| Docker 控制台 | 容器、镜像、Compose 编排、卷与网络管理，以及按需申请的分级宿主授权 | `dockerctl` | [容器管理与后台任务](docs/DOCKERCTL_API_CONTRACT.md) |
| qBittorrent | 受管下载容器部署与 BT/磁力下载管理 | `qbittorrent` | [BT 任务与下载引擎](docs/QBITTORRENT_API_CONTRACT.md) |
| Motrix | Motrix 下载管理与网关代理适配 | `motrix` | [直链、磁力链与下载引擎](docs/MOTRIX_API_CONTRACT.md) |
| 115 网盘同步 | 115 网盘文件同步任务管理 | `115sync` | [115 授权与同步](docs/115SYNC_API_CONTRACT.md) |
| 阿里云盘同步 | 阿里云盘文件同步任务管理 | `aliyundrivesync` | [阿里云盘授权与同步](docs/ALIYUNDRIVESYNC_API_CONTRACT.md) |
| WebDAV 传输 | 基于官方 `rclone` 的 WebDAV 远程文件传输与备份 | `webdav` | [连接与传输任务](docs/WEBDAV_API_CONTRACT.md) |
| 摄像头录像 | 管理 RTSP 摄像头和录像目录，查看直播、按日期回放和下载录像 | `nvr` | [录像、播放与下载](docs/NVR_API_CONTRACT.md) · [电脑端运动检测评测](scripts/nvr-motion-eval/README.md) |
| PC 增量备份 | 搭配独立 Windows 绿色便携伴侣，纯出站单向增量备份本机文件夹到 NAS（见[伴侣指南](docs/PCBACKUP_COMPANION.md)） | `pcbackup` | [设备配对与增量传输](docs/PCBACKUP_API_CONTRACT.md) |

## 使用前提与共存边界

- **设备环境**：已开启 `root` SSH 权限的小米 NAS（目前主要基于 ARM64 架构的 RP05 开发与验证），系统需具备原生的 `python3`（3.10+）、`systemd` 与 `nginx`。
- **容器插件要求**：如需使用 `dockerctl`、`qbittorrent` 或 `motrix`，NAS 需已开启 Docker 服务。
- **原厂共存与数据安全**：不改动或接管小米官方应用市场与原厂应用；程序文件、插件配置和 `/nas/pool0` 用户数据分目录存放，绝不触碰 `/nas/pool0/*/bak`。

## 下载、安装与首次设置

### 1. 获取签名安装包

- **方式 A：下载正式 Release（公开发布后使用）**
  从[本项目的 GitHub Releases](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases) 下载同一版的 `xmhub-bootstrap.tar.gz`、`xmhub-bootstrap.tar.gz.sig` 和 `repository-public.pem`。安装包内含安装器和签名目录。首次安装前，请当面或通过你已确认属于维护者的独立联系方式取得发行公钥指纹，按[首次安装验签步骤](docs/DEPLOYMENT.md#正式安装包的分发与核对)核对指纹并验证整包签名，然后解包。长期发行身份将在正式发版时确定。
- **方式 B：从源码本地构建签名目录（公开发布前或自建使用）**
  在装有 Python 3.12+ 与 `openssl` 的电脑上克隆仓库，安装图标校验依赖 `Pillow`，生成并校验签名目录（签名私钥留在构建机本地安全目录，不要上传到 NAS）。包含 NVR 的默认构建还需要 Git 和精确版本 Go **1.26.2**；也可通过 `--mibee-nvr-bin <path>` 使用按[固定源码构建说明](adapters/nvr/patches/README.md)生成并通过 SHA-256 校验的 Linux ARM64 引擎：

  ```bash
  python -m pip install Pillow
  python -X utf8 scripts/build_catalog.py --output artifacts/catalog
  python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
  ```

  默认首次构建会在 `~/.config/xiaomi-nas-plugin-hub/signing-key.pem` 创建开发私钥，后续构建复用同一把钥匙。终端会打印公钥指纹 `public-key sha256=...`，也可在 `artifacts/catalog/repository-public.sha256` 查看。如果构建机无法联网下载官方 `rclone`，可加 `--rclone-bin <path>` 指定已核对 SHA-256 的 Linux ARM64 可执行文件。NVR 默认编译固定 MiBee 源码与仓内补丁；`NVR_GO_BINARY` 可指定 Go 1.26.2 的路径，官方未修改的 MiBee 发行二进制不符合当前 NVR 包的摘要。

### 2. 上传到 NAS 并执行预检

将验签后解出的部署目录传到 NAS 临时目录（例如 `/tmp/xmhub-deploy`）。自建时，复制同版本的 `hub/`、`scripts/deploy.sh`、`adapters/hub-store/`、`adapters/hub-restore/` 和签名好的 `catalog/`。

通过 `root` SSH 登录 NAS，先查一下自己的机主账号 ID（`/data/plugin/` 下形如 `u10001.list` 的文件名，传入 `u10001` 或 `10001` 均可），再运行只读预检确认路径、磁盘空间和系统工具无异常：

```sh
ls /data/plugin/u*.list
cd /tmp/xmhub-deploy
sh scripts/deploy.sh preflight --user-id u10001
```

### 3. 首次安装并设置局域网管理密码

按安装包来源选择下面的一条命令。预演时在命令末尾加 `--dry-run`，确认后执行原命令。

```sh
# 正式 Release 已内置官方公钥指纹时
sh scripts/deploy.sh install --user-id u10001 --catalog /tmp/xmhub-deploy/catalog

# 从自己构建并上传的目录安装，显式采信其中的 repository-public.pem
sh scripts/deploy.sh install --user-id u10001 --catalog /tmp/xmhub-deploy/catalog --trust-catalog-key
```

如需独立核对发行方身份，可使用 `--public-key-sha256 <64位十六进制指纹>` 或 `--trusted-public-key <目录外可信PEM路径>` 指定从可信渠道取得的 DER SHA-256 指纹或公钥。这两种选项均与 `--trust-catalog-key` 互斥。

安装过程中终端会隐藏提示连续输入两次至少 12 个字符的局域网管理密码（无人值守脚本可通过 `--lan-password-stdin` 从标准输入读取），同时将这次校验通过的发行公钥固定为本机信任锚（`/data/plugin/plugin-hub/trusted-repository-public.pem`），用于后续升级和开机恢复验签。安装完成后即可删除 `/tmp/xmhub-deploy`。

### 4. 首次登录、装插件与日常入口

- **局域网浏览器访问**：打开 `https://<NAS-IP>:18443`（首次出现自签名证书警告时确认 IP 正确后放行），输入机主账号 ID（如 `u10001`）和刚才设定的管理密码登录。
- **小米官方客户端直开**：打开小米智能存储桌面端或手机 App，进入应用列表点击「社区插件市场」，沿用客户端已有登录态无需再输局域网密码。
- **安装与固定插件**：在插件卡片上点击「安装」；装好后点卡片右上角 `···` 菜单，可选择「固定到原生入口」，把常用插件直接投影到小米客户端桌面或首页。
- **修改密码与 PC 备份配对**：登录后可随时通过页面右上角菜单「重置密码」更换管理密码；使用「PC 增量备份」时，先在插件工作台点击「生成配对串」，再粘贴到 Windows 便携伴侣端即可连接（详见 [`docs/PCBACKUP_COMPANION.md`](docs/PCBACKUP_COMPANION.md)）。

## 升级、修复、卸载与排障

- **升级 Hub 本体与插件目录**（保留所有已装插件、配置、管理密码与本机信任锚）：
  升级 Hub 本体时，必须先将同版本的新版部署文件（`hub/`、`adapters/hub-store/`、`adapters/hub-restore/`、`scripts/deploy.sh`）连同对应的 `catalog/` 上传至新的临时目录（如 `/tmp/xmhub-deploy-new`），再从该新版目录执行升级（`deploy.sh` 会复制自身所在目录下的 Hub 运行文件；直接运行已安装的旧维护脚本只传入新 `catalog` 只会更新插件目录，不会更新 Hub 本体代码）：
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
├── hub/                # Hub 核心底座：安装器、签名校验、部署维护、网关与各插件服务端
├── adapters/           # 底座适配及第一方插件打包配置（spec/service/conf/ui）
├── frontend/           # React + TypeScript + Vite 前端源码（插件市场与各插件工作台）
├── companion/          # 独立桌面伴侣客户端源码（companion/pcbackup/ Windows 增量备份伴侣）
├── assets/             # 原创矢量图标源（SVG）
├── scripts/            # 目录打包、伴侣端构建验签、发布扫描与 UI 走查脚本
├── tests/              # Python 单元/集成测试与构建校验门禁
├── docs/               # 部署手册、架构安全规范、固件约束与交付标准
└── upstreams.lock.json # 第三方随包组件版本、校验和与来源记录
```

- **部署与使用参考**：[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)（完整部署/升级/回退手册）、[`docs/PCBACKUP_COMPANION.md`](docs/PCBACKUP_COMPANION.md)（PC 备份伴侣安全与排查）、[`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)（随包依赖与素材来源许可）
- **架构与开发文档**：[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)、[`docs/SECURITY_ARCHITECTURE.md`](docs/SECURITY_ARCHITECTURE.md)、[`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md)（RP05 固件边界与已知坑点）、[`docs/NATIVE_ENTRY.md`](docs/NATIVE_ENTRY.md)（小米原生入口投影机制）、[`docs/FRONTEND_STACK.md`](docs/FRONTEND_STACK.md)、[`docs/UI_UX_DESIGN.md`](docs/UI_UX_DESIGN.md)、[`docs/VALIDATION.md`](docs/VALIDATION.md)、[`docs/ROADMAP.md`](docs/ROADMAP.md)、[`adapters/devicemanager/DESIGN.md`](adapters/devicemanager/DESIGN.md)、[`adapters/dockerctl/SECURITY.md`](adapters/dockerctl/SECURITY.md)
- **维护交接与智能体规范**：[`docs/HANDOFF.md`](docs/HANDOFF.md)（当前有效状态快照）、[`AGENTS.md`](AGENTS.md)（Coding Agent 行为总纲）

## 许可证

项目原创代码、文档和八枚自绘图标采用 GNU General Public License 第 3 版（`GPL-3.0-only`）。第三方组件、上游补丁和素材各自的许可与署名随包提供。[许可全文](LICENSE) · [适用范围](COPYING.md) · [第三方来源](docs/UPSTREAMS.md)

## 致谢

本项目在探索小米 NAS 插件体系的过程中，得益于社区先行者的开源实践，谨向以下项目与作者致谢：

- **[lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin)**（作者：[lvmaple](https://github.com/lvmaple)）：开源分享了 `sysmon`、`dockerctl`、`pcbackup`、`motrix` 等实用插件，为本项目在系统监控、容器管理、备份下载以及插件部署与持久化设计上提供了重要启发；同时也感谢作者在授权边界与致谢方式上的坦诚沟通。
- **[nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market)**（作者：[nijez](https://github.com/nijez)）：分享了小米 NAS 社区插件市场的先行探索，为本项目在插件目录结构、`bundle-v1` 清单格式及安装流程设计上提供了宝贵参考。

参考仓库的版本、随包程序与图标来源及许可说明见[上游与许可说明](docs/UPSTREAMS.md)。
