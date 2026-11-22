# 小米 NAS（RP05）M5 全量实机测试与验收清单

本文档记录基于 PR #31（`feat/m5d-visual-a11y-perf`，基线提交 `da16bae`）叠加推进的 **RP05 实机验收清单与结果**。

> [!IMPORTANT]
> 本轮采用全新安装，直接替换开发期测试版本，沿用基线提交中的版本号。移动端和真实云账号本轮跳过。重新启动、卸载与外部账号操作仍须按批次取得授权。

---

## 一、目标设备、前提条件与安全边界

- **目标硬件与固件基线**：小米 NAS `RP05`（4 核 ARM Cortex-A55、约 `3.73 GiB` 物理内存、零 Swap、内置 `/data` eMMC、外挂 `/nas/pool0` 数据池），固件基线 `1.0.9.464`。
- **上游假设**：假设 PR #31 上的离线修复与静态闭合稳定并在合流后生效，若 PR #31 新增修复，需先将本分支 rebase 至最新基准再展开对应实机回归。
- **核心约束文档**：
  - [部署与回退计划](DEPLOYMENT.md)
  - [验证计划](VALIDATION.md)
  - [开发与运行环境限制](RUNTIME_CONSTRAINTS.md)
  - [零信任安全架构规范](SECURITY_ARCHITECTURE.md)
  - [M5d 审计报告](M5D_AUDIT_REPORT.md)
  - [RP05 验收交接（历史基线）](RP05-ACCEPTANCE-HANDOFF.md)
- **存储与权限红线**：
  - 仅操作 `/nas/pool0/<owner>/data` 下的业务目录，绝不枚举、挂载、写入或干预固件维护的动态备份目录 `/nas/pool0/<owner>/bak`。
  - 严禁硬编码或自动创建预设个人目录，严禁在日志或提交中记录真实账号 ID、设备 IP、证书、令牌或私人目录/文件名。
  - 执行部署前须确保原状态备份与单键回退路径可用。

---

## 二、真机验收矩阵

| 编号 | 验收域 | 核心验证点 | 当前状态 |
| --- | --- | --- | --- |
| `HW-01` | 官方应用共存与 Hub 双入口 | 官方应用市场、`xunlei`/`baidunetdisk` 等官方条目正常，社区插件中心经固件网关与局域网直连（口令/TOTP 登录、登出）双通道可用，认证与 CSRF 边界有效 | 部分通过，默认 LAN 入口缺失 |
| `HW-02` | 设备管家（`devicemanager`） | 全新安装基线签名包 `1.0.0-hub.6`，CPU/内存/存储/网络/IO/温度与 24h 曲线实机采样正常，`SMART` 轮询尊重 `standby` 不唤醒休眠机械盘，UPS 策略开关响应与状态同步正常 | 部分通过，App 写操作失败 |
| `HW-03` | `dockerctl` 容器管理 | 受管 Unix Socket 与健康端口探活，总览、日志、镜像排序、安全允许列表内 Compose 部署与操作正常，对 `miot_central`（别名/短长 ID/批量操作/重启策略降级）严格阻断 | 部分通过，Compose 不可用 |
| `HW-04` | `pcbackup` PC 增量备份 | 单文件本机伴侣配对、桌面文件夹选择、`/nas/pool0/.xiaomi-plugin-hub-staging/` 外挂池暂存与 O(1) 提交晋升、断点续传、Type B 完成确认与 `.del` 删源保护 | 部分通过，O(1) 晋升失败 |
| `HW-05` | `webdav` 文件同步 | 合法远程 WebDAV 连接保存与凭据源绑定、目录浏览、双向定时同步与 `rclone` 并发/容量阈值护栏（注：当前仅提供远程同步，不含本地 5006 共享监听） | 基础检查通过，远端同步未测 |
| `HW-06` | `qbittorrent` & `motrix` 下载 | 外接下载引擎/凭据配置下，真实任务添加、限速步进、暂停/恢复、落盘完整性校验（Type B 未校验前保持进行中确认态）与安全删除不误删兄弟目录 | 基础检查通过，真实下载未测 |
| `HW-07` | `115sync` & `aliyundrivesync` 云盘同步 | 真实开放平台 App ID 先验后存、SVG 二维码扫码授权、按 `account_id` 严格隔离、断点续传、令牌自动刷新以及双模式安全退出（暂停保断点 vs 勾选清理本地状态） | 基础检查通过，账号流程跳过 |
| `HW-08` | 四类真实客户端 UI 与导航 | PC 小米 NAS App、移动端 小米 NAS App WebView、桌面端 Chromium、移动端 Chromium 下：无双顶栏（`m5c-ui-engine` 内嵌去重）、深浅色联动、「返回插件市场」闭环、窄屏 `0px` 横向溢出、独立单插件无串栏 | 部分通过，Windows App 工作台空白 |
| `HW-09` | 生命周期、重启恢复与硬件开销 | 本轮验证全新安装与卸载，卸载不误删用户数据池、清理自身凭据并阻止旧恢复服务复活，授权重启后按需自启，`top`/`free`/`iostat` 观测 `/data` 零负载暂存且内存安全富余 | 未通过，整机重启后未自启 |

