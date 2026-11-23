# 小米 NAS（RP05）M5 全量实机测试与验收清单

本文档记录紧接 PR #31（`feat/m5d-visual-a11y-perf` 已合流至 `main` `113f37c`，本分支已 rebase 至最新 `main`）推进的 **RP05 实机验收清单与结果**（下文「本轮实测记录」保持首轮实测时的基线 `da16bae` 原貌）。

> [!IMPORTANT]
> 本轮采用全新安装，直接替换开发期测试版本，沿用基线提交中的版本号。移动端和真实云账号本轮跳过。重新启动、卸载与外部账号操作仍须按批次取得授权。

---

## 一、目标设备、前提条件与安全边界

- **目标硬件与固件基线**：小米 NAS `RP05`（4 核 ARM Cortex-A55、约 `3.73 GiB` 物理内存、零 Swap、内置 `/data` eMMC、外挂 `/nas/pool0` 数据池），固件基线 `1.0.9.464`。
- **上游基线**：PR #31 已通过 `113f37c` 合流至 `main`，当前分支 `feat/rp05-hardware-acceptance` 已完成 rebase 同步至最新 `main`。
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
| `HW-01` | 官方应用共存与 Hub 双入口 | 官方应用市场、`xunlei`/`baidunetdisk` 等官方条目正常，社区插件中心经固件网关与局域网直连（口令/TOTP 登录、登出）双通道可用，认证与 CSRF 边界有效 | **第二轮实机通过**（默认 LAN HTTPS `:18443`、8 路由、`aal1`/`aal2` TOTP、CSRF 403、CGI/`native-read.lua` 闭环） |
| `HW-02` | 设备管家（`devicemanager`） | 全新安装基线签名包 `1.0.0-hub.6`，CPU/内存/存储/网络/IO/温度与 24h 曲线实机采样正常，`SMART` 轮询尊重 `standby` 不唤醒休眠机械盘，UPS 策略开关响应与状态同步正常 | **第二轮实机通过**（实机采样 + `standbyProtected: true` + `app_proxy` UPS 写往返 `200` 与 `lan_panel` 跨源 `403`） |
| `HW-03` | `dockerctl` 容器管理 | 受管 Unix Socket 与健康端口探活，总览、日志、镜像排序、安全允许列表内 Compose 部署与操作正常，对 `miot_central`（别名/短长 ID/批量操作/重启策略降级）严格阻断 | **第二轮实机通过**（官方容器 `403` 阻断；镜像源+官方摘要安装 Compose `v2.40.3` 并在 `Docker 20.10.17` 实测 `up`/卸载） |
| `HW-04` | `pcbackup` PC 增量备份 | 单文件本机伴侣配对、桌面文件夹选择、目标目录内隐藏点目录暂存与 O(1) 提交晋升、断点续传、Type B 完成确认与 `.del` 删源保护 | **第二轮实机通过**（`/api/select-folder` `403`、`.xiaomi-pcbackup-staging` 列表隐藏、同盘 O(1) `os.replace` 同 inode、二次增量跳过 + `.del`） |
| `HW-05` | `webdav` 文件同步 | 合法远程 WebDAV 连接保存与凭据源绑定、目录浏览、双向定时同步与 `rclone` 并发/容量阈值护栏（注：当前仅提供远程同步，不含本地 5006 共享监听） | **基础检查通过**（`poolReady` + `rclone v1.75.0`；外部远端服务端联调待测） |
| `HW-06` | `qbittorrent` & `motrix` 下载 | 受管容器引擎/外接引擎下，真实任务添加、限速步进、暂停/恢复、落盘完整性校验（Type B 未校验前保持进行中确认态）、安全删除与宿主机目录属主不变性 | **第二轮实机通过**（UAC NAT + 双容器最小权限部署 + `/nas-data` 隔离 + 真实 HTTPS Type B 下载 + `1770 nassys:<owner>` 属主不变性闭环） |
| `HW-07` | `115sync` & `aliyundrivesync` 云盘同步 | 真实开放平台 App ID 先验后存、SVG 二维码扫码授权、按 `account_id` 严格隔离、断点续传、令牌自动刷新以及双模式安全退出（暂停保断点 vs 勾选清理本地状态） | **基础检查通过**（状态接口与 `poolReady` `200`；真实账号授权与传输流程跳过） |
| `HW-08` | 四类真实客户端 UI 与导航 | PC 小米 NAS App、移动端 小米 NAS App WebView、桌面端 Chromium、移动端 Chromium 下：无双顶栏（`m5c-ui-engine` 内嵌去重）、深浅色联动、「返回插件市场」闭环、窄屏 `0px` 横向溢出、独立单插件无串栏 | **部分通过**（安卓客户端已测，Windows 桌面内联 `b8b6f9a` / P2P / 蜂窝 / SMB 可见性待手工复核） |
| `HW-09` | 生命周期、重启恢复与硬件开销 | 全新安装与卸载（卸载不误删用户数据池、清理自身凭据并阻止旧恢复服务复活），真实重启后 `cron @reboot` 零干预自启与可选 NAT 重放，资源占用观测 | **第二轮实机通过**（真实 `systemctl reboot` 后 9 服务 + `:18443` + NAT 自动恢复，`nginx -t` 与官方 `.list` 零漂移） |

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
   - 上游仓库（`lvmaple/minas_plugin`、`nijez/xiaomi-nas-plugin-market`、`mizuka-wu/minas-appstore`）提供三项关键线索：RP05 未提供静态 `data.mount` 文件（本机可见动态 mount 单元，时序见 U1）、RP05 `dockerd` 以 `"iptables": false` 运行（bridge 容器出网需 `ip_forward=1` + `MASQUERADE`）、以及官方推荐镜像源（`ghcr.io/agalwood/motrix-server:2.0.0-beta.40` 与 `lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474` / `latest`）。

### 2. 分阶段修复执行方案（按来源 `switch` 分流 · 待审阅后逐批推进）

> [!NOTE]
> 所有针对 Windows 桌面端或小米 App 内嵌的兼容适配均通过请求通道或宿主环境 `switch` 开关隔离，绝不因兼容桌面微前端壳而降低局域网浏览器或手机端的完整体验与安全边界。

