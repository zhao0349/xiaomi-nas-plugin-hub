# 架构与决策

状态：截至 PR #32（2026-11-23 合并），核心底座与 8 款第一方插件已完成实现，并在 RP05 上完成局部实机验证（洁净签名包部署、统一 Hub 原生入口、独立 LAN HTTPS 面板 `:18443`、Docker Compose 部署与清理、下载引擎部分控制、重启自动恢复）。当前阶段推进重点见 [项目路线图](ROADMAP.md)。

## 与官方市场共存及入口架构

小米客户端承载官方市场、官方应用与本项目插件入口。官方市场继续管理官方应用，本项目仅管理自身拥有的第一方插件资源，不擅自修改或接管原厂应用及其更新机制。

- **当前已验证基线**：以 `pluginhub` 作为统一原生市场入口，在读取层保留固件认证并聚合所有者入口，不改写官方用户列表或共享目录缓存，详细实机适配见 [原生入口说明](NATIVE_ENTRY.md)。（注：早期参考市场上游注册键为 `communitystore`、默认数字 ID `11002`、回环端口 `18119`，现行单入口实现以 `hub/native_entry.py` 与 `adapters/hub-store/` 为准。）
- **后续入口演进（P1）**：先在 RP05 上验证第一方插件独立原生入口与官方应用列表、身份认证、导航及重启恢复的兼容性；确认可行后，复用现有统一固件适配层（`hub/native_entry.py`、`adapters/hub-restore/`）并根据实际需要局部扩展，实现按已安装状态与用户配置按需投影至官方应用列表，同时保留 Hub 内部导航作为可用入口。

## 复用策略与许可边界

早期核实发现两份参考上游仓库（`nijez/xiaomi-nas-plugin-market` 与 `lvmaple/minas_plugin`）均未对自编代码声明开源许可证（详见 [上游记录](UPSTREAMS.md) 与 [upstreams.lock.json](../upstreams.lock.json)）。因此：

1. **不在本仓库直接复制或分发上游源码、UI 资产、图标或预构建包**。
2. **第一方独立实现与契约兼容**：本项目使用自研代码实现包构建、签名校验、安装事务、带锁注册表合并、开机恢复协调及 8 款第一方插件前后端实现；外部上游仅作功能参考与许可审计留档。
3. **固定发行目录**：当前仅维护仓内第一方插件的固定版本签名目录与独立发行签名身份；多软件源、第三方插件 SDK 与任意第三方侧载不纳入近期建设范围。

## 核心契约

| 契约           | 设计要求                                                                                                                                         |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| 身份           | 插件字符串键、数字 ID、服务名、端口、代理路径均由 `adapters/<plugin>/spec.json` 声明，部署前与设备核对                                         |
| 软件包         | 映射 `runtime`、`ui`、`icon`、`service`、`nginx`、`healthPath`；与实际安装器校验规则共同核对                                         |
| 注册           | 同一写入协调机制保护读改写；保留不属于当前插件的条目                                                                                             |
| 生命周期       | 安装、升级、卸载、重启恢复仅有唯一明确的管理者                                                                                                   |
| 数据与目录分离 | **程序安装目录、插件配置目录与用户业务数据目录明确分离**；卸载默认保留配置与状态，用户业务数据始终保留且不落入可被卸载器递归清理的插件目录 |
| 认证与权限     | 公共入口集中认证，业务插件保留自身授权与业务边界；插件专属高权限能力由对应插件专项规范独立约束                                                   |
| 更新与完整性   | 固定发行版本可追踪；使用本项目发行私钥签名、固定可信发行公钥验签并校验包完整性                                                                   |

## 发布目录、Nginx 与 systemd 适配约束

（注：早期 M0 阶段针对 `sysmon` 的适配方案已随 Issue #7 合并移除并由统一插件 `devicemanager` 取代，详见 [设备管家与 sysmon 合并设计](MONITORING_MERGE.md)。以下保留已沉淀的长期平台布局约束：）

