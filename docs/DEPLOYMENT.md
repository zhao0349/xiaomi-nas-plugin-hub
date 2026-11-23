# 部署与回退计划

本文件描述当前打包、部署、恢复与回退的技术步骤，**不构成真机执行授权**；涉及真实设备变更、版本发布或破坏性清理时，须遵守 `AGENTS.md` 中的任务授权边界。

截至 PR #32（2026-11-23 合并），项目已完成 8 款第一方插件固定版本签名包构建与校验工具链，并在 RP05 上完成了局部实机验证（8 款插件洁净签名包部署、统一 Hub 原生入口、独立 LAN HTTPS 面板 `:18443`、Docker Compose 部署与清理、下载引擎部分控制及重启自动恢复）。面向普通用户的一键部署、更新、修复、可控卸载与诊断包导出流程规划在 [项目路线图](ROADMAP.md) P2 阶段落地。

## 固定版本可验证包生成与升级说明

1. **生成固定版本签名目录与校验清单**（具体参数以当前脚本 `--help` 为准；私钥须事先存在或按脚本支持的方式显式创建）：
   ```powershell
   $minasDir = "C:\path\to\minas_plugin"
   $marketDir = "C:\path\to\xiaomi-nas-plugin-market"
   $signingKey = "C:\path\to\signing-key.pem"

   # 生成签名目录与分离签名（如构建需要上游锁定参考目录，参数见脚本说明）
   python -X utf8 scripts/build_catalog.py `
     --minas-dir $minasDir `
     --market-dir $marketDir `
     --signing-key $signingKey `
     --output artifacts/catalog

   # 运行完整性、分离签名、SHA256SUMS.txt 与隐私扫描验证，生成 verification.json
   python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
   ```
2. **各插件升级与回退数据保留契约**（具体版本号以各 `adapters/<plugin>/spec.json` 与生成的 `catalog.json` 为准）：
   - `devicemanager`（统一监控与设备管家）：卸载时清理 `/data/plugin/xiaomi-device-manager/releases/` 下的受管程序版本及 `current` 软链，同时移除本项目专属的服务和入口资源；完整保留持久化状态目录 `/data/plugin/xiaomi-device-manager/state/`（`history.json`、`config.json`、`ups-timer.json`、`session.key`）。UPS 断电自动关机策略默认关闭，须由用户在插件内显式开启。
   - `dockerctl`：持久化 Compose 定义位于 `/data/backup/plugins/dockerctl/compose/*`（首次接管旧环境时单向迁移 `/tmp/dockerctl/compose/*`）；新服务启动后若回退，先确认新服务已停止再恢复旧版本程序，绝不删除已迁移或新写入的 Compose 项目，且不自动清除 Docker 容器、镜像、卷与网络。
   - `pcbackup`：持久化状态目录位于 `/data/backup/plugins/pcbackup/state`（首次接管且目标不存在时，停用旧 `pcbackup.service` 后从 `/home/<user>/plugin/pcbackup/etc` 原子迁移）；后续升级、回退与卸载均完整保留该目录中的备份任务与断点记录。
   - `motrix`：`ws-ticket` 采用受限文件权限（无专用服务组时 `0600`，存在受控服务组时 `0640`）。插件卸载时移除自身程序与代理服务；旧版代理模式可能涉及对 `motrix-server` 容器的协同停止。新版受管下载引擎具有独立的生命周期管理，不将卸载 Motrix 管理插件等同于删除下载引擎或其数据。具体停止、保留与清理行为以实际实现及后续 P2 可控卸载契约为准。
   - `webdav` / `qbittorrent` / `115sync` / `aliyundrivesync`：程序版本文件仅清理 `current` 与 `releases/`，卸载同时移除本项目专属的服务和入口资源；完整保留各插件 `releaseRoot` 下的持久化配置/数据目录及用户数据池文件，并通过受管开机恢复机制在重启后自动还原已安装插件的易失 UI 目录。

## 部署前检查

1. 确认目标设备与操作范围已获得机主明确授权；确认型号、固件版本、架构、客户端版本、root/SSH、Docker/Python 与磁盘空间。
2. 清点应用注册、端口、Nginx、systemd、容器及已有恢复服务，只读盘点优先。
3. 在私有位置保存相关配置、程序版本与服务启用状态，记录用户数据所在位置；严禁将设备备份或凭据提交至仓库。
4. 使用固定版本签名包，首次安装须独立确立本项目发行公钥的可信来源并固定信任锚，校验签名和校验和，列明本次会变更的资源。

## 分步部署与验证流程

1. 部署统一插件中心入口（`hub-store`）与开机恢复组件（`hub-restore`），保留小米官方市场与原厂应用。
2. 验证官方应用及插件中心自身健康状态（含原生客户端入口与独立 LAN HTTPS `:18443` 面板）。
3. 优先部署 `devicemanager` 等单一业务插件样本，验证注册、页面访问、升级与卸载。
4. 在授权范围内验证实际重启恢复，再按需部署其余第一方业务插件。
5. 业务任务空闲时执行升级；各插件先独立验证，再检查实际需要的并发组合。

## 失败与回退

停止失败插件的变更，恢复本批自有的程序、服务与代理配置，校验 Nginx 配置后再重载。注册表仅回退目标插件条目，避免用旧整表覆盖其他应用的新变化。停用旧恢复服务需与本次迁移记录对应。

保留用户下载、备份、同步文件及插件配置。程序回退不自动回退数据格式；若状态已经迁移，按该版本已验证的兼容方案处理，无法安全降级时明确报告限制。严禁以卸载或重装为理由清空用户业务数据。

## 卸载与目录归属原则

