# 架构与边界设计

本文件梳理 Xiaomi NAS Plugin Hub 的整体模块职责、固件共存方式、状态持久化布局以及跨插件遵循的三类目录隔离原则。具体接口细节以对应代码和各插件专项文档为准，阶段安排见 [`ROADMAP.md`](ROADMAP.md)。

## 1. 与官方市场共存及入口架构

小米 NAS 自带官方客户端、官方插件市场和部分原厂系统插件（如 `central`、`ipc`、`mediacenter` 等）。Hub 管理机主通过社区市场安装的插件，与原厂组件及其升级机制共存。

- **读取层投影**通过独立的 Nginx 路由配合 FCGI 读取扩展，在接口返回时合并 `pluginhub` 及机主固定的插件。固件用户列表 `<uid>.list`、共享目录缓存 `server.list`、系统原厂 Lua 和签名公钥由固件维护。第一方沿用原有键名，外部插件使用 `xmhubapp<数值 pluginId>`。[原生入口](NATIVE_ENTRY.md)
- **访问入口**：包括小米客户端的「社区插件市场」与固定图标，以及局域网面板（`:18443`）。两端都会把已登记外部插件的业务查询参数完整转发给其专属 Unix Socket，且目录补斜杠重定向同样保留这些参数（允许重名字段与空值，查询串总长度上限 `8192` 字节，自动滤除含控制字符的键值对以及固件凭据字段 `token`、`stok`）。此外，机主还可将宿主机本地第三方 Docker 或 Web 服务（`127.0.0.1` 回环端口）注册为 `xmhubweb12001`–`xmhubweb12999` 原生卡片（上限 64 张），通过 Hub 内嵌的纯标准库 `asyncio` 反代引擎（[`hub/webapp_proxy.py`](../hub/webapp_proxy.py)）或薄外壳局域网直连引导接入客户端。

## 2. 软件来源与分发边界