- **持久化发布目录**：受管程序落盘于 `/data/plugin/<plugin-dir>/releases/<ver>-<op>`（`/data` 持久分区）并通过 `current` 软链指向当前生效版本，与易失目录 `/home/<user>/plugin/` 及用户业务数据目录解耦。
- **独立 Nginx 配置**：写入独立配置文件 `/etc/nginx/conf.d/luci/<nginx>.conf`（匹配 `^[a-z0-9-]+\.conf$`），不直接修改小米固件原厂 `plugincenter.conf`，卸载时仅清理自有配置。
- **独立 systemd 服务与本地通信**：服务单元命名遵循 `^[a-z0-9-]+\.service$`；8 款第一方业务插件后端默认通过独立本地 Unix Socket 通信，回环 TCP 端口仅保留健康检查等最小用途。权限配置须兼顾最小权限与小米 NAS 原厂文件系统兼容性（见 [运行环境限制](RUNTIME_CONSTRAINTS.md)）。

## 共享注册表写入协调与生命周期交接

### 1. 注册表读改写协调

以下注册表协调机制主要用于历史部署兼容、旧条目清理及仍需直接操作 `.list` 的场景；当前统一 Hub 原生入口不依赖将自身注册到用户 `.list`。

- **背景问题**：不同工具直接改写 `/data/plugin/<user_id>.list` 时，若缺少锁或非原子写入，并发交错会丢失条目或写出半截 JSON。
- **协调设计**：本项目注册表模块（`hub/registry.py`）统一采用**跨进程排他锁 + 临时文件原子替换**双保险（注：文件锁仅能协调共同遵守同一锁协议的写入者，不假定小米原厂或其他第三方软件也使用该锁）：
  1. 获取 `/run/lock/minas-plugin-restore.lock`（Windows 离线测试环境自动回退为同目录锁文件排他打开）后再读取 `/data/plugin/<user_id>.list`。
  2. 校验其他条目未占用相同 `info.id`（数字 ID）或 `info.port`。
  3. 仅更新或删除目标插件键，完整保留官方应用（如 `baidupan`、`xunlei`）及未知第三方条目。
  4. 写入同目录临时文件、`fsync` 后 `os.replace` 原子替换目标 `.list`，最后释放锁。

### 2. 旧部署与外部恢复服务交接

- 若设备曾存在历史旧部署或独立旧恢复服务（如早期 `sysmon-restore.service`、`motrix-restore.service` 及对应 `/data/backup/plugins/<id>/restore.sh`），安装/接管时先停用并禁用旧恢复服务，将旧 unit 与脚本移入受管迁移归档目录（同时保留失败回退凭据）。
- 卸载受管插件时，确保已接管的旧恢复服务保持禁用，避免重启后将已卸载插件“复活”。

### 3. 市场与受管插件的重启恢复

- **背景问题**：NAS 重启会重置 `/home/u<uid>/plugin/` 并可能重建用户插件列表，需要独立的受管恢复机制保证已安装插件与前端静态入口在重启后保持可用。
- **恢复设计**：
  - 当前恢复链路包含 systemd 受管恢复单元（`adapters/hub-restore/xiaomi-plugin-hub-restore.service`），以及经 RP05 实机验证的 `cron @reboot` 恢复入口（`/etc/cron.d/xiaomi-plugin-hub-restore`）；两者共同维持重启后受管插件与入口的恢复能力，恢复过程须避免重复执行造成状态损坏。
  - 开机恢复在 `/run/lock/minas-plugin-restore.lock` 保护下遍历受管状态目录 `/data/plugin/plugin-hub/state/*.json`：
    1. 对状态目录中标记为已安装的插件，从其持久发布目录或受管 UI 缓存恢复 `/home/<user>/plugin/<uiKey>/src/ui` 与 `/data/plugin/www/<user>/<uiKey>` 软链。
    2. 恢复受管入口与对应 systemd 服务运行状态；已卸载插件因已清理受管 state 文件而不会复活。
  - `/etc/config/plugin` 的 `ports` 表写入在未经真机验证固件副作用前不作为默认修改项。