| 批次 | 对应问题 | 核心方案与实施范围 | 当前状态 |
| --- | --- | --- | --- |
| **步骤 1** | `HW-02`（App 写 403） | 后端按验证通道 `switch`：仅 `app_proxy` 放行空/`null`/`file://` 等非 `http(s)` 应用宿主来源及配套 `cross-site`，严格保持第三方 `http(s)://` 拦截及每插件独立会话 + `X-CSRF-Token`；`lan_direct`/`lan_panel` 保持 100% 严格同源；并在 [原生入口网关](../hub/native_entry.py) 403 拒绝路径补充零敏感脱敏 `stderr` 诊断日志。 | **代码已提交 `386f290`**（Windows App 与安卓 Wi-Fi 写入已复验，见 U6） |
| **步骤 2** | `HW-03` / `HW-08`（桌面工作台空白） | 前端按宿主环境 3 路 `switch`：① `desktop_micro_app` 专属走 7 款 M5c Shadow DOM 内联适配器挂载（显式透传 `assetBase`、跨全局域解析 `XiaomiNasPluginUI`、防劫持市场根 DOM、`appendChild`/`ignore="true"`、恢复 `user-select`/`focus-visible`、`onReturn()` 回调返回）；② `lan_browser` 保留独立页面直开（保留原生多标签/历史/安全上下文特性）；③ `mobile_app_webview` 保留已实测通过的同源 `<iframe>` 并补齐 `frame.src` 基址解析。 | **代码已提交 `b8b6f9a` / `ef64407`**（新版桌面路径待实机复验） |
| **步骤 3** | `HW-01`（缺默认 LAN 入口） | [市场服务](../hub/server.py) 与 [市场 unit](../adapters/hub-store/xiaomi-plugin-hub.service) 默认新增独立 HTTPS LAN 业务监听（`0.0.0.0:18443`，首次启动自动生成持久化自签 ECDSA P-256 证书并支持自定义证书），强制口令 + 可选 TOTP 登录（遵循 [零信任安全架构规范](SECURITY_ARCHITECTURE.md) 公理三类 UAC 原则：未启用 TOTP 时凭口令获 `aal1` 知情放行，已启用 TOTP 时严验 `aal2` 防静默降级）并经 `lan_panel` 令牌透传子插件，原 `127.0.0.1:18119` 保持纯 `health_only=True`。 | **代码已提交 `f3ed514`**，隔离实例直连登录/登出成功（`aal1` 符合 UAC 基线）；临时账号启用 TOTP 后通过真实浏览器复验（`aal2`） |
| **步骤 4** | `HW-04`（PC 备份 `EXDEV`） | 将 [PC 备份后端](../hub/services/pcbackup_service.py) 活跃分片暂存迁至 `<host_target_root>/.xiaomi-pcbackup-staging/<session_id>/`（仅上传写入时按需创建、提交/清理自动移除空父目录、`DataPoolSandbox.list_directories` 过滤隐藏点目录并禁止路径声明碰撞），依据 `U3b` 实测结果恢复同目标目录内的 O(1) `os.replace`，保留流式原子复制兜底。 | 代码已提交 `881ed40`，完整备份链待正式包复验 |
| **步骤 5** | `HW-09`（重启未自启） | 拆分为两步推进：**步骤 5a**（代码侧已知恢复缺口修补：补充 `RequiresMountsFor=/data`、`ConditionPathExists=/data/plugin/plugin-hub/current`、`restore_managed()` 拉起市场服务、原位部署恢复 unit 与按 `U7` 使用显式工具路径，保持 `Type=oneshot` 不使用 `Restart=always`）；**步骤 5b**（安装 `/etc/cron.d/xiaomi-plugin-hub-restore` + `boot-restore.sh` `@reboot` 恢复与卸载清理闭环，并结合 `restore_managed()` 幂等重放持久化开启的可选 `docker0` NAT 规则）。 | **代码已提交（5a `752210c`、5b `cf92a05`）并完成第二轮实机重启验收**（详见第五节 `HW-09`） |
| **步骤 6** | `HW-03`（缺 Compose） | 仓库不打包二进制。[Docker 服务](../hub/services/dockerctl_service.py) 与 [Docker 工作台](../frontend/src/workbenches/DockerWorkbench.tsx) 新增 Compose 引擎探测（原生插件 / 受管二进制 / 外部二进制），面向 RP05 `Docker 20.10.17`（API `1.41`）默认锁定官方 ARM64 `docker/compose v2.40.3`（附默认 SHA-256 校验，不默认使用 `v5.x`）并支持自定义 HTTPS 源与可选用户摘要，提供 NAS 联网异步一键拉取安装至 `/data/plugin/dockerctl/bin/docker-compose`（HTTPS-only、SSRF/DNS Pinning、系统 CA、`128 MiB` 上限、ELF64 AArch64 与 `version` 校验，不改 `/data/docker`）；仅对受管引擎提供卸载且保留 YAML。 | **代码已提交（`5bb2d93` / `0d5650e`）并完成第二轮实机 Compose 安装与 `compose up` 验收**（详见第五节 `HW-03`） |
| **步骤 7** | `HW-06`（下载引擎） | 仓库不打包镜像。[下载服务](../hub/services/download_service.py) 与 [下载工作台](../frontend/src/workbenches/DownloadWorkbench.tsx) 新增受管引擎控制器，内置推荐官方源（qBittorrent `lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474` / `latest`、Motrix `ghcr.io/agalwood/motrix-server:2.0.0-beta.40`）并支持自定义镜像/加速源；拉取前校验 `/data >= 768 MiB` 余量，坚持 `bridge` 隔离 + `127.0.0.1` 回环绑定 + 按引擎最小权限与挂载隔离配置（Motrix `--read-only --tmpfs --cap-drop ALL --user <uid>:<gid>` 并挂载 `/data`；qBittorrent 保留 `s6` 所需最小 4 项 init 能力、将数据目录挂载于隔离路径 `/nas-data` 且禁止挂载 `/downloads`、并注入 `PUID`/`PGID`/`UMASK=007`；双方在 POSIX root 下未探测到有效属主时 `DATA_POOL_OWNER_UNKNOWN` 拒绝启动），均绝不碰 `bak/`；配套只读 NAT 预检与类 UAC 二次确认可选 `docker0` MASQUERADE 写/删接口，以及所有权标签门禁卸载。 | **第二轮实机已完成全部真实容器集成修复（`2f0430b`）并通过 `HW-06` 与属主不变性验收**（详见第五节） |
| **步骤 8** | 离线与复验收口 | 完成上述开发、全量离线门禁与第二轮洁净签名包 RP05 实机自动化验收（`HW-01`~`HW-07`、`HW-09` 及下载容器属主不变性全绿）。 | **自动化实机验收已完成**；待人工核对桌面客户端 `b8b6f9a` / P2P / SMB 可见性后按授权推进 PR #32 合流 |

### 3. RP05 实机能力边界查证手册（U1-U8，授权后执行）

> [!IMPORTANT]
> **采证授权边界与脱敏红线**
> - 本文档仅作为实机能力边界查证清单，**不构成**连接 NAS、重启、修改配置或拉取镜像的授权。执行智能体须严格按机主当次明确授权，区分 **A 组（纯只读 SSH）** 与 **B 组（按项授权最小受控验证）**。
> - **存储与系统红线**：严禁枚举、挂载、写入或干预 `/nas/pool0/<owner>/bak`；严禁修改 `/data/docker` 固件自带二进制、只读系统分区或官方注册表条目；禁止在无业务写入需求时于数据池创建任何目录。
> - **零敏感脱敏要求**：回填结果与日志严禁包含真实账号 ID（统一脱敏为 `<owner>`）、设备 IP、主机名、令牌、Cookie、证书私钥或机主私人目录/文件名。
> - **决策闭环原则**：采证结束后必须将脱敏结论写入本节末尾「标准化脱敏回填结果表」，并严格依据各条「对后续步骤的分支决策」修正步骤 2–7 方案，严禁脱离实测证据假设宿主机行为。

#### A 组：零副作用纯只读 SSH 采证（获只读 SSH 授权后可一次性批量执行）