- **三类目录分离**：程序安装目录、插件配置目录与用户业务数据目录保持分离，用户业务数据（下载文件、同步文件、备份数据等）始终保留，不属于任何卸载或配置清理范围。
- **当前实现与 P2 规划**：当前卸载行为以现有安装器（`hub/installer.py` / `hub/cli.py`）为准，默认移除插件自身程序、专属服务与集成资源，保留用户业务数据与持久化状态。更完整的可控卸载交互、配置可选清理、受管附属组件独立勾选及白名单诊断包导出规划在 [项目路线图](ROADMAP.md) P2 阶段落地，届时同步更新本节与对应插件文档。

## 更新维护

维护独立发行签名身份：使用本项目发行私钥签名、固定可信发行公钥验签。私钥留在发布环境之外的私有位置，严禁进入仓库或 NAS 安装包。当前仅维护仓内第一方适配插件，不接入上游自动覆盖更

# 部署与回退计划

本文件为将来执行步骤，不是执行授权。当前已完成 M0-M4 与 Issue #7 全部离线实现、8 款插件固定版本签名包构建与验证工具链，单入口已完成明确授权下的部署与远程验收，见 [单入口记录](NATIVE_ENTRY.md)；子插件部署及重启等后续操作仍须明确授权。

## 固定版本可验证包生成与升级说明（M4 + Issue #7）

1. **生成固定版本签名目录与校验清单**：
   ```powershell
   # 基于已检出的两份锁定上游提交（minas_plugin @ 3f53223f5325742cc48876ffd1f786c066e5603d 与 xiaomi-nas-plugin-market @ 8cce2f1340ab07221072abad272beee5e0f9c715）
   python -X utf8 scripts/build_catalog.py --minas-dir <path-to-minas_plugin> --market-dir <path-to-xiaomi-nas-plugin-market> --signing-key <path-to-key.pem> --output artifacts/catalog

   # 运行完整性、分离签名、SHA256SUMS.txt 与隐私扫描验证，生成 verification.json
   python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
   ```
2. **各插件升级与回退数据保留契约**：
   - `devicemanager`（`1.0.0-hub.1`，合并 `sysmon` 与设备管家）：升级、回退与卸载仅操作 `/data/plugin/xiaomi-device-manager/releases/<ver>-<op>` 与 `current` 软链，完整保留持久化状态目录 `/data/plugin/xiaomi-device-manager/state/`（`history.json`、`config.json`、`ups-timer.json`、`session.key`）。UPS 断电 300 秒自动关机策略默认关闭，须由用户在插件内显式开启。
   - `dockerctl`（`1.0.0-hub.1`）：首次安装单向迁移 `/tmp/dockerctl/compose/*` 至持久化 `/data/backup/plugins/dockerctl/compose/*`；新服务启动后若回退，先确认新服务已停止再恢复旧版本程序，绝不删除已迁移或新写入的 Compose 项目。
   - `pcbackup`（`1.6.4-hub.1`）：首次安装当 `/data/backup/plugins/pcbackup/state` 不存在时，停用旧 `pcbackup.service` 后从 `/home/<user>/plugin/pcbackup/etc` 原子迁移状态；后续升级、回退与卸载均完整保留 `/data/backup/plugins/pcbackup/state` 中的备份任务与断点记录。
   - `motrix`（`0.3.30-hub.1`）：持久化保存 `/data/backup/plugins/motrix/ws-ticket`（`0600`），读取 `/data/motrix-server/data/operator-token`，在安装期完成前端补丁与 `/run/motrix-web-proxy/proxy.sock` 双端健康检查；卸载或启动后回退时协同停止 `motrix-server` 容器，完整保留 `/data/motrix-server/data` 与下载目录。
   - `webdav`（`0.2.0-rc5`）/ `qbittorrent`（`0.1.0-rc1`）/ `115sync`（`0.1.0`）/ `aliyundrivesync`（`0.1.0`）：升级与卸载仅清理 `current` 与 `releases/`，完整保留各插件 `releaseRoot` 下的 `data/`，并通过 `xiaomi-plugin-hub-restore.service` 在开机 `nginx.service` 启动前自动还原易失 UI 目录。

## 部署前

1. 确认用户已授权本次目标设备和操作；确认型号、固件、架构、客户端、root/SSH、Docker/Python 与磁盘空间。
2. 清点应用注册、端口、Nginx、systemd、容器及已有恢复服务，只读盘点优先。
3. 在私有位置保存相关配置、程序版本和服务启用状态，记录用户数据所在位置；不将备份提交仓库。
4. 使用固定版本包，验证签名和校验和，列明本次会变更的资源。

## 首轮部署

1. 部署独立社区市场入口，保留官方市场。
2. 验证官方应用及市场自身健康状态。
3. 部署 sysmon 样本，验证注册、页面、更新与卸载。
4. 获得相应授权后验证实际重启恢复，再逐个加入后续插件。
5. 业务任务空闲时升级；各插件先独立验证，再检查实际需要的并发组合。

## 失败与回退

停止失败插件的变更，恢复本批自己的程序、服务和代理配置，验证 Nginx 后再加载。注册表只回退该插件条目，避免用旧整表覆盖其他应用的新变化。停用该插件旧恢复服务需与本次迁移记录对应。

保留用户下载、备份、任务和配置。程序回退不自动回退数据格式；若状态已经迁移，按该版本已验证的兼容方案处理，无法安全降级时报告具体限制。不得以卸载/重装为理由清空用户数据。

## 更新维护

维护独立签名身份，私钥留在发布环境之外的私有位置，不进入仓库或 NAS 安装包。上游变更经适配和相关验证后重新构建，不直接用上游自动更新覆盖本项目适配文件。