### 4. `pcbackup` 与 `motrix` 持久化与伴随组件边界

- `pcbackup`：持久化状态目录固定为 `/data/backup/plugins/pcbackup/state`（通过环境变量 `PCBACKUP_DATA` 注入）。若历史上存在旧目录 `/home/u<uid>/plugin/pcbackup/etc` 且目标 `state` 尚不存在，仅在停用旧写进程后执行单向迁移；目标 `state` 已存在时在升级、回退与卸载中绝不覆盖。
- `motrix`：插件卸载时移除自身程序与代理服务；旧版代理模式可能涉及对 `motrix-server` 容器的协同停止。新版受管下载引擎具有独立的生命周期管理，不将卸载 Motrix 管理插件等同于删除下载引擎或其数据。具体停止、保留与清理行为以实际实现及后续 P2 可控卸载契约为准。

## 界面范围与插件独立性

插件中心使用明确名称，与官方市场区分，提供统一分类、图标规格、导航、版本与常用状态提示。保留各业务独立工作台，不强行将依赖本机桌面环境的目录选择能力迁入不具备客户端桥接的普通网页。系统监控统一由单一插件“设备管家”（`devicemanager`，ID `11001`，端口 `18080`）承载，具体接口契约、采样与 UPS 策略见 [设备管家与 sysmon 合并设计](MONITORING_MERGE.md)。

各个第一方插件在界面、路由、打包与运行态上严格相互独立、互不包含、互不依赖：

- 当前导航基线为 **小米官方插件市场 / 局域网面板 → 本项目插件市场 → 各独立插件**，各插件仅提供统一的「返回插件市场」入口，不放置跨插件切换栏；P1 在完成 RP05 兼容验证后支持按需直接投影至官方应用列表。
- 业务插件之间不存在运行期互调或隐式依赖，支持任意子集独立安装与运行。

## 安全共识与数据目录边界

全仓单机主威胁模型、入口认证与业务授权分层、本地网络收敛、输入不可信与高影响操作确认契约、最小权限与原厂兼容原则，以及明确废弃的旧安全机制清单，统一遵循 [全仓安全共识](SECURITY_ARCHITECTURE.md)。单个插件特有的高权限机制（如 `dockerctl` 的宿主级授权边界）由对应插件专项规范独立约束，不上升为全仓强制架构。

### 三类目录分离原则

为确保升级、回退与卸载过程不误伤用户文件，全仓坚持三类目录明确分离：

1. **程序安装目录**：存放插件可执行程序、前端静态闭包、服务模板与版本软链（如 `/data/plugin/<plugin-dir>/releases/` 与 `current`），默认随卸载移除。
2. **插件配置与状态目录**：存放插件专属配置、账户凭据、缓存、任务元数据与运行状态（如 `/data/plugin/<plugin-dir>/state/`、`/data/backup/plugins/<plugin>/`），默认保留，仅在机主明确选择并确认后按插件定义清理。
3. **用户业务数据目录**：存放网盘同步文件、下载文件、PC 备份数据及用户主动创建的业务文件，绝不混放在可被卸载器递归删除的插件程序目录中，任何卸载或配置清理操作均不得删除。

### 小米 NAS 存储池真实目录结构与数据边界

在小米 NAS 宿主机上，机主外挂数据池根目录为 `/nas/pool0/<owner>`，内部包含两类顶层区域：

