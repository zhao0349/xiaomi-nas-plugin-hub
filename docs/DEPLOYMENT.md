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