1. **`U1` · 冷启动 `/etc` Overlay 挂载时序、`systemd` 默认目标与固件清理机制**（对应**步骤 5 / `HW-09`**）
   - **核心未知**：确认 `/etc` overlay 是在 PID 1 `systemd` 读取 `/etc/systemd/system` 之前还是之后挂载、默认 target 是否为 `multi-user.target`、官方 `nginx`/`docker` 的挂载与启动依赖写法，以及是否存在固件定时任务或守护脚本清理第三方 unit 或 `/etc/nginx/conf.d/luci/`。
   - **只读命令**：
     ```sh
     findmnt -o TARGET,SOURCE,FSTYPE,OPTIONS / /etc /data /nas/pool0
     systemctl get-default
     systemctl list-units --type=mount --all --no-pager
     systemctl cat nginx docker 2>/dev/null | grep -E '^(#|\[|After=|Requires|Wants=|WantedBy=|RequiresMountsFor=)'
     journalctl -b --no-pager -u '*overlay*' -u '*etc*' -u '*data*' -u 'xiaomi-*' | head -n 120
     ls -la /etc/systemd/system/multi-user.target.wants/ /data/etc/upper/etc/systemd/system/ 2>/dev/null
     systemctl list-timers --all --no-pager
     ```
   - **对后续步骤的分支决策**：若 `/etc` overlay 晚于 PID 1 扫描挂载或默认 target 非 `multi-user.target`，需基于固件实际持久化拉起机制设计恢复接入（不改写只读系统分区）；若早于扫描且目标一致，则聚焦 unit 依赖排序与故障日志定位。

2. **`U2` · 防火墙入站策略、端口占用与 OpenSSL 版本**（对应**步骤 3 / `HW-01`**）
   - **核心未知**：确认固件防火墙是否放行局域网入站 `:18443`、相关端口（`80/443/5006/8080/18088/18119/1812x/18443`）当前监听占用情况，以及 `openssl` 版本是否 >= `1.1.1`（是否原生支持 `-addext subjectAltName=...`）。
   - **只读命令**：
     ```sh
     openssl version
     (ss -ltnp 2>/dev/null || netstat -ltnp 2>/dev/null) | grep -E ':(80|443|5006|8080|18088|18119|1812[0-9]|18443)\b'
     iptables -S INPUT 2>/dev/null || true
     nft list ruleset 2>/dev/null | head -n 80 || true
     ```
   - **对后续步骤的分支决策**：若 `INPUT` 链默认拦截 `18443`，需评估仅放行私有局域网段访问 `18443` 或复用固件 Nginx 端口并提请机主决策；若 `openssl < 1.1.1`，ECDSA P-256 证书生成改为通过临时 OpenSSL config 文件写入 SAN。

3. **`U3a` · `/nas/pool0` 文件系统、Project Quota 与 Btrfs 子卷边界（只读探查）**（对应**步骤 4 / `HW-04`**）
   - **核心未知**：确认同设备号跨目录 `rename` 返回 `EXDEV` 的真实根因（ext4 Project Quota ID 隔离或 Btrfs subvolume 边界），以及 `<owner>/data` 与其下业务目录是否共享同一 Project ID 或子卷。
   - **只读命令**（执行时将 `<owner>` 替换为实际单一机主目录，回填结果必须脱敏为 `<owner>`；**绝不**查询 `/nas/pool0/<owner>/bak`）：
     ```sh
     findmnt -T /nas/pool0 -o TARGET,SOURCE,FSTYPE,OPTIONS
     stat -c '%d %i %F' /nas/pool0 /nas/pool0/<owner> /nas/pool0/<owner>/data
     lsattr -pd /nas/pool0 /nas/pool0/<owner> /nas/pool0/<owner>/data 2>/dev/null || true
     btrfs subvolume list /nas/pool0 2>/dev/null | head -n 30 || true
     ```
   - **对后续步骤的分支决策**：若每个业务目录或用户根拥有独立 Project ID 或子卷，则必须将活跃分片暂存置于 `<host_target_root>/.xiaomi-pcbackup-staging/<session_id>/`（备份目标根目录内部），才能稳定恢复 O(1) `os.replace`。

4. **`U4a` · `dockerd` 启动参数、bridge NAT 出网、磁盘富余与 Python CA 信任库**（对应**步骤 6 & 7 / `HW-03` & `HW-06`**）
   - **核心未知**：确认固件 `dockerd` 实际参数（是否配置 `"iptables": false`）、`net.ipv4.ip_forward` 与 `POSTROUTING MASQUERADE` 现状、`Docker Root Dir` 位置及可用空间，以及 NAS 内置 Python 3 是否具备完整 CA 信任包。
   - **只读命令**：
     ```sh
     cat /etc/docker/daemon.json 2>/dev/null || true
     ps -ef | grep -E '[d]ockerd'
     docker info --format 'Server={{.ServerVersion}} Arch={{.Architecture}} RootDir={{.DockerRootDir}} Cgroup={{.CgroupDriver}}/{{.CgroupVersion}} Storage={{.Driver}}'
     sysctl net.ipv4.ip_forward 2>/dev/null || cat /proc/sys/net/ipv4/ip_forward
     iptables -t nat -S POSTROUTING 2>/dev/null || true
     df -hT / /data /nas/pool0
     python3 -c "import ssl, os; p=ssl.get_default_verify_paths(); print({k: (getattr(p,k), os.path.exists(getattr(p,k)) if getattr(p,k) else False) for k in ('cafile','capath','openssl_cafile','openssl_capath')})"
     ```
   - **对后续步骤的分支决策**：若 `Docker Root Dir` 位于 `/data` 且剩余容量偏紧（如 `< 1.5 GiB`），拉取镜像前须增加显式容量门槛与前端拦截提示；若 bridge 容器无 NAT 出网，步骤 7 须在拉起下载引擎前给出预检提示与受控指引；若 Python 默认 CA 路径缺失，步骤 6 须显式指定固件实际存在的 CA bundle（严禁关闭 TLS 校验）。

5. **`U5` · 固件 Nginx / `fcgi-cgi` 上传与超时上限及 `tmpfs` 容量**（对应**步骤 4 / 6 / 7**）
   - **核心未知**：确认固件 Nginx 的 `client_max_body_size`、`proxy_read_timeout` / `fastcgi_read_timeout` 上限，以及 `/tmp`、`/var`、`/run` 是否为小容量 `tmpfs`。
   - **只读命令**：
     ```sh
     grep -rnE 'client_max_body_size|proxy_read_timeout|fastcgi_read_timeout|keepalive_timeout' /etc/nginx/ 2>/dev/null
     df -hT /tmp /var /run /var/log 2>/dev/null
     ```
   - **对后续步骤的分支决策**：若 Nginx 上限低于当前分片大小或同步调用超时预期，须相应下调前端分片上限或坚持全异步轮询；同时实锤任何解压、镜像与下载暂存均严禁落入 `/tmp`。

6. **`U7` · `systemd` 非交互式 `PATH` 与 MAC（AppArmor / SELinux）约束**（对应**步骤 3 / 5 / 6 / 7**）
   - **核心未知**：确认 `openssl`、`ip`、`iptables`、`nft`、`ss`、`smartctl`、`docker`、`rclone`、`systemctl` 绝对路径及内核 LSM（AppArmor/SELinux）状态，防止 systemd 默认非交互式 `PATH` 缺少 `/usr/sbin:/sbin` 导致运行期找不到命令。
   - **只读命令**：
     ```sh
     for cmd in openssl ip iptables nft ss smartctl docker rclone systemctl; do printf '%-10s -> %s\n' "$cmd" "$(command -v "$cmd" 2>/dev/null || echo MISSING)"; done
     cat /sys/kernel/security/lsm 2>/dev/null || true
     systemd-analyze --version 2>/dev/null | head -n 2 || true
     ```
   - **对后续步骤的分支决策**：若关键工具位于 `/usr/sbin`、`/sbin` 或固件专用目录，后端代码与 systemd unit `Environment="PATH=..."` 须使用显式可信路径查找，不依赖交互式 shell `PATH`。