1. **常规用户数据目录 `/nas/pool0/<owner>/data`**：机主日常创建、重命名、删除的文件夹均位于此目录下。面向常规文件读写的插件将可选业务目录锚定在 `/nas/pool0/<owner>/data` 内，仅枚举真实存在的目录，不硬编码个人文件夹别名，也不在只读查询时自动创建预设子目录。（经机主明确授权的插件专项高权限能力，按对应插件专项规范确定执行边界。）
2. **固件动态备份目录 `/nas/pool0/<owner>/bak`**：开启小米 NAS 动态备份后，固件会定期将指定数据复制为两份并以 RAID1 形式保存在两块硬盘上，对应目录为 `/nas/pool0/<owner>/bak`。该目录完全由小米 NAS 固件自行管理，本项目及所有插件禁止枚举、挂载、写入或干预 `/nas/pool0/<owner>/bak`，避免破坏固件 RAID1 副本一致性或造成重复同

# 架构与决策

状态：M0-M4 离线阶段及 Issue #7（sysmon 与设备管家合并）均已完成；等待真机验证授权。

## 两个市场共存

小米客户端承载官方市场、官方应用和独立社区市场入口。官方市场继续管理官方应用；社区市场管理其拥有的第三方插件。已安装第三方插件可以注册到客户端应用列表，但不等于上架官方市场。

市场上游注册键为 `communitystore`，默认数字 ID `11002`、回环端口 `18119`。注册脚本读取现有用户列表，仅更新自己的条目，并检查数字 ID 冲突。安装器使用独立服务和 Nginx 配置。此设计支持共存，但共享注册表、Nginx 和固件生命周期仍需真机验证。

## 复用策略与许可边界

M0 核实发现两份上游仓库（`nijez/xiaomi-nas-plugin-market` 与 `lvmaple/minas_plugin`）均未对自编代码声明开源许可证（详见 [上游记录](UPSTREAMS.md) 与 [upstreams.lock.json](../upstreams.lock.json)）。因此：

1. **不在本仓库直接复制或分发上游源码、UI 资产、图标或预构建包**。
2. **契约兼容、独立实现**：本项目使用纯自研代码实现兼容 `bundle-v1` 的包构建、签名校验、安装事务、带锁注册表合并以及开机恢复协调。
3. **本地构建期按锁定提交引用**：打包脚本在本地接受用户已检出的上游目录参数，核对 [upstreams.lock.json](../upstreams.lock.json) 中的 commit SHA 后，在被 Git 忽略的隔离目录生成签名包供本地验证。

当前市场为随安装包分发的签名快照，不能假定支持添加任意 GitHub URL。初期采用自行构建的固定版本目录和独立签名身份；不把在线多源更新作为首轮要求。

## 需要适配的契约

| 契约     | 设计要求                                                                                                 |
| -------- | -------------------------------------------------------------------------------------------------------- |
| 身份     | 插件字符串键、数字 ID、服务名、端口、代理路径均有清单，部署前与设备核对                                  |
| 软件包   | 映射 `runtime`、`ui`、`icon`、`service`、`nginx`、`healthPath`；与实际安装器校验规则共同核对 |
| 注册     | 同一写入协调机制保护读改写；保留不属于当前插件的条目                                                     |
| 生命周期 | 安装、升级、卸载、重启恢复只有一个明确管理者                                                             |
| 数据     | 程序发布目录与持久状态分离；卸载默认保留数据                                                             |
| 认证     | 随当前设备打开；保留插件及服务自身的授权边界                                                             |
| 更新     | 固定上游版本，适配版本可追踪，校验包与目录签名                                                           |

## M0 核实：`bundle-v1` 与 `sysmon` 差异清单

通过对照市场上游 `storelib.py`、`manifest-v1.schema.json` 与 `minas_plugin` 的 `xiaomi-nas-plugin-sysmon`（`deploy/deploy2.sh`、`files/httpd.py`、`ui/app.js`、`ui/sysmon.cgi`），确认以下具体差异与适配方案：

