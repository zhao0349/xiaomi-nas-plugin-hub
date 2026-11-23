# 开发交接

**更新日期**：2026-11-23。PR #31 已合流至 `main`（`113f37c`），基于 `main` 完成 rebase 的实机验收分支 PR #32（`feat/rp05-hardware-acceptance`）已完成步骤 1–8 及第二轮洁净签名包 RP05 实机全链路自动化验收（`HW-01`~`HW-07` 与真实重启 `HW-09` 全数通过），并已在实机验证并合入下载引擎容器权限隔离修复（`2f0430b`）；当前等待机主完成客户端手工复核及 PR #32 CI/合流审阅。

---

## 一、全局约定

1. **唯一原生入口与单插件独立视图**：
   - 保持 `pluginhub` 作为唯一原生市场入口，严格遵循三层启动层级（宿主插件中心 → 单插件独立视图），禁止跨插件切换栏与市场顶栏快捷预览入口。
   - 各插件同源导航路径为 `/plugin/<uid>/<uiKey>/`，严禁跨插件共享认证令牌。
   - 宿主环境差异按实际能力适配，不默认认定小米 App 缺失视觉特性，也不固定硬编码替代样式。
2. **零信任安全基线与独立网关隔离**：
   - 全仓遵循 [零信任安全架构规范](SECURITY_ARCHITECTURE.md) 与 [开发与运行环境限制](RUNTIME_CONSTRAINTS.md)。
   - 受管第一方插件按已安装清单 `firstPartySocketBridge: true` 门禁启用 Unix Socket 桥接；`HubInstaller` 在各插件 `<releaseRoot>` 下独立签发 `0600` 权限的 `native-access.json` 与 `gateway-proxy-token`（卸载同步清理），`/apps/<id>/` 转发仅注入目标插件自身令牌，缺失令牌返回结构化 `503`（`PLUGIN_GATEWAY_TOKEN_MISSING`）。
   - 局域网登录通道与代理通道严格解耦：直连登录按真实对端套接字 IP 与可信源桶限流；Nginx 剥离客户端伪造头；生产态伴随 TCP 监听仅开放健康探针（`health_only=True`）。
   - 数据池文件读写统一经 `DataPoolSandbox` 锚定 `/nas/pool0/<owner>/data`（防符号链接逃逸与父目录穿越），各服务暂存区隔离在用户数据目录之外。
3. **跨平台落盘、独立封装与版本兼容边界**：
   - 所有 systemd unit、Nginx 配置与凭据文件在任何平台写出均须保持严格 LF 换行（底层 `os.open` 带 `O_BINARY` 并通过同目录临时文件 `fsync` + `os.replace` 原子替换）。
   - **上游复制限制**：`lvmaple/minas_plugin` 与 `nijez/xiaomi-nas-plugin-market` 均未对自编代码声明开源许可证，禁止直接复制上游源码或分发预构建包；本仓库仅包含自研代码、配置模板与锁定提交校验脚本。
   - 独立打包插件通过 `vendorModules` / `_vendor` 自包含运行，禁止在插件包中静态耦合 `plugin-hub/` 路径；仅面向已发布版本保持平滑兼容并按逐版本顺序升级。
4. **授权红线**：
   - 不得将本交接文档当作真机部署、自动合并、NAS 重启、UPS 关机、云盘真实账号授权或其余插件实机部署的授权。

---

## 二、当前现状

### 1. 已完成里程碑

- **M0–M4 & Issue #7（基础架构、8 插件统一目录与设备管家）**：完成上游许可与提交锁定、P-256 分离签名目录构建与只读发布完整性/隐私扫描校验、带锁 `.list` 注册表协调与单键回滚、旧恢复服务事务级交接、开机自动恢复（`xiaomi-plugin-hub-restore.service`）、自研插件中心服务（`hub/server.py`）与统一设备管家 `devicemanager`（移除重复 `sysmon`，标准目录收敛为 8 款插件：`devicemanager`、`dockerctl`、`pcbackup`、`motrix`、`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync`）。
- **RP05 单入口与旧桌面端兼容验收**：完成市场单入口受认证聚合部署、旧桌面端分类与设备管家内嵌容器验收，详见 [单入口验收](NATIVE_ENTRY.md)、[RP05 验收交接](RP05-ACCEPTANCE-HANDOFF.md) 与 [旧前端验收](LEGACY_CLIENT_ACCEPTANCE.md)。
- **Issue #25 & M5a / M5b / M5c 前端工作台切片**：完成零信任安全架构定稿、React + TypeScript + Vite 前端工程基座、HyperGlass 插件中心、设备管家监控工作台及存储/容器/云盘同步/下载/PC 备份前端工作台切片。
- **PR #30 · M5c 第一方后端全量落地与全仓安全基线收口**：
  - 交付 [`hub/security.py`](../hub/security.py) 及 7 款第一方后端服务（`115sync`、`aliyundrivesync`、`pcbackup` 与零依赖单文件 PC 伴侣、`dockerctl`、`webdav`、`qbittorrent`、`motrix`），全链路补齐 SSRF/DNS Pinning、Compose 严格 AST 校验、数据池沙箱、分片增量账本、崩溃自愈与多轮独立复审加固。
  - `devicemanager` 升级至 `1.0.0-hub.5`，默认启用 `firstPartySocketBridge: true` 与每插件独立网关令牌，并兼容 PR #30 前存量状态与历史桥接单元的平滑无损迁移。
  - 目录构建器（[`scripts/build_catalog.py`](../scripts/build_catalog.py)）与发布校验器（[`scripts/verify_release.py`](../scripts/verify_release.py)）共用只读完整性校验 `verify_catalog_integrity()`，禁止构建空插件列表，崩溃恢复在所有预检前运行且绝不误删可发布备份。