7. **`U1b` · `6.87 s` `/etc` Overlay 就绪后的固件启动链与持久化触发入口排查**（对应**步骤 5b / `HW-09`**）
   - **核心未知**：`U1` 已证实 PID 1 首次加载 unit 于开机 `2.57 s` 结束，而固件预初始化直至 `6.87 s` 才挂载 `/etc` overlay，致使 `/etc/systemd/system/` 启用软链未进入初始启动事务。需查明 `6.87 s` 之后由只读根分区或固件自带服务必然触发、且**不修改只读系统分区**的持久化接入机制（涵盖预初始化脚本、`cron` / `rc.local` / `udev` 规则与官方服务拉起链）。
   - **只读命令**：
     ```sh
     systemd-analyze blame 2>/dev/null | head -n 40
     systemd-analyze critical-chain graphical.target 2>/dev/null || true
     systemctl list-units --type=service --all --no-pager | grep -iE 'init|overlay|mount|data|etc|nas|xiaomi|mi|plugin|docker|nginx|cron|local|udev'
     ls -la /lib/systemd/system/ /usr/lib/systemd/system/ 2>/dev/null | grep -iE 'init|overlay|mount|data|etc|nas|xiaomi|mi|plugin|rc-local|cron|docker|nginx'
     journalctl -b --no-pager | grep -iE 'overlay|etc\.mount|data\.mount|daemon-reload|rc\.local|cron|pre-init|init' | head -n 80
     ls -la /etc/rc.local /etc/cron.d/ /var/spool/cron/ /etc/udev/rules.d/ 2>/dev/null || true
     systemctl status cron crond rc-local systemd-udevd 2>/dev/null | grep -E '(Loaded:|Active:|Drop-In:)' || true
     ```
   - **对后续步骤的分支决策**：
     - **路径 A**：若存在 `/etc` overlay 挂载后必然触发的持久化服务或可写 hook（如 `rc.local`、`cron`、`@reboot`/定时或固件后期服务的 drop-in），由该入口幂等拉起 `xiaomi-plugin-hub-restore.service`；
     - **路径 B**：若存在可持久化 `/etc/udev/rules.d/` 且事件触发晚于 `6.87 s`，结合 `SYSTEMD_WANTS` 或幂等拉起机制衔接；
     - **路径 C**：若固件刻意屏蔽 `/etc` overlay 就绪后的一切第三方重启触发，则如实记录边界并提请机主决策（绝不修改只读 `/` 系统分区）。

#### B 组：最小受控验证（须按项取得机主明确授权，验证后零残留）

1. **`U3b` · `<owner>/data/<temp_probe_dir>/` 同目标目录 `os.replace` 与点目录可见性验证**（对应**步骤 4 / `HW-04`**）
   - **验证内容**：在机主指定的单一测试目录内，以 0 字节临时文件实测同目录内 `.xiaomi-pcbackup-staging-probe` 到目标路径的 `os.replace`（确认不触发 `EXDEV` 且目标 `inode` 保持不变），并核查小米文件管理 / SMB 客户端是否隐藏点前缀临时目录。
   - **清理与红线**：验证完成后立即删除测试产生的临时文件与探针目录，保持零残留；不得在机主真实业务目录残留任何测试文件。
2. **`U4b` · 外网下载源 HTTPS `HEAD` 连通性与只读容器安全参数干跑**（对应**步骤 6 & 7 / `HW-03` & `HW-06`**）
   - **验证内容**：
     - ① 仅对 `https://github.com`、`https://ghcr.io`、`https://lscr.io` 发起轻量 `HEAD`（`--max-time 10`）探活，确认 NAS 宿主网络出口连通性与默认 CA 校验是否通过。
     - ② 在获授权且本机已有可用轻量镜像时，以 `docker run --rm` 干跑验证 RP05 内核与 cgroup 对 `--read-only`、`--tmpfs`、`--security-opt no-new-privileges:true`、`--memory`、`--pids-limit` 的支持情况。
   - **分支决策**：按实测支持情况确定可选容器限制项（如 cgroup memory/pids）的降级提示策略，同时严格保留非特权运行与 `127.0.0.1` 回环绑定安全底线。
3. **`U6` · 三端真实请求头脱敏日志核对**（对应**步骤 1 / `HW-01` & `HW-02`**）
   - **验证内容**：在获授权部署包含提交 `386f290` 的版本后，由机主在 **Windows 桌面端（局域网直连 + P2P 远程模式）**、**手机端小米 App（Wi-Fi + 蜂窝网络）** 及 **局域网浏览器** 各触发一次写操作，对照网关单行脱敏 `stderr` 日志 `[native_entry] CROSS_ORIGIN_DENIED channel=... method=... origin_state=... origin_host_match=... has_host=... sec_fetch_site=...`。
   - **分支决策**：核实桌面端通过 P2P 转发或手机端不同网络接入时，是否带出除 `file://` / `null` 以外的非预期 `http(s)://` 源头或 Host 不一致现象。
4. **`U8` · 手机端小米 App WebView 实际渲染与交互能力走查**（对应**步骤 2 / `HW-08`**）
   - **验证内容**：无需 SSH，由机主在 Android / iOS 小米 App 内实测全部 7 款工作台与插件中心：毛玻璃（`backdrop-filter`）渲染表现、约 `390px` 窄屏横向溢出、深浅色联动、「返回插件市场」闭环、目录选择与剪贴板 / 导出交互。
   - **分支决策**：遵循「未测能力不得提前判定不支持」原则，仅对实测不可用或异常的行为在 `mobile_app_webview` 分支做定向兜底适配，不拖累其他正常通道。
5. **`U4c` · Bridge 容器实际出网能力、`FORWARD` 策略与 `ipt_MASQUERADE` 模块验证**（对应**步骤 7 / `HW-06`**）
   - **只读前置检查**（可并入纯只读 SSH 批次先行采集）：
     ```sh
     /usr/sbin/iptables --version
     /usr/sbin/iptables -S FORWARD 2>/dev/null || true
     /usr/sbin/ip -4 -o addr show dev docker0 2>/dev/null || true
     /data/docker/docker network inspect bridge --format '{{range .IPAM.Config}}{{.Subnet}} {{.Gateway}}{{end}}' 2>/dev/null || true
     ```
   - **按项授权零残留步骤**：
     - ① 使用已有轻量镜像，以非特权 `docker run --rm` 在默认 `bridge` 网络测试出网（例如探测默认网关/公网解析是否阻塞）；
     - ② 获单独授权后，临时执行 `/usr/sbin/iptables -t nat -A POSTROUTING -s <docker0_subnet> ! -o docker0 -j MASQUERADE`（若 `FORWARD` 链默认 `DROP` 且无 Docker 放行规则则同步记录），复测 `--rm` bridge 出网是否恢复；
     - ③ 立即以 `-D` 删除临时规则并核对 `/usr/sbin/iptables -t nat -S POSTROUTING` 恢复测试前状态（零残留）。
   - **对步骤 7 UAC NAT 辅助接口的分支决策**：
     - 若单条 `POSTROUTING MASQUERADE` 即可通，步骤 7 的 UAC 二次确认接口仅围绕经校验 RFC1918 `docker0` 子网精确写入/撤销该条规则；
     - 若仍被 `FORWARD` 规则阻断，界面预检与 UAC 规则方案同步考虑精准放行 `docker0` 转发或降级提示；
     - 若内核缺少 `ipt_MASQUERADE` 模块导致报错，则将受控 NAT 接口标为不可用并仅保留预检与手动排障提示。