---

## 三、本轮实测记录

2026-11-21，RP05 固件 `1.0.9.464`，验收提交 `cef572e`，程序基线 `da16bae`。八个固定版本包在构建端通过签名、28 项校验和与隐私扫描，在 NAS 上再次验签。全新安装后，八个 Unix socket 和八个回环健康端口均返回 HTTP 200。以下状态以用户实际可用的入口为准。

| 验收项 | 实测结果 | 剩余问题与复验条件 |
| --- | --- | --- |
| HW-01 | Windows 小米智能存储 `1.0.9.212` 的官方市场同时列出迅雷、百度网盘和社区市场。社区入口可打开，显示 8/8 已安装。安装前后核对的五个官方注册条目内容一致。 | 默认市场 unit 提供固件入口和回环健康探针，未部署可供桌面浏览器直接登录的 LAN 业务入口。临时回环业务监听经 SSH 转发后，Chromium 口令登录成功，登出后访问受保护接口返回 401。独立临时认证配置下，缺少 CSRF 返回 403，启用 TOTP 后仅用口令返回 401，加入有效动态码后返回 200。默认 LAN 双入口验收仍未通过。 |
| HW-02 | Windows App 可见 CPU、内存、存储池、网络、磁盘 I/O、温度和 UPS 供电状态。采样值变化，历史文件形成多个采样点。 | 在市电正常、策略关闭时点击 UPS 开关，显示 `Cross-origin request denied`，未能开启。尚缺完整 24 小时观察及磁盘自然休眠前后的 SMART 对照。 |
| HW-03 | 已认证概览返回容器和镜像。实机后端读日志成功，三种排序均返回镜像清单。只读检查保护判定，官方系统容器的名称、斜杠名称、短 ID、长 ID 及混合目标均被识别。 | 固件 Docker CLI 不支持插件调用的 `docker compose`，未完成实际部署。保护判定检查未向官方容器下发操作或更改重启策略。Windows App 打开工作台后只有顶栏。 |
| HW-04 | 已签名包内的单文件 Windows 伴侣完成本机预检和配对，原生选择器返回指定测试目录。实机备份引擎在外挂池暂存半个文件，重新创建后端实例后从断点继续。上传到 100% 时为 `confirming`，提交校验后为 `completed`。未变文件跳过，源端移除后目标保留同内容的 `.del` 文件。 | 暂存目录和业务目录位于外挂池，设备号相同，实际跨目录 `rename` 返回 `EXDEV`。提交回退到复制，目标内容正确、inode 改变。O(1) 晋升未通过。伴侣和备份引擎分别实测，完整桌面调度链路仍待验。 |
| HW-05 | WebDAV 工作台在桌面 Chromium 渲染，已认证状态 API 可读。校验过摘要的 ARM64 `rclone v1.75.0` 在 NAS 上可执行。 | 缺少远程测试端点，凭据绑定、远端目录、定时双向传输和传输中的资源限制未验。 |
| HW-06 | 两个下载工作台及已认证任务 API 可用。 | 默认的两个上游引擎端口均无监听。本轮无可用外接引擎，任务添加、限速、暂停恢复、落盘校验和安全删除均未验。 |
| HW-07 | 两个云盘工作台及已认证状态 API 可用。`115sync` 另完成卸载、恢复排除和重装。 | 本轮跳过真实账号授权、双账号隔离、传输、令牌刷新和退出清理。 |
| HW-08 | Windows App 在设备管家切换深浅色后可返回市场，主题同步。桌面 Chromium 经临时回环业务入口访问八个独立页面，八页均有正文，已认证 API 均返回 200，实测桌面视口横向溢出均为 0。 | 同一批包的 Docker 工作台在 Windows App 只显示外层返回栏，正文空白，在 Chromium 可渲染并读取概览。移动 App 和移动 Chromium 本轮跳过。 |
| HW-09 | 执行一次整机重启，启动标识变化，固件 Nginx、Docker、外挂池及五个官方条目恢复。手动启动项目恢复服务和市场后，市场与八个插件健康检查再次通过。卸载未绑定账号的 `115sync` 后，专属凭据和受管记录消失，运行恢复服务未将其装回，之后重装成功。 | **默认开机恢复失败。** 项目 unit、启用链接、受管记录与程序均保留，但市场、恢复服务和八个插件均为 inactive，八个健康端口均不可用，本次启动未查到恢复 unit 的日志。应在冷启动时复核固件加载 overlay、systemd 读取启用链接与恢复任务的顺序。此顺序尚未确认为根因。安装后空闲时可用内存超过 2 GiB，业务分片位于外挂池，尚无满载资源结论。 |