| 维度                | `sysmon` 原生实现 (`deploy2.sh`)                                                                                                                                                                                  | `bundle-v1` 市场安装器契约 (`storelib.py`)                                                                                                                                   | M1 适配方案                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 发布目录            | `/home/u<uid>/plugin/sysmon/src/{files,ui}`（重启易失）+ `/data/backup/plugins/sysmon`                                                                                                                            | `paths.releaseRoot` 须匹配 `^/data/plugin/[a-z0-9-]+$`，落盘于 `<releaseRoot>/releases/<ver>-<op>` 并软链 `current`                                                      | `releaseRoot` 设为 `/data/plugin/sysmon`，`runtime/httpd.py` 从 `/data/plugin/sysmon/current/httpd.py` 启动（位于 `/data` 持久分区）                                                                                                                                                                                                                                                                                              |
| 静态 UI 与 CGI 路由 | `httpd.py` 仅响应 `/api/{info,health,docker,temps}`，**不托管静态文件**；静态页面由 `/home/u<uid>/plugin/sysmon/src/ui` 软链至 `/data/plugin/www/u<uid>/sysmon` 经 `plugin.cgi` / `sysmon.cgi` 提供 | `storelib.py` 仅复制 `ui/` 到 `/home/<user>/plugin/<uiKey>/src/ui`，不自动创建 `/data/plugin/www/<user>/<uiKey>` 软链；市场自身插件由各自 `server.py` 直接托管静态文件 | 方案 A：在独立 Nginx 配置 `/etc/nginx/conf.d/luci/xiaomi-sysmon.conf` 中仅反代 `/plugin/u?[^/]+/sysmon/api/` 到 `127.0.0.1:9301`（正则 `location ~` 优先级高于 `plugincenter.conf` 的前缀 `location /plugin`），并在本项目的安装/恢复协调器中维护 `/data/plugin/www/<user>/sysmon -> /home/<user>/plugin/sysmon/src/ui` 软链及 `sysmon.cgi` 可执行权限，或由轻量静态包装/Nginx 静态规则兜底，保留 `plugin.cgi` 登录态边界 |
| Nginx 配置归属      | 直接修改固件文件 `/etc/nginx/conf.d/luci/plugincenter.conf` 注入 `location` 块                                                                                                                                    | 写入独立文件 `/etc/nginx/conf.d/luci/<nginx>`（`^[a-z0-9-]+\.conf$`），卸载时直接删除该文件                                                                                  | 使用独立 `/etc/nginx/conf.d/luci/xiaomi-sysmon.conf`，不修改固件 `plugincenter.conf`；若设备曾运行 `deploy2.sh` 留有同端口 `9301` 注入块，接管时可安全共存或按备份清理                                                                                                                                                                                                                                                              |
| systemd 服务与权限  | `/etc/systemd/system/sysmon.service`，以 root 运行 `httpd.py`（内置 `UpsShutdownMonitor` 需执行 `systemctl poweroff` 并读写 `/run/sysmon/ups-timer.json`）                                                  | `manifest.service` 须匹配 `^[a-z0-9-]+\.service$`                                                                                                                            | 命名为 `xiaomi-sysmon.service`（或 `sysmon.service` 统一收口），保留 root 权限以支持 UPS 关机监控，不启用会阻断 `systemctl poweroff` 的 `NoNewPrivileges=true`                                                                                                                                                                                                                                                                      |
| 健康检查            | `GET /api/health` 返回 `200 {"code":0,"message":"ok","data":{"status":"running"}}`                                                                                                                                | 轮询 `http://127.0.0.1:<port><healthPath>` 状态码 `< 400`                                                                                                                    | `healthPath` 设为 `/api/health`，端口 `9301`，完全兼容                                                                                                                                                                                                                                                                                                                                                                                |
| 版本号与标识        | `INFO` 为 `1.0.0`，`deploy2.sh` 写入 `1.0.1`，`pluginId: 98`                                                                                                                                                | `version` 支持 SemVer 含预发布/构建后缀                                                                                                                                        | 使用 `1.0.1-hub.1` 标识基于上游 `1.0.1` 的首次 Hub 适配包                                                                                                                                                                                                                                                                                                                                                                               |