- **PR #31 · M5c 彻底收束与 M5d 全端收口（已完成开发与门禁验证，已合流至 `main` `113f37c`）**：
  - **M5c 彻底收束**：完成 [`frontend/src/lib/workbenchClient.ts`](../frontend/src/lib/workbenchClient.ts)、[`frontend/src/lib/qrSvg.ts`](../frontend/src/lib/qrSvg.ts)（零依赖 ISO-18004 SVG 二维码）及全部 7 款工作台（`dockerctl`、`pcbackup`、`webdav`、`qbittorrent`、`motrix`、`115sync`、`aliyundrivesync`）`live` 模式与第一方后端零信任 API 全链路联调；扩展 [Vite 构建](../vite.config.mts) 在 7 个 `adapters/<id>/ui/` 输出严格单插件隔离的生产闭环（含 `assets/<id>.js`、`styles.css`、`theme-init.js` 与零内联脚本 CSP 入口页），并升级 [`hub/web/app.js`](../hub/web/app.js) 隐藏内嵌重复顶栏及打通同源 `postMessage`/主题同步。
  - **M5d 终态收口**：[M5d 审计报告](M5D_AUDIT_REPORT.md) 与 [`scripts/m5d_visual_walkthrough.py`](../scripts/m5d_visual_walkthrough.py) 已移除临时预览页并基于 7 款实建 UI 闭包及实时后端 HTTP 服务跑通四端 `--strict`（25 幅截图，含同源 `<iframe>` 内嵌返回闭环，`0` 溢出/`0` 未命名/`0` 低对比度/`0` JS 及 CSP 报错）；保留 RP05 五维硬件资源上限加固 [`tests/test_m5d_a11y_and_resource_bounds.py`](../tests/test_m5d_a11y_and_resource_bounds.py) 与完整门禁 [`tests/test_frontend_build_gate.py`](../tests/test_frontend_build_gate.py)、[`tests/test_m5c_packaged_backends.py`](../tests/test_m5c_packaged_backends.py)。

### 2. 分期打包状态与 M5 云盘账号隔离契约