#### 标准化脱敏回填结果表

> [!CAUTION]
> 下表仅允许填写脱敏后的事实结论与决策记录；**严禁**回填真实 UID、局域网/公网 IP、域名、端口号以外的凭据、Token、Cookie、MAC 地址或机主个人目录与文件名。

| 编号 | 分组 | 状态 | 脱敏观测结论 | 对步骤 2–7 的分支决策 | 查证日期 |
| --- | --- | --- | --- | --- | --- |
| `U1` | A 组 | 已采证 | 首次 unit 加载在开机 2.57 s 结束。固件预初始化随后挂载 `/etc` overlay；`data.mount`、`etc.mount` 分别约在 6.84、6.87 s 登记为 active，均无静态单元文件。外挂池约 30 s 就绪，默认 `graphical.target` 约 33 s 到达并依赖 `multi-user.target`。项目启用链接保留。本次定时器和日志未见清理证据。 | 步骤 5 优先验证 overlay 可见后触发恢复的持久化入口，再处理挂载排序。 | 2026-11-22 |
| `U1b` | A 组 | 两次重启对照通过 | 固件 crond 在 overlay 就绪后读取独立 cron.d 条目。对照启动时在 21.04 s 记录到初始目标缺少两个项目依赖；固件后来重载后依赖可见，两个项目服务仍未启动。第二次开机由同一入口自动启动恢复服务及市场，九个健康端点均返回 200。 | 步骤 5b 采用独立 @reboot 入口；启动时序、安装和卸载要求见下文。 | 2026-11-22 |
| `U2` | A 组 | 已采证 | 固件占用 80/443。18443 探测前空闲；IPv4 INPUT 默认 ACCEPT，未见针对该端口的拦截。OpenSSL 3.2.2 支持 `-addext`。U6 临时监听期间，局域网真实 HTTPS 连接成功。 | 步骤 3 可直接生成带 SAN 的证书，实测局域网路径无需改防火墙。 | 2026-11-22 |
| `U3a` | A 组 | 部分查明 | 池根、机主根和业务数据目录均呈现为 `fuse.cfs` 且设备号相同。该接口未返回 project ID，无法判定底层配额或子卷是否造成历史 `EXDEV`。 | 步骤 4 依据 U3b 的实际 rename 结果选择暂存位置。 | 2026-11-22 |
| `U4a` | A 组 | 已采证 | Docker 20.10.17 使用 overlay2、systemd cgroup v2，镜像根在 `/data`，可用空间高于 1.5 GiB。固件设置 `iptables=false`，IPv4 转发开启，未见出站 SNAT/MASQUERADE。Python 默认 CA 目录可用。 | 步骤 6 沿用系统证书校验。步骤 7 在部署时检查空间及 bridge 出口，容器联网仍待实测。 | 2026-11-22 |
| `U5` | A 组 | 已采证 | 市场 FastCGI 路由请求体上限 12 MiB，读取超时 90 s。固件 FastCGI 启动包装脚本未指定额外超时。`/tmp`、`/var`、`/run` 均为 tmpfs。 | 8 MiB 原始分片经 Base64 编码约 10.67 MiB，当前无需为此缩小。步骤 6、7 采用异步任务，大文件暂存用持久存储。 | 2026-11-22 |
| `U7` | A 组 | 已采证 | systemd 255.4 的默认二进制搜索包含 `/usr/sbin`。`openssl`、`systemctl` 位于 `/usr/bin`，`ip`、`iptables`、`ss`、`smartctl` 位于 `/usr/sbin`；Docker 与受管 rclone 不在默认 PATH。未发现 nft。本内核未启用 `CONFIG_SECURITY` 与 `CONFIG_SECURITYFS`。 | 步骤 3、5–7 使用已核实的系统及受管工具路径。 | 2026-11-22 |
| `U3b` | B 组 | 重命名通过；客户端隐藏待验 | 目标目录内从点前缀暂存子目录提交零字节文件，首次提交和覆盖已有目标均成功，目标继承源 inode，原暂存文件消失，测试目录已清理。SMB 配置启用 `hide dot files`。 | 步骤 4 使用目标内暂存并保留复制兜底。小米文件管理及 SMB 客户端的实际可见性仍待核对。 | 2026-11-22 |
| `U4b` | B 组 | 通过 | 宿主机以 Python 默认 CA 向 GitHub、GHCR、LSCR 发起 HTTPS HEAD，分别返回 200、405、404。已有轻量镜像在无网络的非 root 临时容器中运行；只读根、可写 tmpfs、NoNewPrivs、零有效 capabilities、32 MiB 内存及 16 进程上限均生效。临时容器已删除。 | 步骤 6、7 可用系统 CA 和已验证的容器限制。镜像拉取、真实下载及 bridge 出网需分别验证。 | 2026-11-22 |
| `U4c` | B 组 | 三阶段对照通过 | iptables 1.8.10 legacy，FORWARD 为 ACCEPT。受限容器通过默认 bridge 对同一公网 IPv4 目标发起 HTTP 请求：原配置超时，添加指定子网 MASQUERADE 后收到 301，撤销后再次超时。宿主机同时可达。 | 当前固件只需精确的出站 NAT 规则。保留用户显式启用与撤销；不改 FORWARD。测试容器已移除，POSTROUTING 规则与原配置一致。 | 2026-11-22 |
| `U6` | B 组 | 三类客户端有实测；远程路径待验 | 步骤 1 实码临时运行期间，Windows App 两次保存 UPS 策略均返回 200，Origin 缺失、Host 存在、Sec-Fetch-Site 为 cross-site。安卓 Wi-Fi 两次保存 WebDAV 偏好均返回 200，HTTPS Origin 与 Host 匹配、same-origin。两项设置均已还原。局域网 Chromium 在步骤 3 隔离实例登录、读状态、登出分别为 200，登出后读状态为 401。 | 保留按通道的校验。Windows 实际传输模式未独立判定，平板没有已验证的蜂窝链路；P2P 与蜂窝样本暂缺。LAN 登录与登出由市场直接处理，不经过原生 CGI。 | 2026-11-22 |
| `U8` | B 组 | 安卓部分通过 | 安卓小米智能存储 1.0.9.481 在约 390dp 视口显示市场和七款工作台正文，逐页返回市场成功。Docker 工作台与市场随系统转为深色，恢复后市场显示浅色。WebDAV 的 NAS 目录选择器可打开并确认返回，取消建任务。 | 步骤 2 保留移动端现有路径。市场和七款工作台实测视口均为 391 CSS px，页面横向溢出均为 0。各页均有可见元素计算出 blur 滤镜，均暴露剪贴板写入 API 和下载属性。未验证滤镜像素差异、系统剪贴板写入或导出文件落盘。 | 2026-11-22 |

