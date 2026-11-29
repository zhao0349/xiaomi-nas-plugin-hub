# 架构与边界设计

本文件梳理 Xiaomi NAS Plugin Hub 的整体模块职责、固件共存方式、状态持久化布局以及跨插件遵循的三类目录隔离原则。具体接口细节以对应代码和各插件专项文档为准，阶段安排见 [`ROADMAP.md`](ROADMAP.md)。

## 1. 与官方市场共存及入口架构

小米 NAS 自带官方客户端、官方插件市场和部分原厂系统插件（如 `central`、`ipc`、`mediacenter` 等）。本项目的设计前提是**只管好自己的第一方插件，不改写或接管原厂组件及其升级链路**：

- **读取层无侵入投影（[`NATIVE_ENTRY.md`](NATIVE_ENTRY.md)）**：不往固件用户列表 `<uid>.list` 写非官方条目，也不修改共享目录缓存 `server.list`、系统 Lua 原厂代码或签名公钥；而是通过独立的 Nginx 精确路由配合 FCGI 读取扩展，在接口返回时动态合并 `pluginhub` 入口及机主主动固定的第一方插件（`xmhub<id>`）。
- **默认入口与按需固定并存**：正常使用路径支持两种方式——统一打开「社区插件市场」（`pluginhub`）或局域网面板（`:18443`），以及将常用第一方插件按需固定到小米客户端首页/应用列表直达，各插件顶栏仍保留返回市场路径（桌面宿主微应用下为避免覆盖宿主窗口会自动隐藏）。

## 2. 复用边界与独立实现原则

本项目早期设计时参考了 `lvmaple/minas_plugin` 与 `nijez/xiaomi-nas-plugin-market` 两个社区仓库，当前仓内核心底座、安装事务、签名校验、网关代理与 8 款第一方插件前后端均已独立重写实现：

- 仓库源码树与发行包不包含上述两个参考仓库的原作者源码，历史调查记录与许可审计留档见 [`UPSTREAMS.md`](UPSTREAMS.md) 与 [`upstreams.lock.json`](../upstreams.lock.json)。
- WebDAV 随包分发的 `rclone` 及 qBittorrent / Motrix 标识图标直接取自对应组件官方项目，随包附带许可和源码说明。
- 当前只维护仓内第一方插件的签名目录与独立发行公钥身份，不支持任意第三方包侧载或自定义多源订阅。

## 3. 核心契约与宿主机布局

| 维度 | 约束规则 |
| :--- | :--- |
| 插件标识 | 字符串键、`pluginId`（数值 ID）、systemd 服务名、内部端口与路由前缀均以 `adapters/<plugin>/spec.json` 为唯一声明源 |
| 安装包结构 | 包含 `runtime/`、`ui/`、`icon`、`config/<service>`、`config/<nginx>`、`manifest.json`，部署时经 P-256 分离签名、SHA-256 摘要及压缩包体积/路径边界核验 |
| 持久化发布目录 | 插件程序落盘于持久分区 `/data/plugin/<plugin-dir>/releases/<ver>-<op>`，经 `current` 软链指向当前激活版本，与易失目录 `/home/<user>/plugin/` 解耦 |
| 独立 Nginx 与服务 | 反代规则写入 `/etc/nginx/conf.d/luci/<nginx>.conf`（仅匹配 `^[a-z0-9-]+\.conf$`），不动原厂 `plugincenter.conf`；服务名满足 `^[a-z0-9-]+\.service$`，默认经本地 Unix Socket 通信，回环 TCP 端口仅保留最小健康检查用途 |
| 生命周期与信任锚 | 每个插件只有一个明确的生命周期管理者。首次安装按显式公钥或指纹、机主显式采信的自建目录公钥、内置官方指纹（配置后）的顺序确定来源。目录验签通过后固定公钥至 `/data/plugin/plugin-hub/trusted-repository-public.pem`，供升级和恢复复用 |
| 安全底线 | 公共网关统一核对客户端上下文或局域网机主口令，业务插件自行校验内部凭证、CSRF 与业务参数，插件专属高权限由各自专项文档约束 |

> 注：插件服务运行权限兼顾最小权限与 RP05 原厂数据池兼容要求，涉及读写用户数据池时的实机权限边界见 [`RUNTIME_CONSTRAINTS.md`](RUNTIME_CONSTRAINTS.md)。

## 4. 状态协调与重启恢复机制