- **七款第一方后端已打包启用**：每个包自带 `server.py`、所需的 `_vendor/hub` 模块和独立 React HyperGlass `ui/` 闭环。安装器按包启用专用 Unix socket，同时检查 socket 与回环 TCP 健康端口。生产 WebDAV 包仍需要经摘要校验的 ARM64 rclone，离线合约测试可省略它。
- **前端接入闭环**：7 个 `adapters/<id>/ui/index.html` 均已接入各自独立打包的 `./assets/<id>.js`、`./styles.css`、`./theme-init.js`，保留 `plugin-base-path`、`plugin-market-path`、`csrf-token`、`session-token` 及 `m5c-ui-engine="react-hyperglass"` 元数据契约。固件网关与已登录 LAN 市场均提供 `/apps/<id>/`；Hub 内嵌 `<iframe>` 自动隐藏重复外层顶栏并通过同源 `postMessage` 与 `[data-return-to-market]` 返回插件市场。
- **WebDAV 本地共享**：工作台 API 保存 HTTPS 和访客只读偏好；这些字段只描述配置。当前安装包提供远程 WebDAV 传输，未提供本地 5006 共享监听器。
- **Docker Compose 引擎**：仓库零捆绑二进制；[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py) 按序探测原生插件、受管二进制（`/data/plugin/dockerctl/bin/docker-compose`）与外部二进制，提供面向 RP05 `Docker 20.10.17` 默认锁定官方 ARM64 `v2.40.3`（SHA-256、SSRF/DNS Pinning、ELF64 AArch64 与 `version` 校验）及自定义 HTTPS 源的异步按需安装与受管卸载（保留 Compose YAML，不改 `/data/docker`）。
- **下载引擎**：Motrix 工作台回环探活端口为 `18123`（默认引擎端口 `8080`），qBittorrent 工作台默认引擎端口为 `18088`。两款插件保持严格独立封装，[`hub/services/download_service.py`](../hub/services/download_service.py) 提供按需受管容器引擎控制器（仓库零捆绑镜像、`/data >= 768 MiB` 余量门禁、`bridge` 回环绑定、按引擎最小权限配置、绝不碰 `bak/`、所有权标签校验卸载保留数据），并通过 **`/nas-data` 挂载隔离（qBittorrent）**、宿主机非零 `(uid, gid)` 探测与 fail-closed `DATA_POOL_OWNER_UNKNOWN` 保护、`PUID`/`PGID`/`UMASK=007`（qBittorrent）与 `--user <uid>:<gid>`（Motrix）、qBittorrent PBKDF2/`HTTP 204` 登录、`DataPoolSandbox` 业务子目录属主继承以及双向 `/nas/pool0/<owner>/data` ↔ 容器路径映射彻底避免覆盖 NAS 数据目录权限；配套只读 NAT 预检与需显式二次确认（类 UAC）的可选 `docker0` MASQUERADE 写/删接口，同时继续兼容外部引擎连接。
- **M5 云盘退出登录与账号隔离（115、阿里云盘）**：第一方后端（[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）已落地单活跃账号归属隔离、双模式退出（默认暂停保存断点 vs `wipeLocalData: true` 清理当前账号元数据/未完成产物并汇总已完成目录位置）、候选 App ID 内存先验后存、官方开放平台扫码协议与自动 `refreshToken` 续期；真实开放平台双账号并发/暂停续传及真实校验时点仍待获授权真实账号验收。

### 3. 尚未验证的真机与外部依赖条件

- Windows 桌面客户端新版 Shadow DOM 内联路径（`b8b6f9a`）、手机端及 P2P/蜂窝远端链路的客户端人工走查（`HW-08`），以及 SMB 客户端视角的 `.xiaomi-pcbackup-staging` 默认隐藏可见性。
- 外部真实 WebDAV 服务端双向同步，以及 `115sync` / `aliyundrivesync` 真实开发者 App ID 与真实账号扫码授权及外网令牌刷新（离线与未授权环境下严格返回真实状态，绝不伪造成功）。

---

## 三、下一步计划与入口

### 1. 下一位智能体的核心任务

PR #32（`feat/rp05-hardware-acceptance`）已完成步骤 1–8、第二轮洁净签名包实机全链路自动化验收（`HW-01`~`HW-07` 与真实重启 `HW-09` 全部通过，数据池 `1770 nassys:<owner>` 属主不变性闭环完成），详细脱敏实测见 [RP05 M5 验收与修复方案](RP05_M5_HARDWARE_ACCEPTANCE.md)。后续重点如下：

1. **客户端人工复核与外部条件收口（按需授权）**：跟进机主对 Windows 桌面端（`b8b6f9a`）、手机端、P2P/蜂窝与 SMB 隐藏目录的人工复核反馈；若有外部 WebDAV 与真实云盘账号授权，再补测 `HW-05`/`HW-07` 外部联调。
2. **PR #32 CI 校验与合流准备**：确认 PR #32 在 GitHub Actions 全量门禁与独立复审通过后，待机主明确确认合流至 `main`。
3. **上游锁定版本升级流程（按需）**：若 `lvmaple/minas_plugin` 或 `nijez/xiaomi-nas-plugin-market` 发布新提交需升级，先审计新增提交的许可证与差异，更新 [`upstreams.lock.json`](../upstreams.lock.json)，再运行 [`scripts/build_catalog.py`](../scripts/build_catalog.py)、[`scripts/verify_release.py`](../scripts/verify_release.py) 与全量测试。

### 2. 关键文档与代码入口

| 类别 | 入口 | 说明 |
| --- | --- | --- |
| 架构与路线 | [架构与决策](ARCHITECTURE.md) · [路线图](ROADMAP.md) · [上游记录](UPSTREAMS.md) | 目录结构、注册表锁、重启恢复与上游许可审计 |
| 安全与约束 | [零信任安全架构](SECURITY_ARCHITECTURE.md) · [安全缺口清单](SECURITY_AUDIT_GAP_LIST.md) · [运行环境限制](RUNTIME_CONSTRAINTS.md) | 认证边界、SSRF/沙箱策略、RP05 宿主机限制与桌面端实证约束 |
| 前端与设计 | [UI/UX 设计规范](UI_UX_DESIGN.md) · [前端技术栈约定](FRONTEND_STACK.md) · [`frontend/`](../frontend/) | HyperGlass 规范、React/Vite 工程与构建门禁 |
| 验收与部署 | [RP05 M5 验收与修复方案](RP05_M5_HARDWARE_ACCEPTANCE.md) · [部署与回退计划](DEPLOYMENT.md) · [验证清单](VALIDATION.md) · [设备管家整合](MONITORING_MERGE.md) · [M5d 审计报告](M5D_AUDIT_REPORT.md) | 实机阻断定位、U1-U8/U1b/U4c 实机结果表、步骤 5b–7 细化方案、发布校验与 M5d 审计 |
| 历史实机记录 | [RP05 验收交接](RP05-ACCEPTANCE-HANDOFF.md) · [单入口验收](NATIVE_ENTRY.md) · [旧前端验收](LEGACY_CLIENT_ACCEPTANCE.md) | RP05 实机联调与旧客户端兼容验收档案 |
| 核心后端代码 | [`hub/`](../hub/) · [`hub/services/`](../hub/services/) · [`adapters/`](../adapters/) | 安装器、网关、安全原语、7 款业务服务与插件模板 |
| 构建与测试 | [`scripts/build_catalog.py`](../scripts/build_catalog.py) · [`scripts/verify_release.py`](../scripts/verify_release.py) · [`tests/`](../tests/) | 离线目录构建、发布完整性校验与全量回归测试 |

---

## 四、更新日志

### RP05 实机问题建档与按来源分流修复推进（PR #32，2026-11-21 — 2026-11-23）

- 2026-11-23 18:45:41 提交2f0430b ：修复 受管下载引擎在实机运行中出现的宿主机数据目录属主覆盖、Motrix 写入权限/配置挂载与 qBittorrent v5.2 登录兼容问题，改将 qBittorrent 数据卷隔离挂载至 `/nas-data` 并对双引擎启用 fail-closed 属主校验与 `PUID`/`PGID`/`UMASK=007`，支持 Motrix `--user`、`/data` 挂载及业务子目录属主继承并兼容 `HTTP 204` 登录响应，同时完成第二轮洁净签名包 `HW-01`~`HW-07` 与 `HW-09` 实机验收
- 2026-11-23 00:59:20 提交b7faee2 ：新增 qbittorrent 与 motrix 独立受管容器引擎控制器（/data 余量校验、按引擎最小权限、所有权标签卸载保留数据）及只读预检 + 类 UAC 二次确认可选 docker0 NAT 接口并重编双插件 UI（步骤 7）
- 2026-11-23 00:38:37 提交5bb2d93 0d5650e ：新增 dockerctl Compose 引擎探测与官方 ARM64 v2.40.3（SHA-256、SSRF/DNS Pinning、ELF64 与 version 校验）及自定义 HTTPS 源异步按需安装、受管卸载与前端交互并重编 UI（步骤 6）
- 2026-11-22 23:04:58 提交cf92a05 ：新增 /etc/cron.d/xiaomi-plugin-hub-restore 与 boot-restore.sh @reboot 开机恢复闭环、卸载清理及 restore_managed 持久化可选 docker0 Bridge NAT 幂等重放（步骤 5b）
- 2026-11-22 21:17:54 提交4a50bdd ：新增 步骤 5b、6、7 细化实施方案定稿并同步交接任务清单
- 2026-11-22 20:56:01 提交fabd6cb ：新增 RP05 两次重启对照（`U1b` `crond` `@reboot` 恢复全链路）、三阶段 bridge NAT 对照（`U4c`）、真实浏览器 TOTP `aal2` 与安卓 `391px` 溢出复验回填
- 2026-11-22 20:22:38 提交752210c ：修复 市场与恢复 systemd 单元缺少 `RequiresMountsFor=/data`、默认 `PATH` 与恢复后拉起市场服务的问题（步骤 5a）
- 2026-11-22 19:05:37 提交881ed40 ：修复 PC 备份跨目录暂存触发 `EXDEV` 退化复制的问题，改为备份目标目录内按需点目录暂存以恢复 O(1) `os.replace`（步骤 4）
- 2026-11-22 15:21:12 提交a9910eb ：优化 PR #32 规划口径，校准步骤 3 类 UAC 可选 TOTP 原则、明确步骤 7 可选 NAT 策略并补充 `U1b`/`U4c` 实机探测清单
- 2026-11-22 14:16:44 提交86fbb3e ：新增 RP05 实机 `U1-U8` 六项只读采证、四项受控检测及三端写操作请求核实结果脱敏回填
- 2026-11-22 14:00:27 提交b8b6f9a ef64407 ：新增 前端三端宿主 `switch` 分流（`desktop_micro_app` Shadow DOM 内联挂载、`lan_browser` 直开、`mobile_app_webview` 保持同源 `iframe`）并补全 `dockerctl` 桌面内联走查门禁
- 2026-11-22 13:55:01 提交f3ed514 ：新增 插件中心默认独立 HTTPS LAN 监听（`0.0.0.0:18443`）与持久化自签 ECDSA P-256 证书接入
- 2026-11-22 09:28:15 提交501c542 05ba89b ：新增 Windows 小米智能存储桌面端（1.0.9 / extVersion 503）运行限制实证、三端入口 `switch` 分流方案及 `U1-U8` 实机能力边界查证手册
- 2026-11-22 09:28:15 提交386f290 ：修复 Windows 小米 App 经 `app_proxy` 发起写操作触发 `Cross-origin request denied` 的问题，改为按通道 `switch` 放行应用宿主非网页来源（保持 `lan_direct`/`lan_panel` 严格同源及外部 `http(s)://` 拦截）并补充零敏感 403 脱敏日志
- 2026-11-22 09:28:15 提交7536aad 9ac1b93 ：新增 RP05 固件 `1.0.9.464` M5 首轮全量实机检查矩阵，记录 `HW-01`~`HW-09` 实测证据与开机恢复、桌面 App 空白、跨源拒绝、默认 LAN 入口、PC 备份 `EXDEV` 及外置引擎等阻断项

### M5c 彻底收束与 M5d 全端视觉/无障碍/资源加固（PR #31，2026-11-17 — 2026-11-21）

- 2026-11-21 13:21:29 提交2593a8f ：修复 局域网根入口返回路径、云盘扫码授权与 Docker 后台操作结果的衔接，四端走查同步校验目录弹窗和异步镜像拉取。
- 2026-11-21 11:56:00 提交056eb65 ：优化 四端无头 Chromium 严格走查门禁（`scripts/m5d_visual_walkthrough.py`），移除临时预览页并接入全部 7 款实建独立 UI 闭环与第一方后端 HTTP 服务，通过含内嵌 `<iframe>` 单顶栏与返回闭环在内的 25 幅截图 `--strict` 验收
- 2026-11-21 11:39:38 提交5a5c6b8 a8ae931 ：新增 7 款 M5c 前端工作台 `live` 模式全链路 API 联调（含零依赖 ISO-18004 SVG 二维码与按插件会话隔离）、Vite 单插件独立构建闭包（`adapters/<id>/ui/`）、CSP 合规独立入口页及 `hub/web/app.js` 内嵌 `iframe` 单顶栏/返回/主题同步桥接，并补全构建隔离与跨平台双入口门禁测试
- 2026-11-21 02:34:19 提交d42db44 539c1ca 9c987da c5cda75 ：新增 七款工作台后端随签名包独立安装，并通过固件入口或已登录的局域网市场访问各自的服务与会话
- 2026-11-21 01:51:38 提交c8fb47a ：新增 四端 Chromium CDP 自动化视觉与无障碍门禁脚本（`scripts/m5d_visual_walkthrough.py`）、CI 严格门禁与 M5d 第一阶段审计报告
- 2026-11-21 01:33:18 提交b217a14 ：修复 四类客户端视觉及基础无障碍缺陷，去除搜索框双清除按钮、修复 ShadowRoot `.dm-shell` 深浅色切换与窄屏溢出、补齐 `aria-label`/`htmlFor`/`aria-hidden` 双层弹窗隔离及 `--status-system-text` 对比度并重编静态产物
- 2026-11-21 01:32:24 提交7efab97 ：优化 面向 RP05 硬件约束的后端资源上限，将云盘/PC 备份暂存全量迁至 `/nas/pool0`、合并分片刷盘并保留“先 `fsync` 分片后落盘断点”及 O(1) 同文件系统晋升，新增 HTTP 有界并发槽、有界子进程管道流、`PBKDF2`/镜像拉取并发限流与数据池剩余空间保护

### M5c 第一方后端闭环与全仓零信任安全加固（PR #30，2026-11-13 — 2026-11-20）

- 2026-11-20 22:54:48 提交9ac9c98 ：修复 目录完整性校验按文件名而非相对根目录路径排除元文件，导致子目录残留同名 `SHA256SUMS.txt` 或 `verification.json` 逃逸校验的问题
- 2026-11-20 22:51:49 提交0fe9dc7 ：修复 部分场景下由仓库构建脚本显式传入空插件列表时，仍可构建空目录并覆盖旧目录的问题（直接取消空插件列表构建并在替换前校验暂存目录完整性）
- 2026-11-20 21:56:52 提交826086f c43fe33 e5c8d90 ：修复 安装器覆写 systemd/Nginx 单元及凭据文件在磁盘写满时可能截断原文件、以及 Windows 下缺少 `O_BINARY` 将 LF 转为 CRLF 的问题，统一改为二进制原子替换并补齐跨平台测试
- 2026-11-20 18:20:30 提交a0ad11b ：修复 115 与阿里云盘下载目录遍历遇到缺失或未知条目类型时静默跳过、误判为空目录并清空传输账本的问题
- 2026-11-20 21:40:01 提交e6adcd0 270c341 8a2d92e 0175909 55fda3b ：修复 目录构建直接覆写输出目录及异常中断后可能误删有效备份或私钥的问题，改为先暂存构建再原子切换，并前置崩溃恢复与共享只读完整签名校验
- 2026-11-20 16:28:48 提交6ab245d ：优化 下载后端状态轮询写盘策略，仅在任务字段实际变化时标记脏状态并持久化
- 2026-11-20 16:17:28 提交ab04184 ：修复 PC 备份页面 CSP `connect-src` 拦截本机伴侣服务固定回环地址连接的问题
- 2026-11-20 16:09:52 提交16163f7 ：修复 局域网登出在未获得服务端确认或 401 过期前即清除本地登录态的问题
- 2026-11-20 17:45:39 提交33bded3 8412b33 ：修复 受管恢复与桥接迁移忽略 `systemctl` 返回码及崩溃后丢失待重载/重启意图的问题，改为先持久化意图标记再修改单元与令牌
- 2026-11-20 17:44:55 提交9d44d21 2575fed ：修复 115 目录分页响应提前返回空页或非法 `count` 时误判为空目录并清空下载断点的问题
- 2026-11-20 10:28:32 提交fc54e43 ：修复 安装失败回滚误停既有恢复服务、卸载缺少符号链接防护及 PC 备份提交阶段并发上传竞争的问题
- 2026-11-20 09:29:33 提交f7d50e8 ：修复 插件签名包解压缺少严格路径校验与流式大小上限的问题，改为有界流式安全解压
- 2026-11-20 09:00:00 提交feedb32 ：修复 Docker Compose 执行继承宿主机敏感环境变量，以及 PC 备份伴侣服务未响应取消与错误载荷的问题
- 2026-11-19 16:17:46 提交09e0035 ：修复 插件中心内联挂载插件时若同步触发返回回调，未及时执行退出清理的问题
- 2026-11-19 16:16:50 提交b8cd2fb ：修复 云盘删除任务写盘失败回滚时整表覆写队列、导致期间已出队的其他任务被重复入队的问题
- 2026-11-19 16:15:01 提交7a95731 15a1193 aed287a ：修复 IPv4-translated 与 RFC 8215 本地 NAT64（`64:ff9b:1::/48`）SSRF 绕过、Compose 挂载绕过及 `/catalog/icons/` 路径穿越问题，对歧义 NAT64 网段直接拒绝
- 2026-11-19 11:50:26 提交fff45ce ：修复 云盘传输并发围栏与回滚竞态、插件中心内联主题同步及 PC 伴侣构造函数令牌校验缺口
- 2026-11-19 16:20:21 提交1da2579 aaffba6 ：修复 PR #30 前存量 `devicemanager` 状态文件升级迁移中断的问题，并统一服务端代理属性校验风格
- 2026-11-18 17:52:59 提交f1d0d8e ：修复 网关转发剥离静态资源 `?v=` 缓存参数及接受含非法字符网关令牌的问题，损坏令牌启动时自动重建
- 2026-11-18 17:49:28 提交fbc6b5f ：修复 PC 伴侣 `--companion-token-file` 未拦截符号链接/硬链接与控制字符令牌的问题
- 2026-11-18 17:48:24 提交3cbea28 7c8f489 ：修复 令牌非恒定时间比较及 Unix Socket 生产模式未配置 `proxy_token` 时漏校 `cgi_proxy_token` 的问题
- 2026-11-18 15:01:42 提交630e137 ：修复 会话吊销落盘失败时非溢出吊销记录丢失的问题，改为在内存中持续保留吊销状态
- 2026-11-18 14:52:27 提交ce4c08c ：修复 PC 伴侣日志泄露外置令牌与 `devicemanager` 冗余会话代次字段，并新增独立 `_vendor` 运行时导入冒烟校验与显式 `nas_root` 参数
- 2026-11-18 14:47:54 提交5e9bc1a ：优化 局域网登录全局冷却策略，豁免近期已认证的可信登录源并向前端返回限流作用域提示
- 2026-11-18 14:44:58 提交4396871 ：修复 历史桥接单元仍指向旧版插件中心凭证路径的问题，自动迁移并升级 `devicemanager` 至 `1.0.0-hub.5`
- 2026-11-18 14:44:58 提交3451a92 9fc5a56 ：修复 慢速 HTTP 请求体绕过读取超时及非法认证载荷误触发登录限流的问题，补充总读取截止时间并兼容模拟流对象
- 2026-11-18 14:36:02 提交a046372 4070339 ：修复 会话吊销表满容与 Hub 会话代次来源分裂的问题，统一单一 `sessionEpoch` 真相源并在容量溢出时全通道递增代次
- 2026-11-18 08:48:40 提交5d5c0f9 ：优化 三大服务端监听队列上限至 64，缓解并发突发连接被内核丢弃的问题
- 2026-11-18 08:40:51 提交4bafab0 3ed502c ：优化 PC 伴侣服务为纯标准库零依赖单文件实现，移除命令行 `--companion-token` 暴露并提前拦截非法 Host/Origin 与慢速 POST 排空超时
- 2026-11-18 08:38:48 提交2289496 2968b68 56db8e3 ：修复 云盘控制面与数据面绕过安全 opener、DNS 重绑定及已关闭 `HTTPError` 读取异常的问题，改为连接期固定已校验 IP 并全链路注入 `opener_factory`
- 2026-11-18 08:32:00 提交d552edb ：新增 每插件独立网关代理令牌与 `vendorModules`/`_vendor` 自包含运行打包能力，解除子插件对 `plugin-hub` 目录的运行时耦合
- 2026-11-18 08:25:23 提交4f91514 ：修复 Docker Compose `cap_add` 权限收敛不足的问题，改为最小白名单校验
- 2026-11-18 08:24:18 提交b9064f4 ：修复 局域网登录限流非原子、锁内执行 PBKDF2 阻塞以及 TOTP 时钟回拨重放的问题
- 2026-11-17 20:57:48 提交752500a dbacd2a b5ca9ec 6e8921d 93deaeb ：修复 全仓多轮安全自查暴露的 HTTP 帧边界、POST 排空超时、umask 0077 权限、符号链接父目录、DN 边界及 `SIGTERM` 优雅停机问题
- 2026-11-17 18:58:59 提交f1e8bd8 1492df7 d2addb0 942cdbb ：修复 多轮自查暴露的 `rclone` 停机退出码归类、传输重定向/Range/IDN 规范化、代理隔离、115 非目录路径拦截及线程清理问题
- 2026-11-17 18:59:00 提交a20c656 94a4f1b e798544 0afbb08 ：修复 前端多轮自查暴露的 ShadowRoot 主题与焦点隔离、空令牌同步、401/登出联动、图表有限值护栏、弹窗层级及实时日志路由问题
- 2026-11-16 23:49:14 提交1652e8b f52634b d5ce776 7de54e9 ：修复 复审暴露的 `cgi_proxy_token` 与 `proxy_token` 分离、非 mTLS HTTPS 入口、Cookie/UID 规范化、注册表软链防护、认证代次轮转及崩溃日志问题
- 2026-11-17 00:01:38 提交b177ba0 71465f3 ：修复 Docker Compose YAML 解析与 network/tmpfs/日志隔离，以及 WebDAV `rclone` 停机与并发隔离问题
- 2026-11-17 00:45:35 提交352d9c1 3051c45 188e559 ：修复 云盘传输错误映射、生命周期围栏、清理结果代次回传、上传状态预记录及过期二维码淘汰问题
- 2026-11-16 17:50:02 提交ae79dc2 ：修复 认证头信任边界与直连 mTLS 耦合问题，绑定网关代理令牌并在 Nginx 剥离客户端伪造头
- 2026-11-16 17:36:49 提交cfcc5d4 d74cd58 ：修复 Docker 长耗时操作触发 503 网关超时及概览接口历史记录膨胀的问题，改为异步操作轮询与非阻塞栈读取
- 2026-11-16 17:41:00 提交543627b 0ff35ce ：修复 云盘任务创建与退出接口未校验 `expectedAccountId` 与 `sessionEpoch` 导致跨账号误操作的问题
- 2026-11-16 15:03:06 提交86d5f4c 982ee42 eedb90f d2cd00a aa3a113 ：修复 全仓复审暴露的 DEL 控制字符拦截、容器别名冲突、Compose 挂载回滚、磁力 BEP-9 解析、PC 备份目录 tombstone 恢复及已完成任务误暂停问题
- 2026-11-16 15:43:54 提交9e3411a c90a644 eee2fb8 2826b72 ：修复 Docker Compose 更新直接覆盖线上配置及重试覆盖未确认候选文件的问题，改为独立暂存并在前端展示未确认部署状态
- 2026-11-16 15:45:38 提交6fb6095 4a95f13 5731681 ef63bb4 ：修复 WebDAV 连接变更污染运行态、路由摘要未刷新、读写字节上限不对称及定时任务未在锁内复核到期状态的问题
- 2026-11-16 15:53:56 提交2ad54ad 3009728 ：修复 PC 备份最新已提交会话重复提交不幂等，以及前端文件夹桥接与草稿路径丢失边界空格的问题
- 2026-11-16 09:58:08 提交b7f93d7 2b1ef1e 35eb52b 4e8e168 ：修复 云盘、WebDAV、数据池沙箱与局域网登录密码中合法边界空格被意外裁剪的问题，并检测云盘下载目标冲突
- 2026-11-16 09:50:22 提交f66ee37 1b41a42 8499ee0 4fd481b bd0b677 ：修复 云盘扫码重扫、OAuth 令牌刷新落盘失败回退、并发建任务与登出回滚竞态，以及建目录前未先校验云路径与账号状态的问题
- 2026-11-16 10:00:21 提交e627536 ：修复 局域网登录非凭据错误被计入失败次数触发误限流的问题，改为仅无效密码或 TOTP 计入
- 2026-11-16 06:47:54 提交9408523 29e38e4 2cadd19 ：修复 首轮全仓自查暴露的沙箱校验、HTTP 边界、原子落盘、TOTP 登录、原生桥接及各工作台定时/生命周期护栏问题
- 2026-11-16 01:05:28 提交e6b0e40 c5256a3 ：修复 PC 备份 `relPath` 边界空格被裁切、清单目标重复及临时文件/tombstone 名称超出 255 字节 `NAME_MAX` 上限的问题
- 2026-11-16 01:13:59 提交b994c3c 4fb6dc7 ebbd7e7 ：修复 云盘清理登出前未检查数据池就绪、任务未先落盘即入队及高频进度写盘放大问题
- 2026-11-16 01:15:51 提交2f89357 b99e590 296497f ：修复 WebDAV 部分落盘产生无密码连接及写盘/调度失败后内存状态未回滚的问题，改为两阶段凭据提交与失败回滚
- 2026-11-16 01:17:58 提交8ed1de5 84c3924 ：修复 Docker Compose 部署失败未还原旧定义、暴露未提交栈及镜像时间戳丢失数字时区偏移的问题
- 2026-11-15 23:24:43 提交6b52e42 476955a ea73e6f ：修复 PC 备份等长大文件重试复用过期 `nasStat`、提交前删除缺少归属日志及崩溃残留未清理的问题
- 2026-11-15 23:24:43 提交75d18fd 6ebfdfc 9bccd3c dd0ed2d ：修复 下载引擎在父子保存目录共存、离线清理、大清单读取与写盘失败下的兄弟文件保护、状态回滚及 qBittorrent `priority=0` 跳过问题
- 2026-11-15 01:44:36 提交680f1ee d8479af ：修复 数据池与暂存区父目录链路在路径解析前未校验符号链接逃逸的问题
- 2026-11-15 01:50:02 提交a0afa9c 4be19cd 29ae338 ：修复 PC 备份未认领文件保护、目录 tombstone 追踪、数据池离线删任务保留延迟清理及提交中途 `ENOSPC` 渐进式恢复问题
- 2026-11-15 02:39:03 提交abe3d73 1a44a29 1db2e3f 1a9fbc6 0b04053 cc701fe 7b95862 ：修复 下载任务删文件前校验文件指纹、延迟取消后台回收、加任务前容量预检、零字节文件允许、校验快照卸载至 sidecar 及 qBittorrent 关联意图预持久化问题
- 2026-11-15 02:20:41 提交6afa056 bd7a890 3cc2e6b 7be23ee 5a3e894 ：修复 云盘与 WebDAV 上传前未校验源目录可读、云盘自动重命名按 `remoteFileId` 对账、下载续传本地 SHA-1 复核及异常后保留定时重试的问题
- 2026-11-14 20:57:39 提交1ada0a3 1ce5f42 51fb296 ：修复 数据池沙箱路径锚定不严与暂存区混入用户数据目录的问题，统一锚定 `/nas/pool0/<owner>/data` 并移除 `/MiShare`
- 2026-11-14 21:11:50 提交895eb1a f5a75fe c44dbaf ab0bb85 ：修复 下载后端重启状态超限、删除已完成任务误删已有文件、延迟取消未持久化及重复磁力任务拦截问题
- 2026-11-14 21:28:11 提交163b9a7 572e260 9f402e7 fe020f8 ：修复 PC 备份重叠目录检测未规范化路径、`.del` 覆盖、误归档外部目录及等长修改漏检问题
- 2026-11-14 21:51:11 提交c99e427 8be259a b430770 ：修复 云盘跳过已提交上传前未核验远端文件存活，以及网络抖动误判令牌过期中断定时重试的问题
- 2026-11-14 21:50:03 提交a5ecb23 ：修复 并发部署同名 Docker Compose 栈导致配置文件互相覆写的问题，改为按栈名串行加锁
- 2026-11-14 21:56:45 提交9646fe1 ：修复 独立插件框架样式加载与 iframe 沙箱约束不足的问题，移除 `devicemanager` 宿主回退
- 2026-11-14 18:08:01 提交afc0eff 84a8607 6d8f70b d5e0523 b063488 57d8408 7dcdd51 ：修复 qBittorrent 延迟入队标签持久化、WebDAV 异步互斥同步与卡死看门狗、PC 备份数据池暂存与文件/目录切换、云盘 PKCE 持久化与按账号串行续期问题
- 2026-11-14 17:20:30 提交bd93f75 ：移除 意外纳入版本追踪的本地 `.opencode` 目录并补充 `.gitignore` 规则
- 2026-11-14 11:46:47 提交395d5e4 93009ed 91493f9 ：移除 前端跨插件切换栏与市场顶栏快捷预览，将插件 UI 与插件中心解耦并确立严格单插件独立视图架构
- 2026-11-14 11:52:50 提交100c19d 4b471f8 ：修复 原生网关 `/api/compose/up` 请求体上限不足、缺失浏览器 Origin 校验及未转发对端上下文的问题
- 2026-11-14 12:34:57 提交7b57795 fc21472 7c50ec2 be60444 ：修复 部分损坏认证/冻结状态未 fail-closed、IPv6 内嵌与非规范 IPv4 SSRF 绕过、Compose 命名卷越权及多命名模式下误删已有文件的问题
- 2026-11-14 00:24:11 提交4e14162 36c300e 0f7d8e2 753dfff b4f7abf 4af64f2 01db950 ：修复 Hub 安全状态目录与恢复扫描耦合、损坏 `lan-auth.json` 降级关闭 MFA、直连限流信任可伪造 `X-Real-IP` 及原生桥接门禁/体长/查询白名单缺口
- 2026-11-14 08:42:12 提交67108a2 1f266f2 2327826 ba181e5 ：修复 Docker Compose 变量插值绕过、WebDAV 凭据未绑定远端源且缺少后台周期调度，以及 PC 备份过期会话回写（返回 409）问题
- 2026-11-14 09:01:38 提交0d37adf 014c5ad 3766d99 9259a7f 383dc9c ：修复 Motrix 运行时探活端口冲突（迁至 `18123`）、磁力 tracker/BEP-9 SSRF 校验、qBittorrent HTTP 种子标签关联及状态实时对账问题
- 2026-11-14 09:57:57 提交7fe2195 eee1f76 3c9b184 64d4810 76fd2f9 6cb5f69 c028c2f ：修复 115/阿里云盘 `wipeLocalData` 布尔校验、下载 `.part` 路径哈希防冲突、115 官方扫码状态轮询、重启任务自愈、CDN 合法 JSON 放行、跨轮增量清单与 `refreshToken` 自动续期问题
- 2026-11-13 11:08:58 提交2f3ffec ad22e8f ：修复 Docker Compose 行正则审计易绕过及按容器 ID 操作可绕过 `miot_central` 保护的问题，改为严格 AST 解析与容器 ID 反查
- 2026-11-13 15:04:55 提交ae98e84 8d7f83e 1302e11 ：修复 下载后端缺少真实 Motrix v2 HTTP RPC / qBittorrent WebAPI 驱动及完成清单校验的问题
- 2026-11-13 22:00:45 提交33c1a50 e8caf91 4004118 f334f64 5ad0175 5a3dc7d 4895fec 5791867 d976726 ：修复 云盘后端模拟传输与协议缺口，落地 115/阿里云盘真实开放平台分片协议、会话代次围栏、刷盘检查点与 16 分片身份账本
- 2026-11-13 12:38:06 提交d24f9fa eecf386 fbe558b ：修复 PC 备份大文件校验内存占用与清单读写上限不对称，改为 64 KiB 流式 SHA-256 与清单分拆，并修复分级风控丢失极端事件窗口的问题
- 2026-11-13 10:36:37 提交a3a533f 8766ad9 787747d b94a9f8 dff23bd ：新增 全仓零信任安全基线核心模块（`hub/security.py`）与 7 款第一方后端服务（`115sync`、`aliyundrivesync`、`pcbackup` 及 PC 伴侣、`dockerctl`、`webdav`、`qbittorrent`、`motrix`）

### M5a / M5b / M5c 前端 HyperGlass 工作台与零信任规范（PR #24–#29，2026-11-08 — 2026-11-13）

- 2026-11-13 09:24:14 提交3681f60 e33c021 1d6e760 2759823 4f9d824 b1ab43e 3080c23 85d8dc0 ：新增 M5c 存储、容器、云盘同步、下载与 PC 备份 HyperGlass 前端工作台、纯状态机与 `AdaptivePicker`/`FolderBrowserModal` 基础组件
- 2026-11-13 09:24:14 提交7dfb8b3 597ce9c 30cc2cd 8eb2b96 cd3a64a 98cb16d 83bb9e5 7c34d87 2d61875 ：修复 M5c 工作台 live/demo 模式数据串扰、未确认实时状态被误当真机事实展示，以及二维码过期触发与 ShadowRoot 焦点恢复问题
- 2026-11-13 09:24:14 提交18615bf 8f6b0c0 76addf1 3e26878 5ad058c 3613dc7 5281b47 ：修复 PC 备份伴侣回环地址/`local_pc` 作用域与 CORS 预检契约不统一、CSS 变量选择器错位及受管端口与 `spec.json` 不一致的问题
- 2026-11-13 09:18:47 提交94af5af ：新增 M5b 设备管家 HyperGlass 监控工作台与共享图表/进度条前端原语
- 2026-11-13 09:18:47 提交3b0c2d4 d6c3178 18fdafa 332f048 b3e52f8 f3c8d68 ：修复 设备管家 UPS 策略并发解锁、单请求超时看门狗、单实例 `clientSeq` 乱序拒收（HTTP 409）与图表断档绘制问题并补齐 E2E 测试
- 2026-11-09 15:10:05 提交7554528 ：修复 `docs/FRONTEND_STACK.md` 中受损的 UTF-8 乱码字符
- 2026-11-08 21:16:00 提交20a8b6a ：新增 全仓前后端分离与前端零信任安全架构基线规范（Issue #25，`docs/SECURITY_ARCHITECTURE.md`）
- 2026-11-08 19:06:10 提交7887ee6 8e82c5b 71a3e79 19f318b ：新增 M5a React + TypeScript + Vite 前端工程基座与插件中心切片，接通局域网登录、确定性构建门禁并清理过期吊销令牌

### RP05 实机单入口验收与设计规范定稿（PR #11–#23，2026-11-07 — 2026-11-08）

- 2026-11-08 12:50:35 提交ddbe211 ：新增 NAS 运行环境限制与直连/App 双入口前端策略规范（`docs/RUNTIME_CONSTRAINTS.md`）
- 2026-11-08 12:11:24 提交6553d57 9fce638 997b08d 336d7f6 ：修复 旧版桌面端插件分类、设备管家内嵌容器导航及 Electron Shadow DOM 挂载与字体继承问题
- 2026-11-08 00:17:21 提交2d1850b 81b9011 087adb9 ：修复 RP05 单入口受认证只读聚合与固件移除旧客户端条目的目录状态汇报问题
- 2026-11-08 00:14:51 提交4b8a8a8 aa6b283 44989f0 ：新增 HyperGlass UI/UX 全端设计规范（Issue #12）与前端技术栈协同约定（Issue #16），并同步架构文档状态
- 2026-11-07 18:54:16 提交c7c6305 e2929cf d08844a ：新增 115/阿里云盘账号隔离缺口记录、分级退出登录与候选 App ID 先验后存需求基线

### M0–M4 基础架构、8 插件统一目录与设备管家整合（PR #1–#9，2026-11-06 — 2026-11-07）

- 2026-11-07 12:27:29 提交4f57d8a 64497c9 696bf4c e9ba931 be0479e ：修复 管理员客户端鉴权、SemVer 预发布排序、Unix Socket 代理组隔离及服务私有 umask 与状态文件权限问题
- 2026-11-07 13:40:57 提交cfa57f2 205deca 11799a3 ：修复 Motrix `ws-ticket` 暴露在全局可读 systemd 单元与服务可写文件的问题，改为 root 所有且组只读的 `dir_fd` 安全打开
- 2026-11-07 14:16:07 提交c2401b9 cf936f7 23e0e73 f36598b ：修复 Unix Socket 上早期鉴权/路由拒绝 POST 请求时未单次排空小请求体导致客户端连接重置的问题
- 2026-11-07 00:03:46 提交9329e11 2f8b9fa e3cb7eb 5ada4b4 5d999dc ：新增 自研统一设备管家插件 `devicemanager`（单调时钟监控、SMART 休眠保护与默认关闭的 UPS 自动关机），并移除重复的 `sysmon`
- 2026-11-06 23:25:34 提交3732f1f ：新增 M4 插件中心自研 Web 服务（`hub/server.py`）、响应式前端、`SHA256SUMS.txt` 清单及发布完整性/隐私扫描校验器（`scripts/verify_release.py`）
- 2026-11-06 23:06:30 提交8bf905a a13befe ：新增 M3b 市场插件统一构建与安装支持（`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync`），补齐 `requirements` 安装、`rclone` 摘要校验与全插件开机恢复
- 2026-11-06 22:29:25 提交b005858 1e8dc28 ：新增 M3a `motrix` 离线适配、`ws-ticket` 代理与前端补丁注入，并支持卸载/回退时停用 `motrix-server` 容器
- 2026-11-06 21:11:48 提交cf91e47 af1c464 7ae454d ：新增 M2b `pcbackup` 离线适配与旧状态目录首次单向原子迁移，确保停服失败时中止破坏性回退
- 2026-11-06 21:09:14 提交bb07b2e b191482 dbd0248 ：新增 M2a `dockerctl` 离线适配、Compose 数据单向迁移与 GitHub Actions Linux CI 自动化验证
- 2026-11-06 19:20:53 提交06f833e 12b0ec2 39f5937 ：新增 M1 离线插件中心基础框架（P-256 分离签名、带锁 `.list` 注册表协调与事务级安装/恢复）及旧恢复服务平滑交接
- 2026-11-06 19:04:52 提交52ecd7e c43e99d 6c5c1c9 ：新增 M0 项目架构与交接基线，锁定上游仓库提交（`upstreams.lock.json`）并完成许可证与 `pcbackup`/`motrix` 契约审计