首轮使用既有开机记录；U1b 补测另执行两次整机重启。App 写请求使用步骤 1 提交 `386f290` 的临时诊断代码；成功请求的来源类别由临时观测器记录。LAN 使用 `ef64407` 的市场代码、独立测试账号与状态目录，浏览器仅信任本次测试证书公钥。首次登录取得 `aal1`。补测使用 `752210c` 的隔离实例与真实局域网浏览器，TOTP 设置与确认均为 200，随后仅用口令返回 401，使用下一时段的有效动态码返回 200、取得 `aal2`，登出后受保护接口返回 401。诊断文件、容器、监听及测试目录已清理，市场和八个插件最终健康检查均为 HTTP 200。


#### HW-09 启动故障的因果链与修复方案

| 时点或干预 | 对照重启的观测 |
| --- | --- |
| PID 1 首次加载 | 开机约 2.56 秒完成。固件预初始化随后执行 `syspreinit.sh`，把持久层覆盖到 `/etc`。项目 unit 和启用链接位于该持久层。 |
| 21.04 秒 | 固件 `crond.service` 已从独立的 `/etc/cron.d/` 文件执行 `@reboot`。此时读取 PID 1 的 `multi-user.target.Wants`，恢复服务和市场均缺席。 |
| 33.33 秒 | `multi-user.target` 到达。项目恢复单元本次启动日志为零，ActiveEnter 时间为零，状态目录和两个启用链接均存在。 |
| 38.43–64.28 秒 | `minas.boot_check.service` 和 `nas.service` 先后请求重载 systemd，后续读取目标依赖已包含两个服务。活动目标没有重新执行原启动事务。人工单做 `daemon-reload` 后两者仍为 inactive。 |
| 分步启动 | 单独启动已安装的恢复服务成功，市场仍为 inactive；再显式启动市场成功。已部署版本的恢复流程只遍历受管插件，市场本身缺少启动请求。 |

**修复方案。** 安装器随恢复 unit 原子安装项目专属、root 所有的 `/etc/cron.d/` 条目，由固件 crond 的 `@reboot` 调用项目脚本。脚本有界等待启动目标、外挂池和必要的固件服务就绪，然后重载 systemd 并启动恢复 unit。步骤 5a 的 `752210c` 已在恢复末尾异步请求启动市场，避免在 oneshot 内同步等待排在它之后的市场。启动失败应留下可定位的日志。卸载市场时只移除本项目的 cron 条目和脚本。不要改写固件只读分区或公共 crontab。

**第二次重启的验证边界。** 临时脚本在 21.62 秒自动执行，等待 multi-user、外挂池、Nginx 和 Docker 就绪，顺序启动已部署的恢复服务与市场，于 42.14 秒完成。固件随后再次拉起 Nginx 和 Docker；开机约 102 秒时，市场和八个插件的 Unix socket 均返回 HTTP 200，Nginx 配置有效且包含原生市场路由。安卓客户端重新进入后可打开市场和各工作台。跨重启保留的旧页面曾返回 403，重新启动客户端后恢复。本次验证的是触发和恢复链路；包含正式安装、卸载逻辑的 5b 版本仍须整机复验。临时 cron 条目和脚本已移除。

### 4. 步骤 5b 至 7 细化实施方案

#### 4.1 步骤 5b：`cron.d` `@reboot` 开机自动恢复与可选 NAT 跨重启重放（`HW-09`）

1. **落盘产物与权限（严格二进制原子 LF 写盘、root 所有、拒绝符号链接）**：
   - `/etc/cron.d/xiaomi-plugin-hub-restore`（权限 `0644`，文件名不含 `.` 以符合固件 `crond` 读取规则）：
     `SHELL=/bin/sh`、`PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`、`@reboot root /data/plugin/plugin-hub/boot-restore.sh`。
   - `/data/plugin/plugin-hub/boot-restore.sh`（权限 `0755`）：持非阻塞排他锁（如 `/run/lock/xiaomi-plugin-hub-boot-restore.lock` 或原子 PID 锁）防止重入；有界轮询等待 `multi-user.target` 激活、`/data/plugin/plugin-hub/current` 就绪、`/nas/pool0` 挂载点与必备服务（`nginx.service`；若 `docker.service` 存在亦等待其就绪）后，执行 `/usr/bin/systemctl daemon-reload` 并拉起 `xiaomi-plugin-hub-restore.service`；日志通过 `logger -t xiaomi-plugin-hub-restore` 写入 journal（含关键状态与失败原因、严禁含凭据/UID/IP），避免在 `tmpfs` `/var/log` 积累无界日志文件。
2. **安装、升级与卸载生命周期整合**：
   - 在 [`hub/native_entry.py`](../hub/native_entry.py) `install()` 与 [`hub/installer.py`](../hub/installer.py) `_deploy_hub_restore_runtime()` 中，随恢复 unit 原子部署上述 `/etc/cron.d/xiaomi-plugin-hub-restore` 与 `/data/plugin/plugin-hub/boot-restore.sh`（仅管理本项目专属条目）。
   - 在 [`hub/native_entry.py`](../hub/native_entry.py) `withdraw()` 卸载市场入口时，仅移除 `/etc/cron.d/xiaomi-plugin-hub-restore` 与 `/data/plugin/plugin-hub/boot-restore.sh`；**绝不**修改只读 `/` 系统分区、其他第三方 `/etc/cron.d/` 文件或公共 `/etc/crontab`。
3. **与步骤 7 可选 NAT 的跨重启衔接**：
   - `HubInstaller.restore_managed()` 末尾检查宿主机 root 所有 `0600` 持久化开关文件 `/data/plugin/xiaomi-docker-bridge-nat.json`（与单插件打包目录解耦，避免在独立插件内静态耦合 `plugin-hub/` 路径）。
   - **仅当**校验为合法 JSON、非符号链接且 `enabled === true` 并读取到合法 RFC1918 `docker0` 子网 CIDR 时，通过 `/usr/sbin/iptables`（`shell=False`）幂等执行检查-追加：若 `-t nat -C POSTROUTING -s <docker0_cidr> ! -o docker0 -j MASQUERADE` 不存在则 `-A` 追加。
   - 若开关文件缺失或 `enabled` 为 `false`，绝不执行任何 `iptables` 写入；若 NAT 重放失败仅通过 stderr/journal 输出脱敏告警，不阻断核心插件恢复链路。
4. **验收边界**：离线单元测试覆盖二进制原子 LF 写盘、权限、`withdraw` 清理与 `enabled=true/false/missing` NAT 重放边界；真机验收仍须用正式签名包执行整机重启复验。

#### 4.2 步骤 6：`dockerctl` Compose 引擎探测与在线按需管理（`HW-03`）

1. **仓库零捆绑与本地探测顺序**：
   - 仓库内不预置或分发 `docker-compose` 二进制。[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py) 按序探测：① 原生插件 `/data/docker/docker compose version`；② 受管路径 `/data/plugin/dockerctl/bin/docker-compose version`；③ 系统/外部 `docker-compose version`；并在概览与专用状态字段返回 `composeEngine`（含 `available`、`source`、`version`、`managedInstalled`、`binaryPath`）。