---

## 四、补充实证、桌面限制核查与分阶段修复执行方案

### 1. 新增对照实证（2026-11-22）

1. **手机端小米智能存储 App 实测对照**：
   - 在手机端访问同一套 M5c 打包产物，7 款插件工作台页面均可正常显示，且设备管家 UPS 自动关机策略可成功切换保存，**不出现桌面端的 `Cross-origin request denied` 报错与白屏**。
   - **定位结论**：手机端 WebView 直接打开 `https://<nas>/plugin/...`（与子插件同源，无 `file://` 与桌面壳 `micro-app` 包装）；而 Windows 桌面端（`1.0.9 / extVersion 503`）通过 `Electron 35.7.2` + `ee-core` 以 `file://` 启动主壳并在 `@micro-zoe/micro-app` 内渲染插件，导致两端的请求来源头和嵌套行为截然不同。
2. **Windows 桌面端打包运行限制与上游交叉印证**：
   - 完整 9 项桌面端专属约束与三端 `switch` 分流原则已整理入 [开发与运行环境限制](RUNTIME_CONSTRAINTS.md)。
   - 上游仓库（`lvmaple/minas_plugin`、`nijez/xiaomi-nas-plugin-market`、`mizuka-wu/minas-appstore`）提供三项关键线索：RP05 无 `data.mount` 单元（必须改用 `RequiresMountsFor=/data`）、RP05 `dockerd` 以 `"iptables": false` 运行（bridge 容器出网需 `ip_forward=1` + `MASQUERADE`）、以及官方推荐镜像源（`ghcr.io/agalwood/motrix-server:2.0.0-beta.40` 与 `lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474` / `latest`）。

### 2. 分阶段修复执行方案（按来源 `switch` 分流 · 待审阅后逐批推进）

> [!NOTE]
> 所有针对 Windows 桌面端或小米 App 内嵌的兼容适配均通过请求通道或宿主环境 `switch` 开关隔离，绝不因兼容桌面微前端壳而降低局域网浏览器或手机端的完整体验与安全边界。