内置第一方源使用本仓库 `catalog` 分支的签名清单与固定发行公钥；机主通过 `root SSH` 开启开发者模式后，可进一步核对作者公钥指纹并订阅外部 HTTPS 软件源，或重新启用曾被停用的源（关闭开发者模式后，现有订阅及其启停状态均保留不变）。在线安装与更新均以所选来源的公钥验证清单与安装包，安装记录会绑定对应来源及签名身份；手动上传默认只放行第一方签名，开启开发者模式后才允许安装第三方作者签名或未签名包（覆盖安装前仍须核对既有的签名身份）。[软件源管理](PLUGIN_SOURCES.md) · [手动安装与覆盖规则](DEPLOYMENT.md#手动安装第三方插件)

## 3. 核心契约与宿主机布局

| 维度 | 约束规则 |
| :--- | :--- |
| 插件标识 | 第一方插件在 `adapters/<plugin>/spec.json` 中声明身份与服务信息；外部项目则在 `plugin.json` 中声明 `id`、数值 `pluginId` 与端口，SDK 据此生成运行清单、受管服务与入口。`12001–12999` 保留给自定义 Web 应用卡片 `xmhubweb<id>`，外部 `unix-http` 扩展不得占用。[外部插件开发](EXTENSION_DEVELOPMENT.md) |
| 安装包结构 | Release 提供的 `.mihub` 容器封装了 `package.zip` 与 ECDSA P-256 分离签名 `package.sig`（内层 ZIP 包含 `runtime/`、`ui/`、`icon`、服务模板与 `manifest.json`）；在线安装时还会额外核对签名清单中的 SHA-256。 |
| 持久化发布目录 | 插件程序落盘于持久分区 `/data/plugin/<plugin-dir>/releases/<ver>-<op>`，经 `current` 软链指向当前激活版本，与易失目录 `/home/<user>/plugin/` 解耦 |
| 独立 Nginx 与服务 | 反代规则写入 `/etc/nginx/conf.d/luci/<nginx>.conf`（仅匹配 `^[a-z0-9-]+\.conf$`），不动原厂 `plugincenter.conf`；服务名满足 `^[a-z0-9-]+\.service$`，默认经本地 Unix Socket 通信，回环 TCP 端口仅保留最小健康检查用途 |
| 生命周期与信任锚 | 每个插件只有一个明确的生命周期管理者。首次安装按「显式指定的公钥或指纹 → 机主显式采信的自建目录公钥 → 安装器内置官方指纹（如已配置）」的优先级确认来源；目录验签通过后，公钥固定至 `/data/plugin/plugin-hub/trusted-repository-public.pem`，供后续升级与恢复复用。 |
| 安全底线 | 公共网关统一核对客户端上下文或局域网机主口令，业务插件自行校验内部凭证、CSRF 与业务参数，插件专属高权限由各自专项文档约束 |

> 注：插件服务运行权限兼顾最小权限与 RP05 原厂数据池兼容要求，涉及读写用户数据池时的实机权限边界见 [`RUNTIME_CONSTRAINTS.md`](RUNTIME_CONSTRAINTS.md)。

### Python 模块归属与打包边界

Hub 负责安装、认证、网关、诊断与生命周期管理。依赖门禁只允许插件及已登记业务族新增对三个 Hub 模块的引用，即日志工具 `hub/log_utils.py`、HTTP 资源交付工具 `hub/http_delivery.py` 和通知上报客户端 `hub/notification_reporter.py`。`http_delivery.py` 仍按原路径随 SDK 打包。其他历史依赖按组件和目标模块逐条保留，不能据此扩大使用范围。

下表列出六个未登记的跨层模块及其现有职责。六个模块在 R1 确认暂留现有路径与历史使用范围，不登记为通用公共接口，也不扩大调用方。只有对应的 R2–R6 工作包确需调整时，才按其实际职责单独拆分并验收；现有调用、部署和安全边界保持不变。

| 模块 | 宿主职责 | 插件侧用途与依赖 |
| --- | --- | --- |
| `download_labels.py` | 安装器识别受管下载容器，决定清理前是否需要拦截 | Motrix 和 qBittorrent 写入并核对容器归属及提供方标签，Docker 控制台读取受管标签以限制升级。仅这三个插件的清单引用该模块 |
| `operations.py` | 协调 Hub 长任务及冲突处理 | Docker 控制台与两款下载器复用进度解析、任务视图、命令执行与状态恢复。命令执行和依赖 `security.py` 的快照读写须单独评审 |
| `root_approval.py` | 管理开发者模式的带外审批 | Docker 控制台复用审批存储和有效期，审批记录依赖 `security.py` 的受保护文件读写 |
| `download_bridge.py` | 网关声明导出能力并控制交付 | NVR 通过受控暂存接口导出文件，路径、命名和清理受原有约束 |
| `nvr_transport.py` | 转发媒体并管理访问撤销 | NVR 参与转发、读取撤销纪元并规范化 FLV 流。媒体处理与宿主授权职责分开评审 |
| `security.py` | 管理会话、撤销和请求校验 | 11 款插件按需使用路径、文件读写或请求处理等能力。请求处理依赖 Hub 的 HTTP 和日志工具，不能整包移入公共运行时 |

打包时遵循以下边界，保持公开 SDK 和发行包结构不变。

- **公共运行时原语（`shared/plugin_runtime/`）** 仅用于宿主与插件确需共用的窄接口，静态依赖限于自身和 Python 标准库。当前尚无实际的宿主消费者，该目录也尚未纳入宿主部署清单。引入首个实际 `shared/plugin_runtime/` 消费者之前，必须先确定并完善宿主部署合同，独立验证安装、升级、恢复、回退与可导入性；未完成验收前，不得引入实际消费者，也不得将该部署能力标记为已实现。
- **业务族源码共享（`shared/plugin_families/<family>/`）** 仅服务已登记的三组业务族成员——`cloudsync`（`115sync`、`aliyundrivesync`）、`downloader`（`qbittorrent`、`motrix`）和 `xiaomi_account`（`micloudbackup`、`songloft`）。打包时由 `scripts/build_catalog.py` 显式随成员插件打入 `_vendor/`，因此运行期各插件依然完全自包含、彼此无依赖；`scripts/build_bootstrap.py` 会排除 `hub/services/` 和 `shared/plugin_families/`，确保业务族代码不会进入 Hub 引导包。
- **插件后端唯一包名（`xmhub_<id>`）** 迁入 `adapters/<plugin>/runtime/` 的后端代码统一使用唯一、合法的 Python 包名 `xmhub_<id>`（插件 ID 中的连字符替换为下划线，例如 `115sync` 对应 `xmhub_115sync`），测试文件必须放在 `spec.runtime` 映射目录之外。发布校验 `scripts/verify_release.py` 会对所有包含入口文件的插件包（包括后续不再携带 `_vendor/` 的自包含包）执行 `python -I` 隔离导入冒烟检查。
- **持久格式与回退兼容**：`115sync` 与 `aliyundrivesync` 保留现有数据版本与回退保护，不将任意降级视为已支持。R5 验收必须覆盖存在尚未压实增量日志的状态，验证实际支持版本之间的升级、回退与数据完整性；不能证明无损的回退不得列为已支持，继续适用既有回退保护。

## 4. 状态协调与重启恢复机制

### 4.1 共享注册表写入协调（`hub/registry.py`）
面向仍需读写 `/data/plugin/<user_id>.list` 的检查、兼容或旧部署接管场景，注册表模块采用**跨进程排他锁 + 同目录原子替换**机制（该文件锁用于协调共用同一协议的工具，不假定小米原厂进程使用同一把锁）：
1. 获取 `/run/lock/minas-plugin-restore.lock`（Windows 离线测试自动退化为同目录锁文件）。
2. 检查目标数值 ID 与端口是否被已有条目占用；读写时只改动目标键，完整保留官方应用及未知外部条目。
3. 写临时文件并 `fsync` 后通过 `os.replace` 原子替换 `.list`，最后释放锁。

### 4.2 开机与 OTA 后自愈恢复
NAS 重启以及固件 OTA 后会清理易失目录 `/home/<user>/plugin/`，因此恢复链路采用三路冗余触发配合防重入执行：
- systemd 恢复单元：`adapters/hub-restore/xiaomi-plugin-hub-restore.service`（设置 `RemainAfterExit=yes`）
- Cron `@reboot` 与轻量巡检入口：`/etc/cron.d/xiaomi-plugin-hub-restore`（显式声明 `HOME=/`，避免 OTA 清理重定向后的 `/home/rootx` 导致 Cronie 报错跳过；同时每 2 分钟执行一次只读 `systemctl is-active --quiet xiaomi-plugin-hub-restore.service` 检查，仅在恢复单元未激活时补拉 `--probe`，正常时零 Python 唤醒且不干扰机主手动停启 `xiaomi-plugin-hub.service`）
- 存储池挂载热插拔钩子：`/etc/syshotplug/pool/50.xiaomi-plugin-hub`（以普通文件而非软链部署，避免被固件 OTA 的 `01.sysclean` 按 `-type l` 清理；仅在 `ACTION=mounted` 时异步触发 `--pool-mounted`，当 `@reboot` 先于 `/nas/pool0` 挂载完成时通过 `/run/xiaomi-plugin-hub-pool-restored` 标记识别并补跑一次恢复）
- 防重入脚本：`/data/plugin/plugin-hub/boot-restore.sh`

开机恢复持锁遍历 `/data/plugin/plugin-hub/state/*.json`：仅对记录为已安装的插件，从其持久目录重新同步易失 UI 目录、静态软链、`native-projections.json` 与对应 systemd 服务；同时读取 `/data/plugin/plugin-hub/web-apps.json`（权限 `0600`）与 `webapp-icons/` 补全丢失的 `xmhubweb*.icon` 并刷新原生卡片桌面启动清单；已卸载插件由于已删除受管状态文件，绝不会被错误“复活”。对于将 Docker `data-root` 迁入 `/nas/` 的设备，恢复末尾还会只读探测是否出现 `dockerd` 在存储池挂载前将库文件打开在 `/nas` `tmpfs` 上的假空库竞争，仅在五重核验（`docker.service` 启用且运行、`data-root` 位于 `/nas/`、打开的元数据 DB 描述符均落在 `/nas` `tmpfs` 且真实存储池已就绪、`docker info` 容器计数为 0、真实存储池 `containers/` 下存在有效存量容器）全部成立时，单次开机最多执行一次 `systemctl try-restart docker.service` 并重放已启用的网桥出网 NAT 规则。

### 4.3 特殊持久化与伴随组件边界
- **`pcbackup`**：持久化任务与断点状态固定位于 `/data/backup/plugins/pcbackup/state`（经 `PCBACKUP_DATA` 注入），升级、回退与默认卸载均保留。Windows 伴侣改用出站固定 TLS 指纹直连，不再在本机开监听端口，详情见 [`PCBACKUP_COMPANION.md`](PCBACKUP_COMPANION.md)。
- **`motrix` 与 `qbittorrent`**：受管下载引擎以独立 Docker 容器（`xiaomi-hub-motrix` / `xiaomi-hub-qbittorrent`）运行，引擎配置位于 `/data/plugin/<id>/engine-config`，任务状态位于 `/data/backup/plugins/<id>/state`。普通卸载插件程序不会销毁容器、配置或已下载文件；若用户主动勾选“清理配置”，安装器在发现受管容器或仍在挂载 `engine-config` 的容器时会明确拦截（`409 ENGINE_CONTAINER_EXISTS`），要求先在工作台卸载对应引擎容器，避免残留失控容器或误删配置。
- **`devicemanager`**：负责系统遥测与 UPS 保护，状态位于 `/data/plugin/xiaomi-device-manager/state/`，详见[设备管家设计](../adapters/devicemanager/DESIGN.md)。

### 4.4 双层结构化日志布局与清理边界
为兼顾 SSH 即时排障与 eMMC 闪存寿命，Hub 和更新后的内置 Python 服务共用标准库日志工具 `hub/log_utils.py`；独立外部扩展插件可直接输出 `stderr`，无需写入 Hub 持久目录。
- **内存日志流（`systemd-journald`）**：事件以 `key=value` 形式和 syslog 优先级输出到 `stderr`。Hub 的日志设置为这些公共记录器统一选择级别（默认 `INFO`），保存在 `/data/plugin/plugin-hub/security/log-settings.json`。Hub 通过显式参数向自身记录器传递该路径，安装或更新内置插件时向服务单元注入 `XMHUB_LOG_SETTINGS_FILE`；独立插件不从记录目录推断宿主配置。使用新运行时且服务已收到配置路径后，运行中下次记录日志时按 5 秒缓存间隔读取，无需重启；有效的显式 `XMHUB_LOG_LEVEL` 或记录器级别参数仍优先；无效环境等级不覆盖保存值。低于记录级别的事件（包括 `persist=True` 生命周期事件）不会写入任一层。选择 `DEBUG` 可以长期保留该设置，但新增 DEBUG 事件只进入当前开机日志，不写持久文件。
- **跨重启关键日志（`/data/plugin/plugin-hub/logs/`）**：`WARNING` 及以上告警、错误和标记 `persist=True` 的关键生命周期事件可进入持久文件（目录 `0700`、文件 `0600`）。每服务默认单份 1 MiB，可独立于级别调整至 1–8 MiB，保留当前文件与一份历史文件；降低上限后旧文件在自然轮转时淘汰。普通持久事件累计约 64 KiB 或首条待写后最长约 60 秒批量写入，空闲不写；明确的 `ERROR + persist=True`、`CRITICAL` 或 `flush=True` 立即刷新，正常退出时尽力刷新；插件须采用支持 SIGTERM 正常退出的 SDK/服务运行时；旧运行时直接终止时不能保证末批刷新。原有 60 秒高频告警折叠仍适用；持久写入失败时仅在 stderr 报告有界固定事件，不重试部分写入。诊断保留每条记录的来源，同一告警可能同时出现在 journal 和持久日志。异常断电或写入失败时，未落盘的普通事件可能丢失；即时 journal 不等同跨重启持久保存。
- **适用边界**：开机恢复 shell 当前仍使用自身的小容量日志；Go、shell、第三方和未更新的既有插件不强制接管其独立日志器，Hub 不修改固件全局 journald 配置。
- **清理归属**：插件执行常规或仅清配置的卸载时保留 `<plugin>.log*`；仅在 `--clean-all`（及对应已卸载残留清理）时清除该插件持久化日志。执行 `withdraw` 卸载 Hub 时，若宿主机仍有受管插件，仅清理 Hub 自身日志（`hub`、`hub-update`、`hub-deploy`）；若已无受管插件，则一并清除白名单持久化日志并移除空目录。

### 4.5 跨进程 SQLite WAL 驱动与权限一致约束

在小米 NAS 上，固件内置 `/usr/lib/libsqlite3.so.0` 会将 WAL 共享内存索引重定向到全局粘滞位目录 `/dev/shm/sqlite-shm-%x-%x`，并且内核默认启用 `fs.protected_regular = 1`；而插件随带的 Go 等静态编译引擎内嵌的是未修改上游 SQLite（使用同目录 `<db>-shm`）。因此凡涉及多进程访问同一份 SQLite WAL 数据库的服务或插件，必须遵守两条边界：

1. **禁止混合驱动与混合 UID 访问同一 WAL 库**：不得一端使用系统 `libsqlite3`（或 `root` 身份）而另一端使用内置 SQLite 的独立二进制（或机主非 `root` 身份），否则既会因 `fs.protected_regular` 触发 `SQLITE_READONLY`，更会因 `-shm` 路径分叉失去 `WAL_WRITE_LOCK` / `WAL_CKPT_LOCK` 互斥导致脑裂。
2. **统一通过同源引擎桥接并严格失败关闭**：当后端程序因控制面需要与受管引擎共享数据库时，应经由该受管引擎提供的本地桥接通道以同一机主身份和同源 SQLite 驱动访问库文件（如 NVR 服务的 `mibee-nvr hub-sql`），在可执行引擎存在时禁止静默回退到系统 `libsqlite3`。

## 5. 插件独立性与数据目录红线

- **业务零互调**：第一方插件可按需独立安装与卸载，前端提供返回插件市场的入口，后端彼此无运行期调用依赖。
- **公共组件**：第一方插件可通过 `spec.json` 的 `vendorModules` 声明共用后端模块（如 `hub/services/xiaomi_auth.py` 提供的参数化扫码登录 `QrLoginManager`、密码及四渠道二次验证登录 `PasswordLoginManager`、cURL 与手动凭据导入、URL/Cookie 校验和脱敏诊断，以及 `xiaomi_crypto.py` 与 `xiaomi_e2ee.py` 提供的通用加解密原语），构建时按需随各自安装包分发；Hub 本体不携带这些插件模块。前端可复用展示组件。共享的是源码与接口约定，不共享账号状态、凭据目录或运行进程。
- **全仓安全共识**：单机主模型、认证、CSRF 与高影响二次确认要求统一见 [`SECURITY_ARCHITECTURE.md`](SECURITY_ARCHITECTURE.md)；`dockerctl` 等高权限模型单独记录在自身专项规范中。

### 三类目录分离原则
为确保升级、回退、恢复和卸载永远不伤及个人文件，全仓严格区分三类目录：
1. **程序安装目录**：存放插件可执行文件、前端静态资源与服务模板（`/data/plugin/<plugin-dir>/releases/` 与 `current`），随升级替换或卸载移除。Hub 本地的 `catalog` 目录只保存签名清单、图标与验签元数据；下载或上传的安装包仅用于当次安装，卸载后若需重装则重新获取。
2. **插件配置与状态目录**：配置、凭据、缓存与任务元数据（`/data/plugin/xiaomi-device-manager/state/`、`/data/backup/plugins/<id>/state/` 及外部插件的 `/data/backup/plugins/<id>/data/`），默认在卸载时保留，仅在用户确认 `--clean-config` / `--clean-all`（含针对已卸载残留数据的独立清理）时按白名单前缀安全清理。对应的留存数据版本水位元数据由 Hub 独立维护在 `/data/plugin/plugin-hub/retained-data/`，与已安装清单 `/data/plugin/plugin-hub/state/` 隔离，确保开机恢复与安装/降级兼容校验互不干扰。
3. **用户业务数据目录**：网盘同步文件、下载结果、PC 备份副本等用户个人文件，**禁止放在可被卸载器清理的插件目录内**，任何卸载或清理操作都绝不触碰。

### 小米 NAS 数据池边界（`/nas/pool0/<owner>`）
1. **常规业务区 `/nas/pool0/<owner>/data`**：日常文件夹均在此目录内。插件只在其中读写用户选定的目录，不硬编码个人目录名，也不在只读查询时擅自建目录。
2. **固件动态备份区 `/nas/pool0/<owner>/bak`**：由小米 NAS 固件维护的双盘 RAID1 副本目录。本项目及所有插件**严禁枚举、挂载、写入或以任何方式干预 `bak`**，防止破坏双盘副本一致性。