2. **默认锁定版本与自定义源支持**：
   - 面向 RP05 已实证的 `Docker 20.10.17`（Engine API `1.41`），**默认锁定官方 Compose v2 终版 `v2.40.3`**（避免 `v5.x` 潜在高版本 API 门槛导致的兼容性风险）：
     - 默认下载地址：`https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64`
     - 默认校验摘要：`sha256:d26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137`
   - 允许机主在界面输入自定义 HTTPS 下载地址与可选预期 SHA-256 摘要，服务于离线内网镜像源或升级测试。
3. **安全异步拉取与落盘验证（防 FastCGI `90 s` 超时）**：
   - 复用 `dockerctl` 异步操作队列（`/api/compose/engine/install` 等），严禁同步阻塞请求等待。
   - 强制 `https://`、沿用全仓 SSRF 与连接期 DNS Pinning 校验（阻止重定向/解析至回环、链路本地与非公网地址）、沿用 `U4b` 已验证的宿主 Python 默认 CA 信任库（严禁关闭证书校验）。
   - 流式下载上限 `128 MiB`，暂存写入 `/data/plugin/dockerctl/bin/` 同目录临时文件（**严禁**写入 `/tmp` `tmpfs`）。
   - 下载完成后：默认官方源强制核验默认 SHA-256，自定义源若提供摘要亦严格比对；接着校验 ELF64 AArch64 二进制头（魔数 `\x7fELF`、`EI_CLASS=2`、`e_machine=183`）并赋予 `0755`；最后执行 `<tmp_bin> version` 冒烟确认退出码 `0` 后，通过 `os.replace` 原子切换至 `/data/plugin/dockerctl/bin/docker-compose`（**绝不修改 `/data/docker`**）。
4. **受管卸载与前端交互**：
   - 仅当 `/data/plugin/dockerctl/bin/docker-compose` 为受管常规文件（非符号链接）时开放卸载，移除该受管二进制即止，**完整保留所有既有 Compose 栈容器与 YAML 定义**。
   - [`frontend/src/workbenches/DockerWorkbench.tsx`](../frontend/src/workbenches/DockerWorkbench.tsx) 补充 Compose 引擎状态横幅、官方/自定义源安装入口、异步进度轮询与受管卸载操作，完成后重编 `adapters/dockerctl/ui/`。与 RP05 `Docker 20.10.17` 执行 `compose up` 的实际兼容度仍须实机复验确认。

#### 4.3 步骤 7：`qbittorrent` & `motrix` 受管下载引擎与 UAC 可选 NAT（`HW-06`）

1. **双下载插件独立受管控制器（仓库零捆绑镜像）**：
   - 保持 `qbittorrent` 与 `motrix` 各自独立封装、互不依赖；[`hub/services/download_service.py`](../hub/services/download_service.py) 为当前服务的 `providerId` 提供独立异步生命周期操作（部署安装、启动、停止、卸载）与状态查询。
   - **默认推荐官方 ARM64 镜像与回环端口**：
     - `qbittorrent`：`lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474`（回环端口绑定 `127.0.0.1:18088:18088`、`WEBUI_PORT=18088`）；
     - `motrix`：`ghcr.io/agalwood/motrix-server:2.0.0-beta.40`（回环端口绑定 `127.0.0.1:8080:8080`）。
   - 支持界面填写自定义镜像引用或加速前缀（严格经安全镜像名正则校验，经固定参数列表 `shell=False` 传入 `/data/docker/docker`）。
2. **空间门槛、数据边界与按引擎最小权限配置**：
   - 执行镜像拉取前，检查 `/data` 分区可用空间 **`>= 768 MiB`**；空间不足时明确阻断并提示原因，防止挤爆内置 eMMC。
   - 挂载严格限定为 `/nas/pool0/<owner>/data`（下载数据目录）与插件专属配置目录 `/data/plugin/<provider>/engine-config`，**绝不挂载、枚举或写入 `/nas/pool0/<owner>/bak`**。
   - 使用 `bridge` 网络与 `127.0.0.1` 回环映射，严禁 `--privileged`，强制注入所有权标签 `com.xiaomi-nas-plugin-hub.managed=true` 与 `com.xiaomi-nas-plugin-hub.provider=<providerId>`，开启 `--security-opt no-new-privileges:true` 与面向 RP05 `3.73 GiB` 零 Swap 的有界内存及 `--pids-limit`（推荐默认：`qbittorrent` `512m` / `256`、`motrix` `384m` / `192`）：
     - **`motrix` 最小权限**：采用 `--read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --cap-drop ALL`（与 `U4b` 实证对齐）；
     - **`qbittorrent` 最小权限**：针对 `linuxserver` 镜像 `s6-overlay` 初始化需求，采用 `--cap-drop ALL --cap-add CHOWN --cap-add SETUID --cap-add SETGID --cap-add DAC_OVERRIDE`（保持非特权、`no-new-privileges`、回环绑定与内存/进程上限）。
3. **只读 NAT 预检 + 类 UAC 二次确认可选 `docker0` MASQUERADE 接口**：
   - **只读预检**：检查 `/etc/docker/daemon.json`、`/proc/sys/net/ipv4/ip_forward`、`/usr/sbin/ip -4 -o addr show dev docker0`（及 `docker network inspect bridge` 兜底）、`/usr/sbin/iptables -t nat -S POSTROUTING`、`/usr/sbin/iptables -S FORWARD` 及持久化状态 `/data/plugin/xiaomi-docker-bridge-nat.json`，如实返回是否已具备出网 NAT 规则。
   - **显式二次确认写/删接口（默认 `false`、绝不自动触发）**：后端写/删接口强制要求已认证会话、`X-CSRF-Token` 及显式确认参数 `confirmNatMutation: true`；校验证实 `docker0` 子网为合法 RFC1918 私有网段后，使用 `/usr/sbin/iptables`（`shell=False`）精确检查、添加或删除单条 `-t nat POSTROUTING -s <docker0_cidr> ! -o docker0 -j MASQUERADE`（**遵循 `U4c` 实测结论，绝不修改 `FORWARD` 链**，也不假设存在 `xt_comment` 内核模块），随后以 `os.open(O_BINARY)` + `fsync` + `os.replace` 原子更新 `/data/plugin/xiaomi-docker-bridge-nat.json`（开启时置 `enabled: true` 供步骤 5b 开机恢复重放，撤销即删除规则并置 `false`）。
4. **所有权门禁卸载与前端交互**：
   - 卸载容器前必须通过 `docker inspect` 验证同时具备上述 `managed=true` 与匹配 `provider=<providerId>` 标签，**仅移除受管容器与受管元数据，完整保留全部已下载文件与引擎配置目录**；严禁删除或停止外部用户自建容器。
   - [`frontend/src/workbenches/DownloadWorkbench.tsx`](../frontend/src/workbenches/DownloadWorkbench.tsx) 新增引擎托管控制面板（状态、镜像选择、启动/停止/受管卸载）及 UAC 二次确认 `docker0` Bridge NAT 弹窗，完成后重编 `adapters/qbittorrent/ui/` 与 `adapters/motrix/ui/`。

---

## 五、第二轮洁净签名包实机验收记录（2026-11-23）

2026-11-23，在清除首轮测试残留后，于 RP05 固件 `1.0.9.464` 上对锁定上游构建的完整签名目录（市场 + 8 款插件）执行洁净部署与实机全链路验收，并在实机定位修复 `HW-06` 与数据池属主继承问题（提交 `2f0430b`）后重新打包升级验证通过，最终将设备清理至洁净基线状态。