## 共享注册表写入协调与生命周期交接

### 1. 注册表读改写协调

- **现状问题**：市场上游 `storelib.py` / `register_plugin.py` 使用临时文件原子替换（`.replace()`）但未加锁；`minas_plugin` 的 `restore.sh` 使用 `fcntl.flock("/run/lock/minas-plugin-restore.lock")` 但直接覆盖写 `.list`（非原子替换）。两者并发或交错执行时会互相丢失条目或读到半截 JSON。
- **协调设计**：本项目注册表模块统一采用**跨进程排他锁 + 临时文件原子替换**双保险：
  1. 获取 `/run/lock/minas-plugin-restore.lock`（Windows 离线测试环境自动回退为同目录锁文件排他打开）后再读取 `/data/plugin/<user_id>.list`。
  2. 校验其他条目未占用相同 `info.id`（数字 ID）或 `info.port`。
  3. 仅更新或删除目标插件键，完整保留官方应用（如 `baidupan`、`xunlei`）、`communitystore` 及未知第三方条目。
  4. 写入同目录临时文件、`fsync` 后 `os.replace` 原子替换目标 `.list`，最后释放锁。

### 2. 旧部署与恢复服务（`sysmon-restore.service`）交接

- **现状问题**：若设备曾通过 `minas_plugin` 的 `deploy2.sh` 安装 `sysmon`，则存在已启用的 `sysmon-restore.service` 与 `/data/backup/plugins/sysmon/restore.sh`。若不交接，重启后旧恢复服务会用旧备份覆盖新安装目录，或在用户卸载后将插件“复活”。
- **交接流程**：
  1. 安装/接管 `sysmon` 时，检测 `/etc/systemd/system/sysmon-restore.service`、旧 `sysmon.service` 及 `/data/backup/plugins/sysmon/restore.sh`。
  2. 先停用并禁用 `sysmon-restore.service`，将旧 unit 与 `/data/backup/plugins/sysmon/restore.sh` 移入受管迁移归档目录（使旧 `ConditionPathExists` 失效，同时保留回退凭据）。
  3. 卸载受管插件时，确认旧恢复服务保持禁用且不再存在活动 `restore.sh`。

### 3. 市场与受管插件的重启恢复

- **现状问题**：根据《小米 NAS 插件开发规范》第 9 节，NAS 重启会重置 `/home/u<uid>/plugin/` 并根据 `/etc/config/plugin` 的 `ports` 表重建 `/data/plugin/u<uid>.list`。市场上游将运行文件放在 `/data/plugin/`、服务放在 `/etc/systemd/system/`（重启保留），但**未提供开机恢复服务**来重建 `/home/u<uid>/plugin/<uiKey>/src/ui`、`/data/plugin/www/u<uid>/<uiKey>` 软链及 `.list` 中的 `communitystore` 与已安装插件条目。
- **恢复设计**：
  - 提供统一的受管恢复入口（`xiaomi-plugin-hub-restore.service` 及其恢复命令），开机时在 `/run/lock/minas-plugin-restore.lock` 保护下遍历受管状态目录 `/data/plugin/plugin-hub/state/*.json`：
    1. 若某插件已在状态目录中标记为已安装，则从其持久发布目录 `<releaseRoot>/current`（或受管 UI 快照）恢复 `/home/<user>/plugin/<uiKey>/src/ui` 与 `/data/plugin/www/<user>/<uiKey>` 软链。
    2. 将受管插件条目（含 `communitystore` 入口，若启用）重新合并进 `/data/plugin/<user>.list`，已卸载插件因为已删除 state 文件不会复活。
    3. 确保对应 systemd 服务启动。
  - `/etc/config/plugin` 的 `ports` 表写入在真机未核实固件行为前作为可选开关，不在默认离线/首次部署中盲目改写系统主配置。

### 4. 后续 `pcbackup` 与 `motrix` 所需最小扩展（M2/M3 边界）