### 4.1 共享注册表写入协调（`hub/registry.py`）
面向仍需读写 `/data/plugin/<user_id>.list` 的检查、兼容或旧部署接管场景，注册表模块采用**跨进程排他锁 + 同目录原子替换**机制（该文件锁用于协调共用同一协议的工具，不假定小米原厂进程使用同一把锁）：
1. 获取 `/run/lock/minas-plugin-restore.lock`（Windows 离线测试自动退化为同目录锁文件）。
2. 检查目标数值 ID 与端口是否被已有条目占用；读写时只改动目标键，完整保留官方应用及未知外部条目。
3. 写临时文件并 `fsync` 后通过 `os.replace` 原子替换 `.list`，最后释放锁。

### 4.2 开机与 OTA 后自愈恢复
NAS 重启以及固件 OTA 后会清理易失目录 `/home/<user>/plugin/`，因此恢复链路同时配备：
- systemd 恢复单元：`adapters/hub-restore/xiaomi-plugin-hub-restore.service`
- Cron `@reboot` 入口：`/etc/cron.d/xiaomi-plugin-hub-restore`（显式声明 `HOME=/`，避免 OTA 清理重定向后的 `/home/rootx` 导致 Cronie 报错跳过）
- 防重入脚本：`/data/plugin/plugin-hub/boot-restore.sh`

开机恢复持锁遍历 `/data/plugin/plugin-hub/state/*.json`：仅对记录为已安装的插件，从其持久目录重新同步易失 UI 目录、静态软链、`native-projections.json` 与对应 systemd 服务；已卸载插件由于已删除受管状态文件，绝不会被错误“复活”。

### 4.3 特殊持久化与伴随组件边界
- **`pcbackup`**：持久化任务与断点状态固定位于 `/data/backup/plugins/pcbackup/state`（经 `PCBACKUP_DATA` 注入），升级、回退与默认卸载均保留。Windows 伴侣改用出站固定 TLS 指纹直连，不再在本机开监听端口，详情见 [`PCBACKUP_COMPANION.md`](PCBACKUP_COMPANION.md)。
- **`motrix` 与 `qbittorrent`**：受管下载引擎以独立 Docker 容器（`xiaomi-hub-motrix` / `xiaomi-hub-qbittorrent`）运行，引擎配置位于 `/data/plugin/<id>/engine-config`，任务状态位于 `/data/backup/plugins/<id>/state`。普通卸载插件程序不会销毁容器、配置或已下载文件；若用户主动勾选“清理配置”，安装器在发现受管容器或仍在挂载 `engine-config` 的容器时会明确拦截（`409 ENGINE_CONTAINER_EXISTS`），要求先在工作台卸载对应引擎容器，避免残留失控容器或误删配置。
- **`devicemanager`**：统一承担系统遥测与 UPS 保护（已整合早期独立监控构想），状态位于 `/data/plugin/xiaomi-device-manager/state/`，详见 [`../adapters/devicemanager/DESIGN.md`](../adapters/devicemanager/DESIGN.md)。

## 5. 插件独立性与数据目录红线

- **业务零互调**：8 款插件支持任意子集单独安装与卸载，前端仅提供「返回插件市场」而不设跨插件跳转或公共调度引擎，后端彼此无运行期调用依赖。
- **全仓安全共识**：单机主模型、认证、CSRF 与高影响二次确认要求统一见 [`SECURITY_ARCHITECTURE.md`](SECURITY_ARCHITECTURE.md)；`dockerctl` 等高权限模型单独记录在自身专项规范中。

### 三类目录分离原则
为确保升级、回退、恢复和卸载永远不伤及个人文件，全仓严格区分三类目录：
1. **程序安装目录**：插件可执行文件、前端静态资源与服务模板（`/data/plugin/<plugin-dir>/releases/` 与 `current`），随升级替换或卸载移除。
2. **插件配置与状态目录**：配置、凭据、缓存与任务元数据（`/data/plugin/xiaomi-device-manager/state/` 或 `/data/backup/plugins/<id>/state/`），默认在卸载时保留，仅在用户确认 `--clean-config` / `--clean-all` 时按白名单前缀安全清理。
3. **用户业务数据目录**：网盘同步文件、下载结果、PC 备份副本等用户个人文件，**禁止放在可被卸载器清理的插件目录内**，任何卸载或清理操作都绝不触碰。

### 小米 NAS 数据池边界（`/nas/pool0/<owner>`）
1. **常规业务区 `/nas/pool0/<owner>/data`**：日常文件夹均在此目录内。插件只在其中读写用户选定的目录，不硬编码个人目录名，也不在只读查询时擅自建目录。
2. **固件动态备份区 `/nas/pool0/<owner>/bak`**：由小米 NAS 固件维护的双盘 RAID1 副本目录。本项目及所有插件**严禁枚举、挂载、写入或以任何方式干预 `bak`**，防止破坏双盘副本一致性。