### 1. 实机自动化验收项结论

| 编号 | 实测结论 | 脱敏实机观测与证据摘要 |
| --- | --- | --- |
| `HW-01` | **PASS** | `:18443` TLS 证书可用；未登录 `/api/catalog` 与 `/api/auth/security` 均 `401`；`aal1` 登录 Cookie 含 `HttpOnly; Secure; SameSite=Strict`；全 8 个 `/apps/<id>/` 路由及资源 `200`；缺 Hub CSRF 拒绝 `403`；TOTP 绑定/旧 `aal1` 失效/仅密码拦截/`aal2` 登录/解绑/登出失效全通过；固件 Nginx 未认证拦截（`400`），`native-page.cgi` 返回 `200`，`native-api.cgi` 原生列表不含第三方注入，`native-read.lua` 动态注入 `pluginhub` 正常 |
| `HW-02` | **PASS** | 实机采集 CPU `30.0%`、内存 `35.4%`、2 块硬盘（`standbyProtected: true`）、传感器（`available`/`fans`/`summary`/`temperatures`）及 `300` 条历史序列；`lan_panel` 伪造 `file://` Origin 拒绝 `403`；`app_proxy` 下 UPS 开关往返（`true -> false`）均为 `200` |
| `HW-03` | **PASS** | 官方容器防篡改拦截 `403`；经中国大陆可用镜像源 + 固定官方 SHA-256（`d26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137`）在线安装 `Docker Compose version v2.40.3`；在 `Docker 20.10.17` 真实执行 `compose up` 与清理并干净卸载，不修改 `/data/docker` |
| `HW-04` | **PASS** | `/api/select-folder` 返回 `403`；`.xiaomi-pcbackup-staging` 在目录列表中隐藏；`alpha/hello.txt` 提交前后同 inode（ext4 同盘 `os.replace` O(1) 原子晋升）；二次增量跳过未变文件并原地保留 `1` 个 `.del` 墓碑 |
| `HW-05` / `HW-07` | **PASS** | `webdav`（实机 `rclone v1.75.0`）、`115sync`、`aliyundrivesync` 状态接口均为 `200` 且 `poolReady: true` |
| `HW-06` | **PASS** | UAC NAT 未确认拒绝 `400`，开启/关闭 `docker0` `MASQUERADE` 与状态文件持久化正常（`FORWARD` 始终 `ACCEPT`）；按引擎最小权限运行 Motrix（只读根、`capDrop=ALL`、`--user <uid>:<gid>`）与 qBittorrent（`capAdd` 最小 4 项、`/nas-data` 挂载、`PUID`/`PGID`/`UMASK=007`），不挂载 `bak/`；通过目录 API 建目录验证 `nassys:<owner>` `0o770` 继承，Motrix 完成真实公网 HTTPS 小文件下载与 **Type B `completed`** 校验并保留对照文件；qBittorrent 状态、限速、启停均 `200`；部署前/运行中/卸载后全程复核 `/nas/pool0/<owner>/data` 属主权限严格保持 `1770 nassys:<owner>`、`0` 个 `uid/gid=911` 残留、机主账号列目录与读文件正常 |
| `HW-09` | **PASS** | 真实执行 `systemctl reboot`，重启后内核 `boot_id` 变更；`cron @reboot` 与 `boot-restore.sh` 零干预恢复全部 9 个服务（含 `:18443`）且 `/healthz` 返回 `200`、`nginx -t` 通过、官方 5 应用 `.list` SHA-256 零漂移、`docker0` NAT 幂等重放；重启空载可用内存约 `2.72 GiB`，`/data` 占用 `797M / 9.7G (9%)` |

### 2. 实机暴露并闭环修复的 `HW-06` 与权限问题（提交 `2f0430b`）

1. **qBittorrent `/downloads` 初始化覆盖宿主机目录属主与结构隔离**：实机首测发现 `linuxserver/qbittorrent` 初始化脚本会对固定 `/downloads` 执行属主变更，曾将顶层 `/nas/pool0/<owner>/data`（原本 `1770 nassys:<owner>`）改写为 `911:911`（虽未触及内部文件，但会阻断 SMB 与固件文件服务访问）。修复方案：① 将 qBittorrent 数据卷挂载路径由 `/downloads` 改为隔离路径 **`/nas-data`** 并在 `qBittorrent.conf` 强制写入 `Downloads\SavePath=/nas-data/`（兼容旧配置覆盖）；② 自动探测 `host_data_root` 非零 `(uid, gid)` 传透 `PUID`/`PGID`/`UMASK=007`；③ 对 `qbittorrent` 与 `motrix` 在 POSIX `root` 下未探测到有效属主时以 `DATA_POOL_OWNER_UNKNOWN` fail-closed 拒启。实机复验确认部署前、容器初始化后及卸载清理后 `/nas/pool0/<owner>/data` 均稳定保持 `1770 nassys:<owner>`。
2. **Motrix 非 root 目录写入、配置挂载与 Token 对齐**：Motrix 容器默认以非 root 身份运行而无法写入 `1770` 数据目录，且内部配置目录约定为 `/data` 而非 `/config`；改为探测 `data_root` 属主传入 `--user <uid>:<gid>`、挂载配置至 `/data` 并在驱动与 `motrix-web-proxy.service` 默认对齐 `/data/plugin/motrix/engine-config/operator-token`。
3. **qBittorrent v5.2.3 凭据与 `HTTP 204` 登录兼容**：自动生成 `0600` 凭据并写入 PBKDF2-SHA512 哈希，通过 `QBITTORRENT_CREDENTIALS_FILE` 注入，同时兼容 v5.2+ `/api/v2/auth/login` 返回 `HTTP 204` 空体与旧版 `HTTP 200 "Ok."`。
4. **宿主机与容器双向下载路径映射与数据池新建子目录继承**：双驱动统一 `<data_root>` 与容器内下载根路径双向转换以兼顾任务下发与 Type B 落盘核验；`DataPoolSandbox._mkdir_segments_below_pool` 在 POSIX root 下创建业务子目录时自动继承 `data_root` 的非 root `(uid, gid)` 与组写权限（`0o770`/`0o775`）。
5. **国内网络环境实测备注**：实机直连 Docker Hub / `ghcr.io` 与 `github.com` 存在超时或极慢现象，上述 `HW-03` 与 `HW-06` 实机验收通过已有自定义 HTTPS 源与 `ghcr.nju.edu.cn` / `docker.m.daocloud.io` 镜像验证功能完整可用。

### 3. 最终洁净收尾与剩余待人工/外部条件项

- **最终设备态**：9 项服务全部健康在线；`totpEnabled: false`；Compose 二进制、受管下载容器及测试镜像、临时 `engine-config`/凭据与数据池测试文件已全部清理；`POSTROUTING` 清空（`enabled: false`），仅保留官方系统容器与 1 个官方镜像。
- **仍待人工或外部环境条件验收项**：
  1. `HW-08` Windows 桌面客户端（`b8b6f9a` Shadow DOM 内联新路径）、手机端及 P2P/蜂窝远端访问人工走查；
  2. SMB 客户端直观视角确认 `.xiaomi-pcbackup-staging` 默认不可见；
  3. `HW-05` 外部真实 WebDAV 服务端双向同步与 `HW-07` 真实开放平台账号扫码授权/长稳传输。