- `pcbackup`：锁定提交的 [scripts/control](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-pcbackup/scripts/control) 与 [src/files/httpd.py](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-pcbackup/src/files/httpd.py) 使用持久状态目录 `DATA_DIR=/data/backup/plugins/pcbackup/state`，并通过环境变量 `PCBACKUP_DATA` 注入后端（未设置时回退到插件目录 `etc`）。首次接管时仅当 `/data/backup/plugins/pcbackup/state` 尚不存在时，才在停用旧写进程后从 `${HOME_DIR}/etc`（`/home/u<uid>/plugin/pcbackup/etc`）单向迁移，识别并保留已存在的 `/data/backup/plugins/pcbackup/state`，不得创建空状态覆盖已有任务和断点。
- `motrix`：锁定提交的 [install-web-proxy.sh](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-motrix/deploy/install-web-proxy.sh) 涉及 Docker 容器 `motrix` 与宿主 Unix socket 代理服务 `motrix-web-proxy.service`（监听 `/run/motrix-web-proxy/proxy.sock`）。M3 适配时对齐该真实服务名与 socket 路径处理接管与健康检查，不在 M1 提前复杂化 `bundle-v1`。

## 界面范围

社区市场使用明确名称，与官方市场区分；统一分类、图标规格、导航、版本和常用状态提示。保留各业务页面，不强行把 PC 原生上传迁入不具备客户端桥接能力的独立网页。系统监控能力由 `sysmon` 与 `devicemanager` 合并为单一插件“设备管家”（`devicemanager`，ID `11001`，端口 `18080`），具体接口契约、采样与 UPS 策略见 [设备管家与 sysmon 合并设计](MONITORING_MERGE.md)。

各个第一方插件在界面、路由、打包与运行态上严格相互独立、互不包含、互不影响。全局启动与导航链路固定为：**小米官方插件市场 / 局域网面板 → 本仓库社区插件市场 → 各独立插件**。各插件内部除统一的「返回插件市场」上一层入口外，不放置跨插件顶栏选项卡或切换栏，也不对其他插件产生任何跳转、包含或依赖关系（除非某插件本身的设计目的即为另一插件的附属扩展模块，当前仓库无此类插件）。

## 前后端分离与前端零信任安全基线

全仓前后端职责切分、单机主三入口（小米智能存储移动端、桌面端 Electron、局域网直连面板）差异化授权、类 UAC 的机主自主安全取舍原则、阶梯式加权风控与极端情况下的 root SSH 带外兜底、外挂数据池（`/nas/pool0`）沙箱与宿主机内置闪存分区保护，以及 7 项模块必过安全门禁，统一遵循 [全仓前后端分离与前端零信任安全架构规范](SECURITY_ARCHITECTURE.md)。

### 小米 NAS 存储池真实目录结构与数据沙箱边界

在小米 NAS 宿主机上，机主外挂数据池根目录为 `/nas/pool0/<owner>`，内部包含两类顶层区域：

1. **常规用户数据目录 `/nas/pool0/<owner>/data`**：机主日常创建、重命名、删除的文件夹均位于此目录下（例如机主个人自建的任意目录名均属于普通用户文件夹，并非官方系统预设目录）。`DataPoolSandbox` 严格将插件可选业务目录锚定在 `/nas/pool0/<owner>/data` 内，仅枚举真实存在的目录，绝不硬编码任何个人文件夹别名，也不在状态查询或列目录时自动创建预设子目录。
2. **固件动态备份目录 `/nas/pool0/<owner>/bak`**：开启小米 NAS 动态备份后，固件会定期将指定数据复制为两份并以 RAID1 形式保存在两块硬盘上，对应目录为 `/nas/pool0/<owner>/bak`。该目录完全由小米 NAS 固件自行管理，本项目及所有插件禁止枚举、挂载、写入或干预 `/nas/pool0/<owner>/bak`，避免破坏固件 RAID1 副本一致性或造成重复同步。