| 批次 | 对应问题 | 核心方案与实施范围 | 当前状态 |
| --- | --- | --- | --- |
| **步骤 1** | `HW-02`（App 写 403） | 后端按验证通道 `switch`：仅 `app_proxy` 放行空/`null`/`file://` 等非 `http(s)` 应用宿主来源及配套 `cross-site`，严格保持第三方 `http(s)://` 拦截及每插件独立会话 + `X-CSRF-Token`；`lan_direct`/`lan_panel` 保持 100% 严格同源；并在 [原生入口网关](../hub/native_entry.py) 403 拒绝路径补充零敏感脱敏 `stderr` 诊断日志。 | **代码与单测已提交推送**（待下轮实机三端核对日志与复验） |
| **步骤 2** | `HW-03` / `HW-08`（桌面工作台空白） | 前端按宿主环境 3 路 `switch`：① `desktop_micro_app` 专属走 7 款 M5c Shadow DOM 内联适配器挂载（显式透传 `assetBase`、跨全局域解析 `XiaomiNasPluginUI`、防劫持市场根 DOM、`appendChild`/`ignore="true"`、恢复 `user-select`/`focus-visible`、`onReturn()` 回调返回）；② `lan_browser` 保留独立页面直开（保留原生多标签/历史/安全上下文特性）；③ `mobile_app_webview` 保留已实测通过的同源 `<iframe>` 并补齐 `frame.src` 基址解析。 | **方案待实施** |
| **步骤 3** | `HW-01`（缺默认 LAN 入口） | [市场服务](../hub/server.py) 与 [市场 unit](../adapters/hub-store/xiaomi-plugin-hub.service) 默认新增独立 HTTPS LAN 业务监听（`0.0.0.0:18443`，首次启动自动生成持久化自签 ECDSA P-256 证书并支持自定义证书），强制口令 + TOTP 登录并经 `lan_panel` 令牌透传子插件，原 `127.0.0.1:18119` 保持纯 `health_only=True`。 | **方案待实施** |
| **步骤 4** | `HW-04`（PC 备份 `EXDEV`） | 将 [PC 备份后端](../hub/services/pcbackup_service.py) 活跃分片暂存迁至 `<host_target_root>/.xiaomi-pcbackup-staging/<session_id>/`（仅上传写入时按需创建、提交/清理自动移除空父目录、`DataPoolSandbox.list_directories` 过滤隐藏点目录并禁止路径声明碰撞），保证与目标文件处于同配额/同子卷以恢复 O(1) `os.replace`，保留流式原子复制兜底。 | **方案待实施** |
| **步骤 5** | `HW-09`（重启未自启） | 先补齐代码侧确定缺口：为 [恢复服务模板](../adapters/hub-restore/xiaomi-plugin-hub-restore.service) 与 [市场 unit](../adapters/hub-store/xiaomi-plugin-hub.service) 增加 `RequiresMountsFor=/data`、`After=local-fs.target network-online.target` 与 `Restart=always`（不写 `data.mount`）；在 [原生入口安装器](../hub/native_entry.py) 同步部署恢复 unit；在 [`restore_managed()`](../hub/installer.py) 纳入拉起市场服务并改用 `ConditionPathExists=/data/plugin/plugin-hub/current`。冷启动根因仍以下节只读采证为准。 | **方案待实施** |
| **步骤 6** | `HW-03`（缺 Compose） | 仓库不打包二进制。[Docker 服务](../hub/services/dockerctl_service.py) 与 [Docker 工作台](../frontend/src/workbenches/DockerWorkbench.tsx) 新增 Compose 引擎探测（原生插件 / 受管二进制 / 外部二进制），内置官方 ARM64 `docker-compose` v2 发布源并支持自定义 HTTPS 源，提供 NAS 联网异步一键拉取安装至 `/data/plugin/dockerctl/bin/docker-compose`（HTTPS-only、SSRF 拦截、大小上限、ELF/可选 SHA-256 与 `version` 校验，不改 `/data/docker`）；仅对受管引擎提供卸载且保留 YAML。 | **方案待实施** |
| **步骤 7** | `HW-06`（下载引擎） | 仓库不打包镜像。[下载服务](../hub/services/download_service.py) 与 [下载工作台](../frontend/src/workbenches/DownloadWorkbench.tsx) 新增受管引擎控制器，内置推荐官方源（qBittorrent `lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474` / `latest`、Motrix `ghcr.io/agalwood/motrix-server:2.0.0-beta.40`）并支持自定义镜像/加速源；异步 `docker pull` + 非特权回环容器运行（仅挂载 `data_root` + 独立配置目录，禁止碰 `bak/`），附带 `dockerd` 出网 NAT 预检与提示；仅对带本项目所有权标签与元数据的容器开放卸载，保留所有已下载文件与配置。 | **方案待实施** |
| **步骤 8** | 离线与复验收口 | 完成上述开发与全量离线门禁（`npm run lint`、`npm run test:unit`、`npm run build`、`python -X utf8 -m unittest discover -s tests -v`），更新实机验收清单并待明确授权后开展下轮 RP05 复验。 | **待步骤 2–7 完成后执行** |

### 3. 下轮 RP05 实机复验前置只读采证清单（授权后执行）

1. **冷启动 `/etc` overlay 与自启时序核查（对应 `HW-09`）**：
   ```sh
   findmnt -o TARGET,SOURCE,FSTYPE,OPTIONS / /etc /data
   systemctl get-default && systemctl list-units --type=mount --all
   journalctl -b --no-pager -u '*overlay*' -u '*etc*' -u '*data*' -u 'xiaomi-*'
   ```
2. **三端实际请求头对照核实（对应 `HW-01` / `HW-02`）**：
   - 在 Windows 桌面客户端、手机 App、HTTPS LAN 浏览器三端分别触发一次正常与跨源请求，对照网关脱敏诊断日志 `[native_entry] CROSS_ORIGIN_DENIED channel=... origin_state=... origin_host_match=... sec_fetch_site=...`（严禁导出真实令牌、IP 或账号），核实 PC 端除 `file://`/`null` 外是否还会通过 P2P/云端中继带出异常 `http(s)://` 源头。
3. **Docker bridge 容器出网 NAT 规则核查（对应 `HW-06`）**：
   - 若固件 `dockerd` 关闭了 `iptables`，核查本机是否已启用 `net.ipv4.ip_forward=1` 与 `POSTROUTING MASQUERADE`，确保托管拉起或外部下载引擎容器能正常联网解析 BT/Tracker。
