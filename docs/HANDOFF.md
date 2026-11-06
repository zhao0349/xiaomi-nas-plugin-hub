# 开发交接

更新日期：2026-11-06。

## 当前状态

- 已完成：
  - 整合目标、官方市场共存设计、阶段计划与开发约定。
  - **M0 基线核实**：核实两份上游仓库锁定提交可达（见 [upstreams.lock.json](../upstreams.lock.json)），完成许可证与再分发审计（见 [上游记录](UPSTREAMS.md)），梳理 `storelib.py` / `bundle-v1` 与 `sysmon` (`deploy2.sh`) 的完整差异清单、共享注册表加锁协调方案、旧恢复服务交接方案及重启恢复设计（见 [架构与决策](ARCHITECTURE.md)）。
- 未开始：M1 离线实现（注册表协调器、`sysmon` 适配包构建与隔离安装/升级/卸载/恢复测试）、NAS 真机连接或部署。
- 上游复制限制：`nijez/xiaomi-nas-plugin-market` 与 `lvmaple/minas_plugin` 均未对自编代码声明开源许可证，直接复制上游源码或分发预构建包已记录为许可阻塞；本项目仅提交自研适配与管理工具代码，构建期通过本地路径按锁定 commit 读取上游。
- 目标设备的当前型号、固件和访问条件未在本项目核实；不要从父目录或历史对话推断为已验证。

## 下一位智能体的首个任务

执行 M1（离线部分）：
1. 编写带跨进程锁（兼容 `/run/lock/minas-plugin-restore.lock`）和临时文件原子替换的注册表合并与冲突检查模块。
2. 编写兼容 `bundle-v1` 与 OpenSSL P-256 分离签名的包构建器、隔离环境安装/升级/卸载/旧恢复服务交接与开机恢复管理器，并提供 `sysmon`（`1.0.1-hub.1`）适配规格与配置模板。
3. 在本地隔离目录完成安装、升级、卸载、官方占位条目保留、ID/端口冲突拒绝、旧 `sysmon-restore.service` 停用交接及开机恢复的自动化验证。

不得把本交接文档当作真机部署或自动合并授权。

## 已解决的设计问题（M0）与待真机验证项

1. **`bundle-v1` 与 `sysmon` 目录/服务要求**：已核实 `sysmon/files/httpd.py` 仅响应 `/api/*` JSON、不托管静态页面，且内置 `UpsShutdownMonitor` 需 root 权限调用 `systemctl poweroff`。适配方案采用独立 `/etc/nginx/conf.d/luci/xiaomi-sysmon.conf` 反代 `/api/`，保留 `/data/plugin/www/<user>/sysmon -> /home/<user>/plugin/sysmon/src/ui` 软链与 `sysmon.cgi` 入口，服务运行于 `/data/plugin/sysmon/current/httpd.py`（详见 [ARCHITECTURE.md](ARCHITECTURE.md)）。
2. **注册表读改写协调**：统一使用 `/run/lock/minas-plugin-restore.lock` 排他锁 + 同目录临时文件原子替换，兼顾 `minas_plugin` 恢复锁与原子写入完整性。
3. **旧部署与恢复服务交接**：接管时停用 `sysmon-restore.service` 并归档移除 `/data/backup/plugins/sysmon/restore.sh`，防止重启覆盖或卸载后复活。
4. **市场与插件重启恢复**：通过统一受管恢复入口根据持久状态目录重建 `/home/<user>/plugin/<uiKey>/src/ui`、`www` 软链与 `.list` 条目；`/etc/config/plugin` 的 `ports` 表行为留待真机只读核实。
5. **后续 Motrix 与 PC 备份扩展**：保持 M1 最小化，M2b 适配 `pcbackup` 时对齐上游 [scripts/control](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-pcbackup/scripts/control) 的 `PCBACKUP_DATA=/data/backup/plugins/pcbackup/state` 与首次从 `${HOME_DIR}/etc` 的单向状态迁移；M3 适配 `motrix` 时对齐上游 [install-web-proxy.sh](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-motrix/deploy/install-web-proxy.sh) 的 `motrix-web-proxy.service`（`/run/motrix-web-proxy/proxy.sock`）与容器伴随生命周期。

## 阶段完成记录

### M0 基线核实（2026-11-06）

- **分支**：`m0-baseline`
- **改动行为**：新增 [upstreams.lock.json](../upstreams.lock.json) 锁定上游仓库提交与许可状态；更新 [docs/UPSTREAMS.md](UPSTREAMS.md) 记录许可证审计与构建期外部引用边界；更新 [docs/ARCHITECTURE.md](ARCHITECTURE.md) 交付 `bundle-v1` 与 `sysmon` 差异清单、注册表锁协调、旧恢复服务交接及重启恢复设计。
- **运行的验证与结果**：检查文档相对链接、内容一致性、[upstreams.lock.json](../upstreams.lock.json) JSON 语法与 `git diff --check` 通过（离线文档与基线校验）。
- **尚未验证的真机条件**：目标 NAS 型号/固件、`/etc/nginx/conf.d/luci/plugincenter.conf` 实际加载顺序、重启后 `/etc/config/plugin` `ports` 表对未登记条目的清理行为。
- **下一项具体工作**：执行 M1 离线实现（注册表协调、签名包构建、`sysmon` 适配与隔离生命周期测试）。
